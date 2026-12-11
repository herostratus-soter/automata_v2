"""Cliente del proveedor local compatible con OpenAI Chat Completions.

Usa el servidor Strata/Qwen4 configurado en ``ConfigSistema``. Convierte los
documentos a texto/imágenes, valida el JSON con jsonschema y normaliza el uso
para que el resto del orquestador no dependa del proveedor.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any

import httpx
import jsonschema

from automata_v2.config import ConfigSistema
from automata_v2.documento_local import (
    DocumentoLocalError,
    DocumentoPreparado,
    construir_partes,
    estimar_tokens,
    limpiar_render,
    preparar_documento,
)
from automata_v2.estado import RespuestaInvalidaEstructuraIA, RespuestaInvalidaIA, reintentar


log = logging.getLogger("automata_v2")


def _json_from_text(texto: str) -> Any:
    txt = str(texto or "").strip()
    if not txt:
        return None
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        coincidencia = re.search(r"\{.*\}", txt, re.DOTALL)
        if not coincidencia:
            return None
        try:
            return json.loads(coincidencia.group(0))
        except Exception:
            return None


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


class ClienteIALocal:
    """Adaptador síncrono para el servidor local Strata/Qwen4."""

    def __init__(self, cfg: ConfigSistema, client: httpx.Client | None = None):
        self.cfg = cfg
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

    def _preparar(self, ruta_archivo: Path, mime_type: str, unidad: dict[str, Any] | None) -> DocumentoPreparado:
        documento = preparar_documento(ruta_archivo, mime_type, self.cfg, unidad=unidad)
        self._cache_keys.add(documento.clave_cache)
        self.preflight(requiere_imagenes=documento.imagenes > 0)
        if self._context_length > 0:
            estimado = estimar_tokens(documento, self.cfg)
            if estimado > int(self._context_length * 0.95):
                log.warning(
                    "[IA_LOCAL] Estimación alta para %s: %s tokens de %s de contexto",
                    documento.ruta.name,
                    estimado,
                    self._context_length,
                )
        return documento

    def _params_desde_documento(
        self,
        documento: DocumentoPreparado,
        prompt_usuario: str,
        sistema_cacheado: str,
        schema_dict: dict[str, Any],
        effort: str,
        max_tokens: int,
    ) -> dict[str, Any]:
        partes = construir_partes(documento, self.cfg)
        if any(parte.get("type") == "document" for parte in partes):
            raise RuntimeError("El proveedor local no acepta bloques document; usa texto/imágenes")

        nivel = self.cfg.local_thinking
        if nivel == "off":
            chat_template_kwargs: dict[str, Any] = {"enable_thinking": False}
        else:
            chat_template_kwargs = {"reasoning_effort": _mapear_effort(effort or nivel)}

        return {
            "model": self._modelo_servidor,
            "messages": [
                {"role": "system", "content": sistema_cacheado},
                {
                    "role": "user",
                    "content": [
                        *partes,
                        {"type": "text", "text": prompt_usuario},
                    ],
                },
            ],
            "temperature": 0.0,
            "max_tokens": int(max_tokens),
            "stream": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "automata_respuesta",
                    "schema": schema_dict,
                    "strict": True,
                },
            },
            "chat_template_kwargs": chat_template_kwargs,
        }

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
        documento = self._preparar(ruta_archivo, mime_type, unidad)
        return self._params_desde_documento(
            documento,
            prompt_usuario,
            sistema_cacheado,
            schema_dict,
            effort,
            max_tokens,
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

    def _parsear(
        self,
        data: dict[str, Any],
        schema_dict: dict[str, Any],
        effort: str,
    ) -> dict[str, Any]:
        choices = data.get("choices") or []
        if not choices:
            raise RespuestaInvalidaIA("El servidor local no devolvió choices")
        eleccion = choices[0] or {}
        finish_reason = str(eleccion.get("finish_reason") or "")
        if finish_reason == "length":
            raise RespuestaInvalidaIA("El servidor local truncó la respuesta por max_tokens")
        mensaje = eleccion.get("message") or {}
        contenido = _texto_contenido(mensaje.get("content"))
        json_obj = _json_from_text(contenido)
        if not isinstance(json_obj, dict):
            raise RespuestaInvalidaIA("El servidor local no devolvió un objeto JSON válido")

        try:
            jsonschema.Draft202012Validator(schema_dict or {}).validate(json_obj)
        except jsonschema.ValidationError as exc:
            ruta = ".".join(str(parte) for parte in exc.absolute_path)
            raise RespuestaInvalidaEstructuraIA(
                f"JSON local inválido en {ruta or '<raíz>'}: {exc.message}"
            ) from exc

        usage = _normalizar_usage(data.get("usage"))
        return {
            "json_obj": json_obj,
            "usage": usage,
            "costo_usd": 0.0,
            "thinking_usado": self.cfg.local_thinking if self.cfg.local_thinking == "off" else _mapear_effort(effort),
            "validacion": {"corregido": False, "mensaje_error": None},
        }

    def _params_correccion(
        self,
        params: dict[str, Any],
        mensaje_error: str,
    ) -> dict[str, Any]:
        """Reconstruye la petición añadiendo el error de validación al system prompt.

        Cambia el texto respecto a la petición original para que el reintento no
        sea una repetición idéntica (que con temperature=0 daría el mismo JSON).
        """
        corregido = dict(params)
        mensajes = [
            {"role": str(m.get("role") or ""), "content": m.get("content")}
            for m in (params.get("messages") or [])
        ]
        if not mensajes:
            mensajes = [{"role": "system", "content": ""}]
        contexto = str(mensajes[0].get("content") or "")
        if mensajes[0].get("role") != "system":
            mensajes.insert(0, {"role": "system", "content": ""})
            contexto = ""
        mensajes[0] = {
            "role": "system",
            "content": (
                contexto
                + "\n\nCORRECCIÓN OBLIGATORIA: tu respuesta anterior fue rechazada por el "
                + f"validador de esquema: {mensaje_error}. Devuelve el JSON corregido usando "
                + "exactamente las claves del esquema, sin claves adicionales."
            ),
        }
        corregido["messages"] = mensajes
        return corregido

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
        documento = self._preparar(ruta_archivo, mime_type, unidad)
        params = self._params_desde_documento(
            documento,
            prompt_usuario,
            sistema_cacheado,
            schema_dict,
            effort,
            max_tokens,
        )

        @reintentar(
            max_intentos=self.cfg.max_reintentos,
            base_espera=self.cfg.espera_base,
            etiqueta=log_context or f"local:{ruta_archivo.name}",
        )
        def _call() -> dict[str, Any]:
            try:
                return self._parsear(self._post(params), schema_dict, effort)
            except RespuestaInvalidaEstructuraIA as exc:
                log.warning(
                    "[CORRECCION] %s: %s; reintentando una vez con corrección",
                    log_context or ruta_archivo.name,
                    exc,
                )
                params_corr = self._params_correccion(params, str(exc))
                resultado = self._parsear(self._post(params_corr), schema_dict, effort)
                resultado["validacion"] = {
                    "corregido": True,
                    "mensaje_error": str(exc),
                }
                return resultado

        log.info(
            "[IA_LOCAL] %s | %s | páginas=%s imágenes=%s estimado=%s",
            log_context or ruta_archivo.name,
            documento.tipo,
            len(documento.paginas),
            documento.imagenes,
            estimar_tokens(documento, self.cfg),
        )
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
        r1 = self.invocar_estructurado(
            ruta_archivo,
            mime_type,
            prompt_usuario,
            sistema_cacheado,
            schema_dict,
            effort=effort_inicial,
            max_tokens=max_tokens,
            log_context=log_context,
            unidad=unidad,
        )
        fiabilidad = float(r1["json_obj"].get("fiabilidad", 1.0) or 0.0)
        if (
            not self.cfg.local_escalado_thinking
            or self.cfg.local_thinking == "off"
            or fiabilidad >= self.cfg.fiabilidad_escalado_high
            or _mapear_effort(effort_inicial) == "high"
        ):
            return {**r1, "escalado": False}

        log.info(
            "[ESCALADO->HIGH] %s: fiabilidad=%.2f < %.2f",
            log_context or ruta_archivo.name,
            fiabilidad,
            self.cfg.fiabilidad_escalado_high,
        )
        r2 = self.invocar_estructurado(
            ruta_archivo,
            mime_type,
            prompt_usuario,
            sistema_cacheado,
            schema_dict,
            effort="high",
            max_tokens=max_tokens,
            log_context=log_context,
            unidad=unidad,
        )
        u1, u2 = r1["usage"], r2["usage"]
        usage_comb = {clave: int(u1.get(clave, 0) or 0) + int(u2.get(clave, 0) or 0) for clave in set(u1) | set(u2)}
        fiab2 = float(r2["json_obj"].get("fiabilidad", 0.0) or 0.0)
        ganador = r2 if fiab2 >= fiabilidad else r1
        return {
            "json_obj": ganador["json_obj"],
            "usage": usage_comb,
            "costo_usd": 0.0,
            "thinking_usado": f"{effort_inicial}->high",
            "escalado": True,
            "validacion": ganador.get("validacion", {"corregido": False, "mensaje_error": None}),
        }

    def limpiar_cache_expediente(self) -> None:
        for clave in list(self._cache_keys):
            limpiar_render(self.cfg, clave)
        self._cache_keys.clear()

    def enviar_batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        raise RuntimeError("El proveedor local no soporta Message Batches; use sync o piloto")

    def estado_batch(self, batch_id: str) -> dict[str, Any]:
        raise RuntimeError("El proveedor local no soporta Message Batches; use sync o piloto")

    def descargar_resultados_batch(self, batch_id: str) -> list[dict[str, Any]]:
        raise RuntimeError("El proveedor local no soporta Message Batches; use sync o piloto")
