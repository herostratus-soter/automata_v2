"""Cliente local: servidor Strata/Qwen4 compatible con OpenAI Chat Completions.

Convierte los documentos a texto/imágenes y normaliza el uso de tokens. La
validación contra el esquema, la corrección y el auto-escalado viven en
``ia/base.py`` y son idénticos a los del proveedor de la nube.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

import httpx

from automata_v2.config import ConfigSistema
from automata_v2.ia.base import ClienteIA, json_desde_texto, texto_correccion
from automata_v2.ia.documento_local import (
    DocumentoPreparado,
    construir_partes,
    estimar_tokens,
    limpiar_render,
    preparar_documento,
)
from automata_v2.nucleo.reintentos import RespuestaInvalidaIA


log = logging.getLogger("automata_v2")


def _mapear_effort(effort: str | None) -> str:
    valor = str(effort or "high").strip().lower()
    if valor in ("low", "high", "xhigh", "off"):
        return valor
    if valor in ("medium", "medio"):
        return "high"
    if valor in ("max", "maximum"):
        return "xhigh"
    return "high"


def _texto_contenido(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        partes: list[str] = []
        for bloque in content:
            if isinstance(bloque, dict):
                if bloque.get("type") in ("text", "output_text"):
                    partes.append(str(bloque.get("text") or ""))
            elif isinstance(bloque, str):
                partes.append(bloque)
        return "\n".join(parte for parte in partes if parte)
    return str(content or "")


def _normalizar_usage(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {
            "input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "output_tokens": 0,
        }
    detalles = usage.get("prompt_tokens_details") or {}
    return {
        "input_tokens": int(usage.get("prompt_tokens", 0) or 0),
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": int(detalles.get("cached_tokens", 0) or 0),
        "output_tokens": int(usage.get("completion_tokens", 0) or 0),
        "total_tokens": int(usage.get("total_tokens", 0) or 0),
        "reasoning_tokens": int(
            (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
        ),
    }


class ClienteIALocal(ClienteIA):
    """Adaptador síncrono para el servidor local Strata/Qwen4."""

    origen = "local"

    def __init__(self, cfg: ConfigSistema, client: httpx.Client | None = None):
        super().__init__(cfg)
        self._client = client
        self._preflight_lock = threading.Lock()
        self._preflight_ok = False
        self._info_servidor: dict[str, Any] = {}
        self._context_length = 0
        self._vision_habilitada = False
        self._modelo_servidor = cfg.modelo_local
        self._cache_keys: set[str] = set()

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                timeout=httpx.Timeout(
                    connect=10.0,
                    read=float(self.cfg.timeout_local_s),
                    write=300.0,
                    pool=30.0,
                ),
                follow_redirects=False,
            )
        return self._client

    @property
    def url_base(self) -> str:
        return str(self.cfg.url_base_local).rstrip("/")

    def preflight(self, requiere_imagenes: bool = False) -> dict[str, Any]:
        """Comprueba que el servidor está cargado y que su modalidad alcanza."""
        with self._preflight_lock:
            if not self._preflight_ok:
                respuesta = self.client.get(f"{self.url_base}/models")
                respuesta.raise_for_status()
                data = respuesta.json()
                modelos = data.get("data") or []
                if not modelos:
                    raise RuntimeError("El servidor local no reporta modelos cargados")
                ids = [str(modelo.get("id") or "") for modelo in modelos]
                if self.cfg.modelo_local not in ids:
                    log.warning(
                        "El modelo configurado %s no está en /v1/models (%s); se usará %s",
                        self.cfg.modelo_local,
                        ", ".join(ids),
                        ids[0],
                    )
                self._modelo_servidor = (
                    self.cfg.modelo_local if self.cfg.modelo_local in ids else ids[0]
                )
                modelo = next(
                    (item for item in modelos if str(item.get("id") or "") == self._modelo_servidor),
                    modelos[0],
                )
                self._context_length = int(
                    modelo.get("max_model_len")
                    or modelo.get("context_length")
                    or modelo.get("max_context_length")
                    or 0
                )
                arquitectura = modelo.get("architecture") or {}
                modalidades = arquitectura.get("input_modalities") or []

                estado_respuesta = self.client.get(f"{self.url_base}/status")
                estado_respuesta.raise_for_status()
                estado = estado_respuesta.json()
                vision = estado.get("vision") or {}
                self._vision_habilitada = bool(vision.get("enabled") and vision.get("available"))
                self._info_servidor = {
                    "modelo": self._modelo_servidor,
                    "contexto": self._context_length,
                    "modalidades": modalidades,
                    "vision": vision,
                    "concurrencia": estado.get("concurrency") or {},
                }
                self._preflight_ok = True
                log.info(
                    "[IA_LOCAL] modelo=%s contexto=%s vision=%s concurrencia=%s",
                    self._modelo_servidor,
                    self._context_length or "?",
                    self._vision_habilitada,
                    (estado.get("concurrency") or {}).get("serving", "?"),
                )

            if requiere_imagenes and not self._vision_habilitada:
                raise RuntimeError(
                    "El servidor local no tiene visión habilitada y este documento necesita "
                    "imágenes. Arranca Strata con visión GPU (scripts/qwen4.sh 256k) y verifica "
                    "/v1/status; no uses --vision cpu."
                )
            return dict(self._info_servidor)

    def _construir_params(
        self, ruta_archivo, mime_type, prompt_usuario, sistema_cacheado,
        schema_dict, effort, max_tokens, unidad, log_context,
    ) -> dict[str, Any]:
        documento = preparar_documento(ruta_archivo, mime_type, self.cfg, unidad=unidad)
        self._cache_keys.add(documento.clave_cache)
        self.preflight(requiere_imagenes=documento.imagenes > 0)
        self._registrar_documento(documento, log_context)

        if self.cfg.local_thinking == "off":
            chat_template_kwargs: dict[str, Any] = {"enable_thinking": False}
        else:
            chat_template_kwargs = {"reasoning_effort": _mapear_effort(effort or self.cfg.local_thinking)}

        return {
            "model": self._modelo_servidor,
            "messages": [
                {"role": "system", "content": sistema_cacheado},
                {
                    "role": "user",
                    "content": [*construir_partes(documento, self.cfg), {"type": "text", "text": prompt_usuario}],
                },
            ],
            "temperature": 0.0,
            "max_tokens": int(max_tokens),
            "stream": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "automata_respuesta", "schema": schema_dict, "strict": True},
            },
            "chat_template_kwargs": chat_template_kwargs,
        }

    def _registrar_documento(self, documento: DocumentoPreparado, log_context: str) -> None:
        estimado = estimar_tokens(documento, self.cfg)
        if log_context:
            log.debug(
                "  [IA_LOCAL] %s | %s | páginas=%s imágenes=%s tokens_est=%s",
                log_context, documento.tipo, len(documento.paginas), documento.imagenes, estimado,
            )
        if self._context_length > 0 and estimado > int(self._context_length * 0.95):
            log.warning(
                "  [IA_LOCAL] Estimación alta para %s: %s tokens de %s de contexto",
                documento.ruta.name, estimado, self._context_length,
            )

    def _post(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            respuesta = self.client.post(f"{self.url_base}/chat/completions", json=params)
        except httpx.TransportError as exc:
            # ConnectionError es reintentable para el decorador @reintentar de estado.py.
            raise ConnectionError(f"Error de transporte hacia el servidor local: {exc}") from exc
        texto_error = ""
        if respuesta.status_code >= 400:
            try:
                cuerpo = respuesta.json()
                texto_error = json.dumps(cuerpo, ensure_ascii=False)[:1000]
            except Exception:
                texto_error = (respuesta.text or "")[:1000]
            bajo = texto_error.lower()
            if respuesta.status_code == 400 and any(
                palabra in bajo for palabra in ("vision", "imagen", "image", "pictures")
            ):
                raise RuntimeError(
                    "El servidor local rechazó la imagen: la visión está apagada o el motor "
                    f"no puede leerla. Detalle: {texto_error}"
                )
            if respuesta.status_code == 400 and any(
                palabra in bajo for palabra in ("schema", "json_schema", "response_format")
            ):
                raise ValueError(f"Schema rechazado por el servidor local: {texto_error}")
            if respuesta.status_code == 400:
                raise RespuestaInvalidaIA(f"HTTP 400 del servidor local: {texto_error}")
            raise RuntimeError(
                f"HTTP {respuesta.status_code} del servidor local: {texto_error}"
            )
        try:
            return respuesta.json()
        except Exception as exc:
            raise RespuestaInvalidaIA(f"Respuesta no JSON del servidor local: {exc}") from exc

    def _enviar(self, params: dict[str, Any], effort: str, log_context: str) -> dict[str, Any]:
        data = self._post(params)
        choices = data.get("choices") or []
        if not choices:
            raise RespuestaInvalidaIA("El servidor local no devolvió choices")
        eleccion = choices[0] or {}
        if str(eleccion.get("finish_reason") or "") == "length":
            raise RespuestaInvalidaIA("El servidor local truncó la respuesta por max_tokens")
        json_obj = json_desde_texto(_texto_contenido((eleccion.get("message") or {}).get("content")))
        if not isinstance(json_obj, dict):
            raise RespuestaInvalidaIA("El servidor local no devolvió un objeto JSON válido")
        return {
            "json_obj": json_obj,
            "usage": _normalizar_usage(data.get("usage")),
            "costo_usd": 0.0,
            "thinking_usado": "off" if self.cfg.local_thinking == "off" else _mapear_effort(effort),
        }

    def _params_correccion(self, params: dict[str, Any], mensaje_error: str) -> dict[str, Any]:
        """Añade el error de validación al system prompt.

        Cambia el texto respecto a la petición original para que el reintento no
        sea una repetición idéntica (que con temperature=0 daría el mismo JSON).
        """
        sistema, *resto = params["messages"]
        sistema = {**sistema, "content": f"{sistema.get('content') or ''}\n\n{texto_correccion(mensaje_error)}"}
        return {**params, "messages": [sistema, *resto]}

    def _escalado_permitido(self, effort_inicial: str) -> bool:
        return (
            self.cfg.local_escalado_thinking
            and self.cfg.local_thinking != "off"
            and _mapear_effort(effort_inicial) != "high"
        )

    def limpiar_cache_expediente(self) -> None:
        if self.cfg.local_limpiar_render:
            for clave in self._cache_keys:
                limpiar_render(self.cfg, clave)
        self._cache_keys.clear()
