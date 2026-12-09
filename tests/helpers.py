"""Helpers comunes para tests de automata_v2."""

from pathlib import Path

import pandas as pd


def escribir_reglas(
    ruta: Path,
    filas: list[dict[str, object]],
    hoja: str = "Hoja 1",
) -> Path:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(ruta, engine="odf") as writer:
        pd.DataFrame(filas).to_excel(writer, sheet_name=hoja, index=False)
    return ruta


def filas_reglas_minimas() -> list[dict[str, object]]:
    return [
        {
            "id documento": 1,
            "tipo de documento": "prensiones",
            "descripcion tipo de documento": "documento presional",
            "id_requisito": "prensiones_resultado",
            "descripcion requisito": "resultado presional",
            "output": "SI/NO",
        },
        {
            "id documento": 2,
            "tipo de documento": "contrato",
            "descripcion tipo de documento": "contrato de prestación de servicios",
            "id_requisito": "contrato_laboral_firma",
            "descripcion requisito": "firma",
            "output": "SI/NO",
        },
    ]
