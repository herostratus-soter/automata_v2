"""Logs de automata_v2: consola + ejecucion.log + errores.log.

Convención de mensajes: ``[ETIQUETA] quién | qué -> resultado``. La consola
muestra INFO o superior con hora corta; ``ejecucion.log`` guarda todo (DEBUG)
con fecha completa y ``errores.log`` solo WARNING o superior.
"""

from __future__ import annotations

import logging
from pathlib import Path


NOMBRE_LOGGER = "automata_v2"


class AutoFlushFileHandler(logging.FileHandler):
    """FileHandler con flush inmediato tras cada registro."""

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        self.flush()


def configurar_logs(directorio_logs: Path | str) -> logging.Logger:
    """Configura el logger 'automata_v2' hacia ejecucion.log, errores.log y consola."""
    directorio_logs = Path(directorio_logs)
    directorio_logs.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(NOMBRE_LOGGER)
    target_dir = str(directorio_logs.resolve())
    if getattr(logger, "_target_dir", None) == target_dir and logger.handlers:
        return logger

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger._target_dir = target_dir  # type: ignore[attr-defined]

    fmt_archivo = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    fmt_consola = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%H:%M:%S")

    for handler, nivel, fmt in (
        (AutoFlushFileHandler(directorio_logs / "ejecucion.log", encoding="utf-8"), logging.DEBUG, fmt_archivo),
        (AutoFlushFileHandler(directorio_logs / "errores.log", encoding="utf-8"), logging.WARNING, fmt_archivo),
        (logging.StreamHandler(), logging.INFO, fmt_consola),
    ):
        handler.setLevel(nivel)
        handler.setFormatter(fmt)
        logger.addHandler(handler)
    return logger


def duracion(segundos: float) -> str:
    """Duración legible: 42s, 3m05s, 2h07m."""
    total = max(0, int(round(segundos)))
    horas, resto = divmod(total, 3600)
    minutos, seg = divmod(resto, 60)
    if horas:
        return f"{horas}h{minutos:02d}m"
    if minutos:
        return f"{minutos}m{seg:02d}s"
    return f"{seg}s"


def recortar(texto: object, ancho: int = 60) -> str:
    """Texto en una sola línea, recortado para que el log no se desborde."""
    plano = " ".join(str(texto or "").split())
    return plano if len(plano) <= ancho else plano[: ancho - 1] + "…"
