"""Adaptador oficial para Anthropic Messages API (Claude Haiku 5.5).

Características:
  - Prompt Caching (-90% en lectura) sobre instrucciones + catálogo ODS.
  - Constrained JSON Schema (output_config.format) + Adaptive Thinking selectivo
    (low/medium/high) con auto-escalado si fiabilidad < umbral configurado.
  - Modo síncrono concurrente y soporte Message Batches API (-50%).
"""

from __future__ import annotations

import base64
import json
import logging
import re
from pathlib import Path
from typing import Any, Protocol

from automata_v2.config import ConfigSistema
from automata_v2.estado import RespuestaInvalidaIA, escritura_atomica_json, reintentar
from automata_v2.reglas_canon import sanitar_schema_claude


log = logging.getLogger("automata_v2")


def calcular_costo_usd(usage: dict[str, int], cfg: ConfigSistema, es_batch: bool = False) -> float:
    """Calcula el costo real USD de una respuesta Anthropic aplicando umbral >100K (×5), caché y Batch."""
    in_tok = int(usage.get("input_tokens", 0) or 0)
    c_write = int(usage.get("cache_creation_input_tokens", 0) or 0)
    c_read = int(usage.get("cache_read_input_tokens", 0) or 0)
    out_tok = int(usage.get("output_tokens", 0) or 0)

    total_contexto_in = in_tok + c_write + c_read
    mult_100k = cfg.tarifa_in_sobre_100k_mult if total_contexto_in > cfg.umbral_cli_tarifa_x5 else 1.0
    mult_batch = cfg.descuento_batch_mult if es_batch else 1.0

    costo_in = (in_tok / 1_000_000.0) * cfg.tarifa_in_base * mult_100k
    costo_cw = (c_write / 1_000_000.0) * cfg.tarifa_in_base * cfg.cache_write_mult * mult_100k
    costo_cr = (c_read / 1_000_000.0) * cfg.tarifa_in_base * cfg.descuento_cache_read_mult * mult_100k
    costo_out = (out_tok / 1_000_000.0) * cfg.tarifa_out_base * mult_100k

    return (costo_in + costo_cw + costo_cr + costo_out) * mult_batch


def construir_bloque_archivo(ruta_archivo: Path, mime_type: str) -> dict[str, Any]:
    """Codifica un PDF (<32MB) o imagen como bloque nativo Anthropic."""
    raw = Path(ruta_archivo).read_bytes()
    b64 = base64.standard_b64encode(raw).decode("ascii")
    if mime_type == "application/pdf":
        return {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": b64,
            },
        }
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": mime_type,
            "data": b64,
        },
    }


def _block_type(block: Any) -> str | None:
    if isinstance(block, dict):
        return block.get("type")
    return getattr(block, "type", None)


def _block_value(block: Any, attr: str) -> Any:
    if isinstance(block, dict):
        return block.get(attr)
    return getattr(block, attr, None)


def _json_from_text(texto: str) -> Any:
    txt = str(texto or "").strip()
    if not txt:
        return None
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", txt, re.DOTALL)
        if not match:
            return None
        try:
            return json.loads(match.group(0))
        except Exception:
            return None
    return None


def _parse_structured_response(content_blocks: list[Any]) -> dict[str, Any]:
    for block in content_blocks:
        b_type = _block_type(block)

        if b_type == "tool_use":
            value = _block_value(block, "input")
            if isinstance(value, dict):
                return value
            parsed = _json_from_text(str(value or ""))
            if isinstance(parsed, dict):
                return parsed

        elif b_type == "text":
            parsed = _json_from_text(str(_block_value(block, "text") or ""))
            if isinstance(parsed, dict):
                return parsed

    raise RespuestaInvalidaIA("Claude no devolvió JSON estructurado ni tool_use")


