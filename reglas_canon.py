"""Lectura canónica de reglas.ods.

Fuente de verdad: el archivo entregado por el funcionario.

No se reenumera, no se renombra, no se inventan columnas.
Si el archivo está mal redactado o mal construido, se devuelve un reporte de errores.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd


REQUIRED_COLS = [
    "id documento",
    "tipo de documento",
    "descripcion tipo de documento",
    "id_requisito",
    "descripcion requisito",
    "output",
]

BASE_COLUMNS = [
    "expediente_key",
    "numero de identidad del contratado",
    "tipo_id",
    "nombre del contratado",
    "asesor",
    "cliente",
    "lote_grupo",
    "ruta_carpeta",
]

LEGENDA_COLS = [
    "origen",
    "columna_excel",
    "id_documento",
    "tipo_documento",
    "id_requisito",
    "requisito",
    "output",
    "formato_validado",
    "obligatorio",
    "grupo_exclusion",
]


class ReglasInvalidasError(Exception):
    def __init__(self, ruta: Path, errores: list[dict[str, Any]]):
        self.ruta = Path(ruta)
        self.errores = errores
        texto = "\n".join(
            f"- fila {err['fila']} | {err['columna']} | {err['tipo_documento']} | {err['error']}"
            for err in errores
        )
        super().__init__(f"Reglas inválidas en {self.ruta}:\n{texto}")


def _clean(value: Any) -> str:
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def _formato_validado_canonico(schema: Any) -> str:
    if not isinstance(schema, dict):
        return "string"
    if schema.get("enum"):
        return " | ".join(str(v) for v in schema["enum"])
    if schema.get("pattern"):
        return f"pattern: {schema['pattern']}"
    tipo = schema.get("type", "")
    if tipo in {"string", "integer", "number", "boolean", "null", "array", "object"}:
        return str(tipo)
    return "string"


def _sanitar_schema_claude(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return schema

    cleaned = {}
    for key, value in schema.items():
        if key == "items" and isinstance(value, dict):
            cleaned[key] = _sanitar_schema_claude(value)
        elif key == "properties" and isinstance(value, dict):
            cleaned[key] = {k: _sanitar_schema_claude(v) for k, v in value.items()}
        elif key == "anyOf" and isinstance(value, list):
            cleaned[key] = [_sanitar_schema_claude(x) for x in value]
        else:
            cleaned[key] = value

    tipo = cleaned.get("type")
    if tipo in {"integer", "number"}:
        for prop in ("pattern", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"):
            cleaned.pop(prop, None)
    elif tipo not in {"string", "object", "array", "boolean", "null"}:
        cleaned.pop("pattern", None)
    elif tipo != "string":
        cleaned.pop("pattern", None)

    return cleaned


def sanitar_schema_claude(schema: dict[str, Any] | Any) -> Any:
    return _sanitar_schema_claude(schema)


def _infer_output_schema(output: str) -> dict[str, Any] | None:
    out = _clean(output).lower().strip()
    if not out:
        return None

    if out in {"si/no", "si o no", '"si" o "no"', "si", "no"}:
        return {"type": "string", "enum": ["SI", "NO"]}
    if out in {"cc/ppt", "cc o ppt", '"cc" o "ppt"'}:
        return {"type": "string", "enum": ["CC", "PPT"]}
    if out in {"bachillerato/otro", "bachillerato o otro", '"bachillerato" o "otro"'}:
        return {"type": "string", "enum": ["BACHILLERATO", "OTRO"]}
    if out in {"si/no/sin_datos", "si, no, sin_datos", 'si, no, sin datos'}:
        return {"type": "string", "enum": ["SI", "NO", "SIN_DATOS"]}

    if out.startswith("formato:"):
        fmt = out.split(":", 1)[1].strip()
        if fmt == "aaaammdd":
            return {"type": "string", "pattern": r"^\d{8}$"}
        if fmt == "ddmmyyyy":
            return {"type": "string", "pattern": r"^\d{2}-\d{2}-\d{4}$"}
        if fmt in {"dd/mm/yyyy", "d/m/yyyy"}:
            return {"type": "string", "pattern": r"^\d{1,2}/\d{1,2}/\d{4}$"}
        return {"type": "string", "pattern": f"^{re.escape(fmt)}$"}

    if out in {"string", "texto", "texto libre", "string libre", "texto plano"}:
        return {"type": "string"}
    if out in {"entero", "integer", "int", "numero", "número"}:
        return {"type": "integer"}
    if out in {"booleano", "bool"}:
        return {"type": "boolean"}

    if re.search(r"\b(entero|integer|int)\b", out):
        pattern = r"^\d+$" if "sin espacios" in out or "sin puntos" in out else None
        if pattern:
            return {"type": "string", "pattern": pattern}
        return {"type": "integer"}

    if "comillas" in out and "comentario" in out:
        return {"type": "string", "pattern": r'^"[^"]*"$'}

    if re.search(r"\bstring\b", out):
        return {"type": "string"}

    return None


def _validate_obligatorio(value: Any) -> bool | None:
    val = _clean(value).upper()
    if not val:
        return None
    if val in {"SI", "SÍ", "TRUE", "1", "YES"}:
        return True
    if val in {"NO", "FALSE", "0", "FALSE"}:
        return False
    return None


def validar_reglas_canonicas(
    ruta_ods: Path | str,
    hoja: str = "Hoja 1",
    strict: bool = True,
) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
    """Lee reglas.ods exactamente, sin saneamientos silenciosos.

    Retorna (catalogo, errores). Con strict=True lanza ReglasInvalidasError si hay errores.
    """
    ruta = Path(ruta_ods).resolve()
    df = pd.read_excel(str(ruta), engine="odf", sheet_name=hoja).copy()

    errores: list[dict[str, Any]] = []
    for col in REQUIRED_COLS:
        if col not in df.columns:
            errores.append({"fila": None, "columna": col, "tipo_documento": "", "error": f"Falta la columna obligatoria '{col}'"})

    catalogo: dict[int, dict[str, Any]] = {}
    tipo_a_id: dict[str, int] = {}
    req_ids: dict[str, tuple[int, str]] = {}

    df_trabajado = df.dropna(how="all").copy()

    for fila, (_, row) in enumerate(df_trabajado.iterrows(), start=1):
        tipo_doc = _clean(row.get("tipo de documento"))
        raw_id = row.get("id documento")
        desc_tipo = _clean(row.get("descripcion tipo de documento"))
        req_id = _clean(row.get("id_requisito"))
        desc_req = _clean(row.get("descripcion requisito"))
        output = _clean(row.get("output"))

        if not tipo_doc:
            errores.append({"fila": fila, "columna": "tipo de documento", "tipo_documento": "", "error": "Falta el tipo de documento"})
            continue

        if raw_id is None or pd.isna(raw_id):
            errores.append({"fila": fila, "columna": "id documento", "tipo_documento": tipo_doc, "error": "Falta id documento"})
            continue

        try:
            id_doc = int(float(raw_id))
        except Exception:
            errores.append({"fila": fila, "columna": "id documento", "tipo_documento": tipo_doc, "error": f"id documento no es entero: {raw_id}"})
            continue

        if id_doc <= 0:
            errores.append({"fila": fila, "columna": "id documento", "tipo_documento": tipo_doc, "error": "id documento debe ser positivo"})
            continue

        if id_doc not in catalogo:
            catalogo[id_doc] = {
                "id": id_doc,
                "documento": tipo_doc,
                "descripcion": desc_tipo,
                "obligatorio": None,
                "grupo_exclusion": None,
                "reqs": [],
            }

        if catalogo[id_doc]["documento"] != tipo_doc:
            errores.append({
                "fila": fila,
                "columna": "id documento",
                "tipo_documento": tipo_doc,
                "error": f"El id documento {id_doc} ya pertenece a {catalogo[id_doc]['documento']}",
            })
            continue

        tipo_a_id.setdefault(tipo_doc, id_doc)
        if tipo_a_id[tipo_doc] != id_doc:
            errores.append({
                "fila": fila,
                "columna": "tipo de documento",
                "tipo_documento": tipo_doc,
                "error": f"El tipo {tipo_doc} ya tiene id documento {tipo_a_id[tipo_doc]}",
            })
            continue

        if not desc_tipo:
            errores.append({"fila": fila, "columna": "descripcion tipo de documento", "tipo_documento": tipo_doc, "error": "Falta la descripción del tipo de documento"})

        if "obligatorio" in df.columns:
            val_ob = _validate_obligatorio(row.get("obligatorio"))
            if val_ob is None:
                errores.append({"fila": fila, "columna": "obligatorio", "tipo_documento": tipo_doc, "error": f"obligatorio inválido: {row.get('obligatorio')}"})
            else:
                catalogo[id_doc]["obligatorio"] = val_ob

        if "grupo_exclusion" in df.columns:
            catalogo[id_doc]["grupo_exclusion"] = _clean(row.get("grupo_exclusion")) or None

        if req_id and req_id in req_ids:
            first_id, first_tipo = req_ids[req_id]
            errores.append({
                "fila": fila,
                "columna": "id_requisito",
                "tipo_documento": tipo_doc,
                "error": f"id_requisito duplicado '{req_id}': primero en {first_id} {first_tipo}",
            })
        elif req_id:
            req_ids[req_id] = (id_doc, tipo_doc)

        if not desc_req and not req_id and not output:
            continue

        if desc_req and not req_id:
            errores.append({"fila": fila, "columna": "id_requisito", "tipo_documento": tipo_doc, "error": "Hay descripción de requisito sin id_requisito"})
            continue

        if desc_req:
            schema = _infer_output_schema(output)
            if schema is None:
                errores.append({"fila": fila, "columna": "output", "tipo_documento": tipo_doc, "error": f"output vacío o no reconocible para requisito {req_id or 'nan'}: {output}"})
                continue

            catalogo[id_doc]["reqs"].append({
                "id_requisito": req_id,
                "descripcion": desc_req,
                "output": output,
                "columna_excel": req_id,
                "schema": schema,
                "formato_validado": _formato_validado_canonico(schema),
            })

    for tipo_doc, id_doc in tipo_a_id.items():
        if catalogo.get(id_doc, {}).get("documento") != tipo_doc:
            errores.append({"fila": None, "columna": "tipo de documento", "tipo_documento": tipo_doc, "error": f"tipo de documento duplicado con id {id_doc}"})

    if errores and strict:
        raise ReglasInvalidasError(ruta, errores)

    return catalogo, errores


def construir_columnas_canonicas(
    catalogo: dict[int, dict[str, Any]],
    base_columns: list[str] | None = None,
    incluir_sistema: bool = True,
) -> list[str]:
    columnas = list(base_columns or BASE_COLUMNS)
    for id_doc in sorted(catalogo):
        tipo = catalogo[id_doc]["documento"]
        if incluir_sistema:
            columnas.extend([f"{tipo}_existe", f"{tipo}_numeroid", f"{tipo}_nombre"])
        for req in catalogo[id_doc]["reqs"]:
            columnas.append(req["id_requisito"])

    # Evitar duplicados silenciosos.
    if len(columnas) != len(set(columnas)):
        seen = set()
        clean: list[str] = []
        for col in columnas:
            if col not in seen:
                clean.append(col)
                seen.add(col)
        return clean
    return columnas


def construir_leyenda_canonica(
    catalogo: dict[int, dict[str, Any]],
    columnas: list[str],
    base_columns: list[str] | None = None,
    incluir_sistema: bool = True,
) -> pd.DataFrame:
    columnas = construir_columnas_canonicas(catalogo, base_columns, incluir_sistema)
    base_cols = list(base_columns or BASE_COLUMNS)

    filas: list[dict[str, Any]] = []
    for col in base_cols:
        filas.append({
            "origen": "base",
            "columna_excel": col,
            "id_documento": "",
            "tipo_documento": "",
            "id_requisito": "",
            "requisito": "campo de control del expediente",
            "output": "",
            "formato_validado": "",
            "obligatorio": "",
            "grupo_exclusion": "",
        })

    for id_doc in sorted(catalogo):
        info = catalogo[id_doc]
        tipo = info["documento"]
        if incluir_sistema:
            for col, req_desc, out_desc in (
                (f"{tipo}_existe", "El documento de este tipo existe en la carpeta", "SI/NO"),
                (f"{tipo}_numeroid", "Verificación de identidad", "SI/NO/SIN_DATOS"),
                (f"{tipo}_nombre", "Verificación de nombre", "SI/NO"),
            ):
                filas.append({
                    "origen": "sistema",
                    "columna_excel": col,
                    "id_documento": id_doc,
                    "tipo_documento": tipo,
                    "id_requisito": "",
                    "requisito": req_desc,
                    "output": out_desc,
                    "formato_validado": out_desc,
                    "obligatorio": "",
                    "grupo_exclusion": "",
                })

        for req in info["reqs"]:
            formato_str = req.get("formato_validado") or _formato_validado_canonico(req.get("schema", {}))

            filas.append({
                "origen": "reglas",
                "columna_excel": req["id_requisito"],
                "id_documento": id_doc,
                "tipo_documento": tipo,
                "id_requisito": req["id_requisito"],
                "requisito": req["descripcion"],
                "output": req["output"],
                "formato_validado": formato_str,
                "obligatorio": "INDETERMINADO" if info.get("obligatorio") is None else ("SI" if info.get("obligatorio") else "NO"),
                "grupo_exclusion": info.get("grupo_exclusion") or "",
            })

    return pd.DataFrame(filas, columns=LEGENDA_COLS)


def construir_report_reglas(
    ruta_ods: Path | str,
    hoja: str = "Hoja 1",
) -> pd.DataFrame:
    """Devuelve la leyenda canónica si el archivo es válido, o el reporte de errores si no."""
    ruta = Path(ruta_ods).resolve()
    catalogo, errores = validar_reglas_canonicas(ruta, hoja, strict=False)

    if errores:
        filas = []
        for err in errores:
            filas.append({
                "origen": "error_reglas",
                "fila": err.get("fila", ""),
                "columna": err.get("columna", ""),
                "tipo_documento": err.get("tipo_documento", ""),
                "error": err.get("error", ""),
            })
        return pd.DataFrame(filas, columns=["origen", "fila", "columna", "tipo_documento", "error"])

    columnas = construir_columnas_canonicas(catalogo)
    return construir_leyenda_canonica(catalogo, columnas)
