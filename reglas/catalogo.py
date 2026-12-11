"""Catálogo de tipos de documento leído de reglas.ods (con caché) y esquemas JSON de cada paso."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from automata_v2.reglas.reglas_canon import (
    ReglasInvalidasError,
    sanitar_schema_claude,
    validar_reglas_canonicas,
)


_CACHE_LOCK = threading.Lock()
_CACHE_ODS: dict[tuple[str, str], dict[int, dict[str, Any]]] = {}

# -------------------------- LECTURA Y CACHÉ DEL CATÁLOGO --------------------------

def limpiar_cache_catalogo() -> None:
    with _CACHE_LOCK:
        _CACHE_ODS.clear()


def _leer_catalogo_cache(ruta_ods: Path | str, hoja: str = "Hoja 1") -> dict[int, dict[str, Any]]:
    ruta_res = str(Path(ruta_ods).resolve())
    clave = (ruta_res, hoja)
    with _CACHE_LOCK:
        if clave not in _CACHE_ODS:
            catalogo, errores = validar_reglas_canonicas(Path(ruta_res), hoja, strict=False)
            if errores:
                raise ReglasInvalidasError(Path(ruta_res), errores)
            _CACHE_ODS[clave] = catalogo
        return _CACHE_ODS[clave]


def leer_catalogo_estructurado(ruta_ods: Path | str, hoja: str = "Hoja 1") -> dict[int, dict[str, Any]]:
    """Lee el catálogo canónico desde reglas.ods, sin saneamientos silenciosos."""
    return _leer_catalogo_cache(ruta_ods, hoja)


def mapa_tipo_a_id(ruta_ods: Path | str, hoja: str = "Hoja 1") -> dict[str, int]:
    cat = leer_catalogo_estructurado(ruta_ods, hoja)
    return {info["documento"]: id_doc for id_doc, info in cat.items()}


def id_por_tipo(ruta_ods: Path | str, tipo_documento: str, hoja: str = "Hoja 1") -> int:
    mapa = mapa_tipo_a_id(ruta_ods, hoja)
    if tipo_documento not in mapa:
        raise KeyError(f"Tipo de documento '{tipo_documento}' no existe en el catálogo {ruta_ods}")
    return mapa[tipo_documento]


def reqs_por_tipo(ruta_ods: Path | str, tipo_documento: str, hoja: str = "Hoja 1") -> list[dict[str, str]]:
    cat = leer_catalogo_estructurado(ruta_ods, hoja)
    for info in cat.values():
        if info["documento"] == tipo_documento:
            return info["reqs"]
    return []


def _bloques_catalogo(cat: dict[int, dict[str, Any]], ids: list[int]) -> str:
    return "\n\n".join(
        f'id_documento {i} — tipo_documento: "{cat[i]["documento"]}"\nDescripción: {cat[i]["descripcion"]}'
        for i in ids
    )


def ods_string(ruta_ods: Path | str, hoja: str = "Hoja 1") -> str:
    """Catálogo de tipos para clasificación (solo id, tipo y descripción).

    No incluye requisitos: se evalúan en el Paso 2 con sus propios id_requisito.
    Incluirlos en el Paso 1 induce al modelo a copiar etiquetas como "req1" o
    "comentario" como claves del JSON de clasificación.
    """
    cat = leer_catalogo_estructurado(ruta_ods, hoja)
    return _bloques_catalogo(cat, sorted(cat))


def ods_fila_con_otros_string(ruta_ods: Path | str, id_o_tipo: int | str, hoja: str = "Hoja 1") -> str:
    """Bloque heurístico (tipo sugerido + 'otros') solo con id, tipo y descripción.

    Igual que ``ods_string``, excluye requisitos para no contaminar el Paso 1
    con etiquetas tipo ``req1`` o la palabra ``comentario``.
    """
    cat = leer_catalogo_estructurado(ruta_ods, hoja)
    mapa = {info["documento"]: id_doc for id_doc, info in cat.items()}

    if isinstance(id_o_tipo, int) and id_o_tipo in cat:
        id_sug = id_o_tipo
    elif str(id_o_tipo).isdigit() and int(id_o_tipo) in cat:
        id_sug = int(id_o_tipo)
    elif str(id_o_tipo) in mapa:
        id_sug = mapa[str(id_o_tipo)]
    else:
        return ods_string(ruta_ods, hoja)

    ids_mostrar = [id_sug]
    id_otros = mapa.get("otros")
    if id_otros is not None and id_otros != id_sug:
        ids_mostrar.append(id_otros)

    return _bloques_catalogo(cat, ids_mostrar)


# -------------------------- ESQUEMAS JSON ESTRICTOS --------------------------

def _schema_clasificacion(cat: dict[int, dict[str, Any]], ids: list[int]) -> dict[str, Any]:
    """Esquema del Paso 1 restringido a los ids indicados (enteros puros para id_documento)."""
    propiedades = {
        "id_documento": {"type": "integer", "enum": ids},
        "tipo_documento": {"type": "string", "enum": [cat[i]["documento"] for i in ids]},
        "verificacion_identidad": {"type": "string", "enum": ["SI", "NO", "SIN_DATOS"]},
        "verificacion_nombre": {"type": "string", "enum": ["SI", "NO"]},
        "razon_clasificacion": {"type": "string"},
        "fiabilidad": {"type": "number"},
        "pagina_evidencia": {"type": "integer"},
        "texto_identificador": {"type": "string"},
        "evidencia_real": {"type": "boolean"},
    }
    return sanitar_schema_claude({
        "type": "object",
        "properties": propiedades,
        "required": list(propiedades),
        "additionalProperties": False,
    })


def schema_clasificador(ruta_ods: Path | str, hoja: str = "Hoja 1") -> dict[str, Any]:
    """JSON Schema para Paso 1 (clasificación + verificación) sobre todo el catálogo."""
    cat = leer_catalogo_estructurado(ruta_ods, hoja)
    return _schema_clasificacion(cat, sorted(cat))


def schema_clasificador_heuristico(ruta_ods: Path | str, id_sugerido: int | str, hoja: str = "Hoja 1") -> dict[str, Any]:
    """JSON Schema restringido al tipo sugerido y a 'otros' (segmentos de compilados)."""
    cat = leer_catalogo_estructurado(ruta_ods, hoja)
    mapa = {info["documento"]: id_doc for id_doc, info in cat.items()}
    if isinstance(id_sugerido, int) and id_sugerido in cat:
        id_sug = id_sugerido
    elif str(id_sugerido) in mapa:
        id_sug = mapa[str(id_sugerido)]
    else:
        return schema_clasificador(ruta_ods, hoja)

    ids_permitidos = [id_sug]
    id_otros = mapa.get("otros")
    if id_otros is not None and id_otros != id_sug:
        ids_permitidos.append(id_otros)
    return _schema_clasificacion(cat, ids_permitidos)


def schema_requisitos(reqs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """JSON Schema para Paso 2: únicamente los id_requisito del tipo detectado."""
    if not reqs:
        return None

    props = {}
    for req in reqs:
        schema = sanitar_schema_claude(req.get("schema") or {"type": "string"})
        props[req["id_requisito"]] = {
            "anyOf": [
                schema,
                {"type": "null"},
            ]
        }

    return {
        "type": "object",
        "properties": props,
        "required": list(props.keys()),
        "additionalProperties": False,
    }


def schema_segmentador(ruta_ods: Path | str, hoja: str = "Hoja 1") -> dict[str, Any]:
    """JSON Schema del segmentador de compilados."""
    cat = leer_catalogo_estructurado(ruta_ods, hoja)
    ids_validos = sorted(cat.keys())
    tipos = [cat[i]["documento"] for i in ids_validos]

    return sanitar_schema_claude({
        "type": "object",
        "properties": {
            "segmentos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "pagina_inicio": {"type": "integer"},
                        "pagina_fin": {"type": "integer"},
                        "id_documento": {"type": "integer", "enum": ids_validos},
                        "tipo_documento": {"type": "string", "enum": tipos},
                    },
                    "required": ["pagina_inicio", "pagina_fin", "id_documento", "tipo_documento"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["segmentos"],
        "additionalProperties": False,
    })
