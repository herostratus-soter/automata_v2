"""Errores de respuesta de la IA y reintentos con backoff exponencial."""

from __future__ import annotations

import functools
import json
import logging
import time


class RespuestaInvalidaIA(RuntimeError):
    """Error transitorio cuando la IA devuelve JSON truncado, vacío o inválido."""


class RespuestaInvalidaEstructuraIA(RespuestaInvalidaIA):
    """JSON de la IA que no cumple el esquema (fallo determinista).

    Con temperature=0.0 repetir la misma petición produce el mismo JSON; por
    eso no se reintenta con backoff. Los clientes de IA hacen un único reintento
    con un mensaje de corrección explícito antes de rendirse.
    """


class RechazoIA(RuntimeError):
    """La IA se negó a responder (stop_reason=refusal); repetir la petición no cambia el resultado."""


_PATRONES_REINTENTABLES = (
    "429", "500", "502", "503", "504", "529",
    "rate_limit", "overloaded", "resource_exhausted",
    "unavailable", "deadline", "timeout", "timed out",
    "connection", "reset", "broken pipe", "remotedisconnected",
    "internal", "server_error", "stream", "incomplete", "eof", "truncated",
)

# Nota: json.JSONDecodeError ya NO bloquea el retry cuando viene de la respuesta de la IA
_EXCEPCIONES_PERMANENTES = (
    ValueError,
    KeyError,
    TypeError,
    FileNotFoundError,
    PermissionError,
)


def _es_reintentable(excepcion: Exception) -> bool:
    if isinstance(excepcion, (RespuestaInvalidaEstructuraIA, RechazoIA)):
        return False
    if isinstance(excepcion, json.JSONDecodeError):
        return True
    if isinstance(excepcion, (RespuestaInvalidaIA, ConnectionError, TimeoutError, OSError)):
        return True
    if isinstance(excepcion, _EXCEPCIONES_PERMANENTES):
        return False
    texto = f"{type(excepcion).__name__} {excepcion}".lower()
    return any(patron in texto for patron in _PATRONES_REINTENTABLES)


def reintentar(max_intentos: int = 5, base_espera: float = 2.0, etiqueta: str = ''):
    """Decorador con backoff exponencial thread-safe."""

    def decorador(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            logger = logging.getLogger('automata_v2')
            nombre_fn = etiqueta or fn.__name__
            for intento in range(1, max_intentos + 1):
                try:
                    return fn(*args, **kwargs)
                except Exception as e:
                    if not _es_reintentable(e) or intento == max_intentos:
                        if intento > 1:
                            logger.error(
                                f'[ERROR] {nombre_fn} falló definitivamente (intento {intento}/{max_intentos}): {e}'
                            )
                        raise
                    espera = base_espera * (2 ** (intento - 1))
                    logger.warning(
                        f'[RETRY] {nombre_fn} intento {intento}/{max_intentos} falló '
                        f'({type(e).__name__}: {str(e)[:160]}). Reintentando en {espera:.1f}s...'
                    )
                    time.sleep(espera)

        return wrapper

    return decorador
