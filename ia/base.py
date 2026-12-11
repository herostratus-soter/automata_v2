"""Base común de los clientes de IA (nube y local).

Los dos proveedores comparten aquí todo lo que define la calidad de una
respuesta, para que ninguno se quede atrás del otro:

  - validación del JSON contra el esquema completo con ``jsonschema``;
  - un único reintento con mensaje de corrección si la estructura no cumple;
  - reintentos con backoff para fallos transitorios;
  - auto-escalado de razonamiento cuando la fiabilidad es baja.

Cada proveedor solo implementa cómo arma la petición, cómo la envía y cómo
añade la corrección (`_construir_params`, `_enviar`, `_params_correccion`).
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import jsonschema

from automata_v2.config import ConfigSistema
from automata_v2.nucleo.reintentos import RespuestaInvalidaEstructuraIA, reintentar


log = logging.getLogger("automata_v2")

SIN_CORRECCION = {"corregido": False, "mensaje_error": None}


def json_desde_texto(texto: str) -> Any:
    """Parsea JSON tolerando texto alrededor del objeto; None si no hay JSON."""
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
        except json.JSONDecodeError:
            return None


def validar_contra_schema(json_obj: dict[str, Any], schema_dict: dict[str, Any], origen: str) -> None:
    """Lanza RespuestaInvalidaEstructuraIA si el JSON no cumple el esquema completo."""
    try:
        jsonschema.Draft202012Validator(schema_dict or {}).validate(json_obj)
    except jsonschema.ValidationError as exc:
        ruta = ".".join(str(parte) for parte in exc.absolute_path)
        raise RespuestaInvalidaEstructuraIA(
            f"JSON {origen} inválido en {ruta or '<raíz>'}: {exc.message}"
        ) from exc


def texto_correccion(mensaje_error: str) -> str:
    return (
        "CORRECCIÓN OBLIGATORIA: tu respuesta anterior fue rechazada por el "
        f"validador de esquema: {mensaje_error}. Devuelve el JSON corregido usando "
        "exactamente las claves del esquema, sin claves adicionales."
    )


class ClienteIA:
    """Contrato y flujo compartido que consumen el procesador y el piloto."""

    origen = "IA"  # etiqueta del proveedor en mensajes de error
    soporta_batch = False

    def __init__(self, cfg: ConfigSistema):
        self.cfg = cfg

    # ── Puntos de extensión por proveedor ──

    def _construir_params(
        self,
        ruta_archivo: Path,
        mime_type: str,
        prompt_usuario: str,
        sistema_cacheado: str,
        schema_dict: dict[str, Any],
        effort: str,
        max_tokens: int,
        unidad: dict[str, Any] | None,
        log_context: str,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def _enviar(self, params: dict[str, Any], effort: str, log_context: str) -> dict[str, Any]:
        """Envía la petición y devuelve {json_obj, usage, costo_usd, thinking_usado}."""
        raise NotImplementedError

    def _params_correccion(self, params: dict[str, Any], mensaje_error: str) -> dict[str, Any]:
        raise NotImplementedError

    def _escalado_permitido(self, effort_inicial: str) -> bool:
        return effort_inicial != "high"

    def preflight(self, requiere_imagenes: bool = False) -> dict[str, Any]:
        """Comprobación previa del proveedor; devuelve datos para el encabezado del lote."""
        return {}

    def limpiar_cache_expediente(self) -> None:
        """Libera recursos temporales acumulados durante un expediente."""

    # ── Flujo compartido ──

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
        return self._construir_params(
            Path(ruta_archivo), mime_type, prompt_usuario, sistema_cacheado,
            schema_dict, effort, max_tokens, unidad, "",
        )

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
        """Llamada estructurada: backoff en fallos transitorios y una corrección si el JSON no cumple."""
        ruta_archivo = Path(ruta_archivo)
        contexto = log_context or ruta_archivo.name
        params = self._construir_params(
            ruta_archivo, mime_type, prompt_usuario, sistema_cacheado,
            schema_dict, effort, max_tokens, unidad, contexto,
        )

        def _validado(p: dict[str, Any]) -> dict[str, Any]:
            resultado = self._enviar(p, effort, contexto)
            validar_contra_schema(resultado["json_obj"], schema_dict, self.origen)
            return resultado

        @reintentar(max_intentos=self.cfg.max_reintentos, base_espera=self.cfg.espera_base, etiqueta=contexto)
        def _call() -> dict[str, Any]:
            try:
                return {**_validado(params), "validacion": dict(SIN_CORRECCION)}
            except RespuestaInvalidaEstructuraIA as exc:
                log.warning("  [CORRECCION] %s: %s; reintentando una vez con corrección", contexto, exc)
                resultado = _validado(self._params_correccion(params, str(exc)))
                return {**resultado, "validacion": {"corregido": True, "mensaje_error": str(exc)}}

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
        """Llama con effort_inicial y repite en 'high' si la fiabilidad queda bajo el umbral."""
        comunes = dict(max_tokens=max_tokens, log_context=log_context, unidad=unidad)
        r1 = self.invocar_estructurado(
            ruta_archivo, mime_type, prompt_usuario, sistema_cacheado, schema_dict,
            effort=effort_inicial, **comunes,
        )
        fiab1 = float(r1["json_obj"].get("fiabilidad", 1.0) or 0.0)
        if fiab1 >= self.cfg.fiabilidad_escalado_high or not self._escalado_permitido(effort_inicial):
            return {**r1, "escalado": False}

        log.info(
            "  [ESCALADO->HIGH] %s: fiabilidad=%.2f < %.2f",
            log_context or Path(ruta_archivo).name, fiab1, self.cfg.fiabilidad_escalado_high,
        )
        r2 = self.invocar_estructurado(
            ruta_archivo, mime_type, prompt_usuario, sistema_cacheado, schema_dict,
            effort="high", **comunes,
        )
        fiab2 = float(r2["json_obj"].get("fiabilidad", 0.0) or 0.0)
        ganador = r2 if fiab2 >= fiab1 else r1
        u1, u2 = r1["usage"], r2["usage"]
        return {
            "json_obj": ganador["json_obj"],
            "usage": {k: int(u1.get(k, 0) or 0) + int(u2.get(k, 0) or 0) for k in set(u1) | set(u2)},
            "costo_usd": float(r1["costo_usd"]) + float(r2["costo_usd"]),
            "thinking_usado": f"{effort_inicial}->high",
            "escalado": True,
            "validacion": ganador["validacion"],
        }

    # ── Message Batches (solo proveedores que lo soporten) ──

    def _sin_batch(self) -> RuntimeError:
        return RuntimeError(f"El proveedor {self.origen} no soporta Message Batches; use sync o piloto")

    def enviar_batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        raise self._sin_batch()

    def estado_batch(self, batch_id: str) -> dict[str, Any]:
        raise self._sin_batch()

    def descargar_resultados_batch(self, batch_id: str) -> list[dict[str, Any]]:
        raise self._sin_batch()
