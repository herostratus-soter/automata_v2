"""Cliente de la nube: Anthropic Messages API (Claude Haiku 5.5).

  - Prompt Caching (-90% en lectura) sobre instrucciones + catálogo de reglas.
  - Salida estructurada (output_config.format) + razonamiento adaptativo con
    effort low/medium/high.
  - Modo síncrono y Message Batches API (-50%).

La validación contra el esquema completo, la corrección y el auto-escalado
viven en ``ia/base.py`` y son idénticos a los del proveedor local. La API no
aplica todas las restricciones del esquema (p. ej. ``pattern``), por eso el
JSON se valida siempre del lado cliente.
"""

from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Any

from automata_v2.config import ConfigSistema
from automata_v2.ia.base import ClienteIA, json_desde_texto, texto_correccion
from automata_v2.nucleo.reintentos import RechazoIA, RespuestaInvalidaIA
from automata_v2.reglas.reglas_canon import sanitar_schema_claude


log = logging.getLogger("automata_v2")

_CLAVES_USAGE = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def calcular_costo_usd(usage: dict[str, int], cfg: ConfigSistema, es_batch: bool = False) -> float:
    """Costo real USD de una respuesta aplicando umbral >100K (×5), caché y Batch."""
    in_tok = int(usage.get("input_tokens", 0) or 0)
    c_write = int(usage.get("cache_creation_input_tokens", 0) or 0)
    c_read = int(usage.get("cache_read_input_tokens", 0) or 0)
    out_tok = int(usage.get("output_tokens", 0) or 0)

    mult_100k = cfg.tarifa_in_sobre_100k_mult if (in_tok + c_write + c_read) > cfg.umbral_cli_tarifa_x5 else 1.0
    mult_batch = cfg.descuento_batch_mult if es_batch else 1.0

    costo_in = (in_tok / 1e6) * cfg.tarifa_in_base * mult_100k
    costo_cw = (c_write / 1e6) * cfg.tarifa_in_base * cfg.cache_write_mult * mult_100k
    costo_cr = (c_read / 1e6) * cfg.tarifa_in_base * cfg.descuento_cache_read_mult * mult_100k
    costo_out = (out_tok / 1e6) * cfg.tarifa_out_base * mult_100k
    return (costo_in + costo_cw + costo_cr + costo_out) * mult_batch


def construir_bloque_archivo(ruta_archivo: Path, mime_type: str) -> dict[str, Any]:
    """Codifica un PDF (<32MB) o imagen como bloque nativo Anthropic."""
    b64 = base64.standard_b64encode(Path(ruta_archivo).read_bytes()).decode("ascii")
    tipo = "document" if mime_type == "application/pdf" else "image"
    return {"type": tipo, "source": {"type": "base64", "media_type": mime_type, "data": b64}}


def _campo(obj: Any, nombre: str) -> Any:
    return obj.get(nombre) if isinstance(obj, dict) else getattr(obj, nombre, None)


def _usage_dict(usage_obj: Any) -> dict[str, int]:
    if usage_obj is None:
        return {}
    return {clave: int(_campo(usage_obj, clave) or 0) for clave in _CLAVES_USAGE}


def _json_de_mensaje(mensaje: Any) -> dict[str, Any]:
    """Extrae el JSON estructurado de un Message, revisando antes por qué se detuvo."""
    stop_reason = _campo(mensaje, "stop_reason")
    if stop_reason == "refusal":
        raise RechazoIA("Claude se negó a responder esta petición (stop_reason=refusal)")
    if stop_reason == "max_tokens":
        raise RespuestaInvalidaIA("Claude truncó la respuesta por max_tokens")
    for bloque in _campo(mensaje, "content") or []:
        if _campo(bloque, "type") == "text":
            json_obj = json_desde_texto(_campo(bloque, "text"))
            if isinstance(json_obj, dict):
                return json_obj
    raise RespuestaInvalidaIA("Claude no devolvió un objeto JSON estructurado")