def _extraer_usage_dict(usage_obj: Any) -> dict[str, int]:
    if usage_obj is None:
        return {}
    if isinstance(usage_obj, dict):
        return {
            "input_tokens": int(usage_obj.get("input_tokens", 0) or 0),
            "cache_creation_input_tokens": int(usage_obj.get("cache_creation_input_tokens", 0) or 0),
            "cache_read_input_tokens": int(usage_obj.get("cache_read_input_tokens", 0) or 0),
            "output_tokens": int(usage_obj.get("output_tokens", 0) or 0),
        }
    return {
        "input_tokens": int(getattr(usage_obj, "input_tokens", 0) or 0),
        "cache_creation_input_tokens": int(getattr(usage_obj, "cache_creation_input_tokens", 0) or 0),
        "cache_read_input_tokens": int(getattr(usage_obj, "cache_read_input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage_obj, "output_tokens", 0) or 0),
    }


class ClienteIA(Protocol):
    """Contrato mínimo que consumen el procesador y el piloto."""

    def invocar_estructurado(
        self,
        ruta_archivo: Path,
        mime_type: str,
        prompt_usuario: str,
        sistema_cacheado: str,
        schema_dict: dict[str, Any],
        effort: str = "medium",
        max_tokens: int = 1024,
        log_context: str = "",
        unidad: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def invocar_con_escalado_fiabilidad(
        self,
        ruta_archivo: Path,
        mime_type: str,
        prompt_usuario: str,
        sistema_cacheado: str,
        schema_dict: dict[str, Any],
        effort_inicial: str,
        max_tokens: int,
        log_context: str = "",
        unidad: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def enviar_batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]: ...

    def estado_batch(self, batch_id: str) -> dict[str, Any]: ...

    def descargar_resultados_batch(self, batch_id: str) -> list[dict[str, Any]]: ...


class ClienteAnthropicHaiku:
    """Wrapper limpio de Anthropic Claude Haiku 5.5 para llamadas síncronas y Batch."""

    def __init__(self, cfg: ConfigSistema, client: Any = None):
        self.cfg = cfg
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            if not self.cfg.anthropic_api_key:
                raise RuntimeError(
                    "ANTHROPIC_API_KEY no configurada. Define la variable en automata_v2/.env o en el entorno."
                )
            import anthropic
            self._client = anthropic.Anthropic(api_key=self.cfg.anthropic_api_key)
        return self._client

    def construir_params_mensaje(
        self,
        ruta_archivo: Path,
        mime_type: str,
        prompt_usuario: str,
        sistema_cacheado: str,
        schema_dict: dict[str, Any],
        effort: str,
        max_tokens: int,
        unidad: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        bloque_doc = construir_bloque_archivo(ruta_archivo, mime_type)
        schema_sanitada = sanitar_schema_claude(schema_dict)
        return {
            "model": self.cfg.modelo_principal,
            "max_tokens": max_tokens,
            "thinking": {"type": "adaptive"},
            "output_config": {
                "effort": effort,
                "format": {
                    "type": "json_schema",
                    "schema": schema_sanitada,
                },
            },
            "system": [
                {
                    "type": "text",
                    "text": sistema_cacheado,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        bloque_doc,
                        {"type": "text", "text": prompt_usuario},
                    ],
                }
            ],
        }

    def invocar_estructurado(
        self,
        ruta_archivo: Path,
        mime_type: str,
        prompt_usuario: str,
        sistema_cacheado: str,
        schema_dict: dict[str, Any],
        effort: str = "medium",
        max_tokens: int = 1024,
        log_context: str = "",
        unidad: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ejecuta una llamada síncrona con backoff exponencial."""

        @reintentar(max_intentos=self.cfg.max_reintentos, base_espera=self.cfg.espera_base, etiqueta=log_context)
        def _call() -> dict[str, Any]:
            context = log_context or ruta_archivo.name
            params = self.construir_params_mensaje(
                ruta_archivo=ruta_archivo,
                mime_type=mime_type,
                prompt_usuario=prompt_usuario,
                sistema_cacheado=sistema_cacheado,
                schema_dict=schema_dict,
                effort=effort,
                max_tokens=max_tokens,
                unidad=unidad,
            )
            response = self.client.messages.create(**params)
            json_obj = _parse_structured_response(getattr(response, "content", []))

            usage = _extraer_usage_dict(getattr(response, "usage", None))
            costo = calcular_costo_usd(usage, self.cfg, es_batch=False)
            if (usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)) > self.cfg.umbral_cli_tarifa_x5:
                log.warning(f"[ALERTA_COSTO_5X] {context} excedió 100K tokens reales en llamada")

            return {
                "json_obj": json_obj,
                "usage": usage,
                "costo_usd": costo,
                "thinking_usado": effort,
            }

        return _call()

    def invocar_con_escalado_fiabilidad(
        self,
        ruta_archivo: Path,
        mime_type: str,
        prompt_usuario: str,
        sistema_cacheado: str,
        schema_dict: dict[str, Any],
        effort_inicial: str,
        max_tokens: int,
        log_context: str = "",
        unidad: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Llama inicialmente con effort_inicial ('low' o 'medium'); escala a 'high' si fiabilidad < umbral."""
        r1 = self.invocar_estructurado(
            ruta_archivo, mime_type, prompt_usuario, sistema_cacheado, schema_dict,
            effort=effort_inicial, max_tokens=max_tokens, log_context=log_context, unidad=unidad,
        )
        fiab = float(r1["json_obj"].get("fiabilidad", 1.0) or 0.0)
        if fiab >= self.cfg.fiabilidad_escalado_high or effort_inicial == "high":
            return {**r1, "escalado": False}

        context = log_context or ruta_archivo.name
        log.info(f"  [ESCALADO->HIGH] {context}: fiabilidad={fiab:.2f} < {self.cfg.fiabilidad_escalado_high}")
        r2 = self.invocar_estructurado(
            ruta_archivo, mime_type, prompt_usuario, sistema_cacheado, schema_dict,
            effort="high", max_tokens=max_tokens, log_context=log_context, unidad=unidad,
        )
        # Combinar uso/costo de ambas llamadas manteniendo el mejor resultado
        u1, u2 = r1["usage"], r2["usage"]
        usage_comb = {k: u1.get(k, 0) + u2.get(k, 0) for k in set(u1) | set(u2)}
        fiab2 = float(r2["json_obj"].get("fiabilidad", 0.0) or 0.0)
        ganador = r2 if fiab2 >= fiab else r1
        return {
            "json_obj": ganador["json_obj"],
            "usage": usage_comb,
            "costo_usd": r1["costo_usd"] + r2["costo_usd"],
            "thinking_usado": f"{effort_inicial}->high",
            "escalado": True,
        }

    # -------------------------- MESSAGE BATCHES API (-50%) --------------------------

    def enviar_batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        """Envía una oleada de solicitudes al endpoint Message Batches."""
        if not requests:
            raise ValueError("No se puede enviar un batch vacío")
        batch = self.client.messages.batches.create(requests=requests)
        info = {
            "batch_id": batch.id,
            "processing_status": batch.processing_status,
            "total_requests": len(requests),
        }
        return info

    def estado_batch(self, batch_id: str) -> dict[str, Any]:
        batch = self.client.messages.batches.retrieve(batch_id)
        return {
            "batch_id": batch.id,
            "processing_status": batch.processing_status,
            "request_counts": getattr(batch, "request_counts", None).__dict__
            if getattr(batch, "request_counts", None)
            else {},
        }

    def descargar_resultados_batch(self, batch_id: str) -> list[dict[str, Any]]:
        """Descarga todos los ítems de un batch finalizado ya normalizados."""
        salida: list[dict[str, Any]] = []
        for entry in self.client.messages.batches.results(batch_id):
            custom_id = entry.custom_id
            result = entry.result
            rtype = getattr(result, "type", "")
            if rtype == "succeeded":
                msg = result.message
                usage = _extraer_usage_dict(getattr(msg, "usage", None))
                try:
                    json_obj = _parse_structured_response(getattr(msg, "content", []))
                except Exception as e:
                    salida.append({"custom_id": custom_id, "ok": False, "error": f"JSON inválido: {e}", "usage": usage, "costo_usd": calcular_costo_usd(usage, self.cfg, es_batch=True)})
                    continue
                salida.append({
                    "custom_id": custom_id,
                    "ok": bool(json_obj is not None),
                    "json_obj": json_obj,
                    "usage": usage,
                    "costo_usd": calcular_costo_usd(usage, self.cfg, es_batch=True),
                })
            else:
                err_obj = getattr(result, "error", None)
                salida.append({
                    "custom_id": custom_id,
                    "ok": False,
                    "error": f"{rtype}: {err_obj}",
                    "usage": {},
                    "costo_usd": 0.0,
                })
        return salida


def crear_cliente_ia(cfg: ConfigSistema) -> ClienteIA:
    """Devuelve Anthropic (default) o el adaptador local configurado."""
    if cfg.proveedor_ia == "local":
        from automata_v2.cliente_local import ClienteIALocal

        return ClienteIALocal(cfg)
    return ClienteAnthropicHaiku(cfg)


def guardar_estado_batch(ruta_batch_state: Path, data: dict[str, Any]) -> None:
    escritura_atomica_json(ruta_batch_state, data)


def cargar_estado_batch(ruta_batch_state: Path) -> dict[str, Any]:
    if ruta_batch_state.exists():
        try:
            return json.loads(ruta_batch_state.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}
