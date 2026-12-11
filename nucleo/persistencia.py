"""Lectura tolerante y escritura atómica de archivos de estado."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any


def escritura_atomica_texto(ruta: Path | str, contenido: str, encoding: str = "utf-8") -> None:
    ruta = Path(ruta)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    tmp = ruta.with_name(f".{ruta.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(contenido, encoding=encoding)
    os.replace(tmp, ruta)


def escritura_atomica_json(ruta: Path | str, data: Any) -> None:
    escritura_atomica_texto(ruta, json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def leer_json(ruta: Path | str, defecto: Any = None) -> Any:
    """Lee un JSON; si no existe o está corrupto devuelve ``defecto`` ({} si no se indica)."""
    try:
        return json.loads(Path(ruta).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if defecto is None else defecto