class ClienteAnthropicHaiku(ClienteIA):
    """Llamadas síncronas y Batch a Claude Haiku 5.5."""

    origen = "Anthropic"
    soporta_batch = True

    def __init__(self, cfg: ConfigSistema, client: Any = None):
        super().__init__(cfg)
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            if not self.cfg.anthropic_api_key:
                raise RuntimeError("Falta anthropic_api_key: complétala en config.py")
            import anthropic

            self._client = anthropic.Anthropic(api_key=self.cfg.anthropic_api_key)
        return self._client

    def _construir_params(
        self, ruta_archivo, mime_type, prompt_usuario, sistema_cacheado,
        schema_dict, effort, max_tokens, unidad, log_context,
    ) -> dict[str, Any]:
        return {
            "model": self.cfg.modelo_principal,
            "max_tokens": max_tokens,
            "thinking": {"type": "adaptive"},
            "output_config": {
                "effort": effort,
                "format": {"type": "json_schema", "schema": sanitar_schema_claude(schema_dict)},
            },
            "system": [
                {"type": "text", "text": sistema_cacheado, "cache_control": {"type": "ephemeral"}}
            ],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        construir_bloque_archivo(ruta_archivo, mime_type),
                        {"type": "text", "text": prompt_usuario},
                    ],
                }
            ],
        }

    def _params_correccion(self, params: dict[str, Any], mensaje_error: str) -> dict[str, Any]:
        # Bloque nuevo DESPUÉS del bloque cacheado: la corrección no invalida el prompt cache.
        return {**params, "system": [*params["system"], {"type": "text", "text": texto_correccion(mensaje_error)}]}

    def _resultado(self, mensaje: Any, effort: str, contexto: str, es_batch: bool) -> dict[str, Any]:
        usage = _usage_dict(_campo(mensaje, "usage"))
        if sum(usage.get(k, 0) for k in _CLAVES_USAGE[:3]) > self.cfg.umbral_cli_tarifa_x5:
            log.warning("  [ALERTA_COSTO_5X] %s excedió 100K tokens reales en la llamada", contexto)
        return {
            "json_obj": _json_de_mensaje(mensaje),
            "usage": usage,
            "costo_usd": calcular_costo_usd(usage, self.cfg, es_batch=es_batch),
            "thinking_usado": effort,
        }

    def _enviar(self, params: dict[str, Any], effort: str, log_context: str) -> dict[str, Any]:
        return self._resultado(self.client.messages.create(**params), effort, log_context, es_batch=False)

    # ── Message Batches API (-50%) ──

    def enviar_batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        if not requests:
            raise ValueError("No se puede enviar un batch vacío")
        batch = self.client.messages.batches.create(requests=requests)
        return {
            "batch_id": batch.id,
            "processing_status": batch.processing_status,
            "total_requests": len(requests),
        }

    def estado_batch(self, batch_id: str) -> dict[str, Any]:
        batch = self.client.messages.batches.retrieve(batch_id)
        conteos = getattr(batch, "request_counts", None)
        return {
            "batch_id": batch.id,
            "processing_status": batch.processing_status,
            "request_counts": conteos.to_dict() if hasattr(conteos, "to_dict") else {},
        }

    def descargar_resultados_batch(self, batch_id: str) -> list[dict[str, Any]]:
        """Descarga los ítems de un batch finalizado ya normalizados ({custom_id, ok, json_obj|error, usage, costo_usd})."""
        salida: list[dict[str, Any]] = []
        for entry in self.client.messages.batches.results(batch_id):
            tipo = getattr(entry.result, "type", "")
            if tipo != "succeeded":
                salida.append({
                    "custom_id": entry.custom_id, "ok": False, "usage": {}, "costo_usd": 0.0,
                    "error": f"{tipo}: {getattr(entry.result, 'error', None)}",
                })
                continue
            mensaje = entry.result.message
            usage = _usage_dict(getattr(mensaje, "usage", None))
            costo = calcular_costo_usd(usage, self.cfg, es_batch=True)
            try:
                json_obj = _json_de_mensaje(mensaje)
            except RuntimeError as exc:
                salida.append({"custom_id": entry.custom_id, "ok": False, "error": str(exc), "usage": usage, "costo_usd": costo})
                continue
            salida.append({"custom_id": entry.custom_id, "ok": True, "json_obj": json_obj, "usage": usage, "costo_usd": costo})
        return salida
