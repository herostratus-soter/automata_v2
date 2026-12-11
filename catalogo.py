"""Lectura canónica y thread-safe de reglas.ods, con construcción de esquemas JSON puros para Claude."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pandas as pd

from automata_v2.reglas_canon import (
    ReglasInvalidasError,
    sanitar_schema_claude,
    validar_reglas_canonicas,
)


_CACHE_LOCK = threading.Lock()
_CACHE_ODS: dict[tuple[str, str], dict[int, dict[str, Any]]] = {}


# -------------------------- CONTEXTOS OFICIALES DEL AGENTE --------------------------

CONTEXTO_VERIFICADOR = """Eres un identificador y examinador de documentos determinista. Examina cada archivo con OCR exhaustivo, sin importar el nombre del archivo, únicamente el contenido.

CLASIFICACIÓN: asigna el documento a uno de los tipos del catálogo siguiente, según su PROPÓSITO/CONTENIDO PRINCIPAL, no según su formato (carné, carta, certificado, constancia). Si no encaja claramente en ninguno, usa "otros".
"otros" es una respuesta válida y esperada, no un último recurso. Úsala con la misma comodidad que cualquier otra categoría del catálogo. Clasifica en una categoría específica solo si el documento cumple sus características centrales, no solo si comparte alguna palabra, tema, o mención superficial con ella. Ante duda razonable entre una categoría específica y "otros", responde "otros".

VERIFICACIÓN DE IDENTIDAD (número de identificación), reglas en este orden:
1. Si el documento no contiene ningún número de identificación de persona natural -> SIN_DATOS.
2. Si contiene un número de identificación y coincide exactamente con el id del sujeto entregado en la petición -> SI.
3. Si contiene un número de identificación distinto al del sujeto -> NO.

VERIFICACIÓN DE NOMBRE, reglas en este orden:
1. Si el documento no menciona ningún nombre de persona -> NO.
2. Considera que el nombre coincide (SI) si contiene las mismas palabras que el nombre del sujeto, sin importar el orden, mayúsculas/minúsculas, tildes, o si falta/sobra un segundo nombre o apellido.
3. Si el nombre encontrado comparte como máximo un apellido o nombre en común con el del sujeto -> NO.

Responde únicamente usando la herramienta estructurada indicada, sin saludos ni texto adicional.
Devuelve EXACTAMENTE las claves del esquema; no agregues campos adicionales como "comentario", "req1" ni similares.
Además, incluye "razon_clasificacion": una explicación breve (máximo 15 palabras) de por qué elegiste ese tipo de documento y no otro parecido.
Incluye "fiabilidad": un número de 0.0 a 1.0 que indica qué tan seguro estás de la clasificación (1.0 = certeza total, 0.0 = pura conjetura).

EVIDENCIA OBLIGATORIA:
- "pagina_evidencia": página 1-indexada donde ves la evidencia real del tipo.
- "texto_identificador": fragmento literal visible, sin inventar.
- "evidencia_real": true solo si la página muestra un documento real; false si es lista, índice, checklist, control, tabla, casilla, cobertura, referencia suelta o solo nombre.

Catálogo de tipos de documento:
"""

CONTEXTO_VERIFICADOR_HEURISTICO = """Eres un identificador y examinador de documentos determinista.
Este archivo ya viene pre-clasificado por un paso de segmentación previo, con el tipo indicado más abajo.
Confirma esa clasificación si el documento realmente corresponde a ese tipo. Si al examinarlo ves que NO corresponde, DEBES cambiar tanto "tipo_documento" como "id_documento" al valor correspondiente a "otros" indicado abajo y explicar por qué en razon_clasificacion.

VERIFICACIÓN DE IDENTIDAD (número de identificación), reglas en este orden:
1. Si el documento no contiene ningún número de identificación de persona natural -> SIN_DATOS.
2. Si contiene un número de identificación y coincide exactamente con el id del sujeto entregado en la petición -> SI.
3. Si contiene un número de identificación distinto al del sujeto -> NO.

VERIFICACIÓN DE NOMBRE, reglas en este orden:
1. Si el documento no menciona ningún nombre de persona -> NO.
2. Considera que el nombre coincide (SI) si contiene las mismas palabras que el nombre del sujeto, sin importar el orden, mayúsculas/minúsculas, tildes, o si falta/sobra un segundo nombre o apellido.
3. Si el nombre encontrado comparte como máximo un apellido o nombre en común con el del sujeto -> NO.

Responde únicamente usando la herramienta estructurada indicada, sin saludos ni texto adicional.
Devuelve EXACTAMENTE las claves del esquema; no agregues campos adicionales como "comentario", "req1" ni similares.
Además, incluye "razon_clasificacion": una explicación breve (máximo 15 palabras).
Incluye "fiabilidad": un número de 0.0 a 1.0 que indica qué tan seguro estás de la clasificación.

EVIDENCIA OBLIGATORIA:
- "pagina_evidencia": página 1-indexada donde ves la evidencia real del tipo.
- "texto_identificador": fragmento literal visible, sin inventar.
- "evidencia_real": true solo si la página muestra un documento real; false si es lista, índice, checklist, control, tabla, casilla, cobertura, referencia suelta o solo nombre.

Opciones válidas para este segmento (tipo sugerido + fallback "otros"):
"""

CONTEXTO_REQUISITOS = """Eres un evaluador determinista de requisitos documentales.
Ya se clasificó este documento en el paso 1. Ahora evalúa ÚNICAMENTE los requisitos indicados en el paso 2, siguiendo estrictamente el formato esperado de cada uno.
Usa como claves EXACTAMENTE los id_requisito listados (por ejemplo "otros_comentario"); nunca uses etiquetas como "req1", "req2" ni agregues campos como "comentario".
Devuelve exactamente los campos indicados, sin agregar ni omitir ninguno. No devuelvas null a menos que el dato realmente no exista o no sea legible en el documento.
Responde únicamente usando la herramienta estructurada indicada, sin texto adicional.

Requisitos a evaluar:
"""

CONTEXTO_SEGMENTADOR = """Examina este PDF compilado, que contiene varios documentos distintos pegados en un mismo archivo.

Un documento nuevo EMPIEZA solo cuando cambia alguna de estas señales:
- Cambia el membrete, logo, o entidad emisora del documento.
- Cambia claramente el tipo de trámite o propósito del documento (ej. pasa de un certificado a un contrato).
- La numeración de página se reinicia (ej. vuelve a decir "Página 1 de X").

Un documento NO termina solo porque:
- Cambia el formato visual de una página a otra (texto corrido, tabla, firma) si sigue siendo el mismo trámite.
- Hay una firma, sello, o página de anexo que pertenece al mismo documento.
- La numeración de página continúa de forma consecutiva (ej. "Página 3 de 9" seguida de "Página 4 de 9") — eso indica que es EL MISMO documento multipágina, no uno nuevo por página.

Las páginas deben reportarse 1-indexadas e inclusivas (pagina_inicio >= 1, pagina_fin <= total de páginas de este PDF).
Para cada segmento identificado, clasifícalo con el mismo criterio de precisión que usarías para un documento suelto: usa "otros" (con su id_documento correspondiente) si no encaja claramente en ninguna categoría, no fuerces una categoría por parecido superficial.

Tener en cuenta que los certificados de cursos otorgados por Salesland (curso_etica, curso_cultura, curso_transparencia, curso_otro) pueden estar seguidos y parecer un documento continuo pero en realidad ser certificados diferentes.

Catálogo de tipos de documento:
"""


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


def ods_string(ruta_ods: Path | str, hoja: str = "Hoja 1") -> str:
    """Catálogo de tipos para clasificación (solo id, tipo y descripción).

    No incluye requisitos: se evalúan en el Paso 2 con sus propios id_requisito.
    Incluirlos en el Paso 1 induce al modelo a copiar etiquetas como "req1" o
    "comentario" como claves del JSON de clasificación.
    """
    cat = leer_catalogo_estructurado(ruta_ods, hoja)
    bloques = []
    for id_doc in sorted(cat):
        info = cat[id_doc]
        bloques.append(
            f'id_documento {id_doc} — tipo_documento: "{info["documento"]}"\n'
            f'Descripción: {info["descripcion"]}'
        )
    return "\n\n".join(bloques)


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

    bloques = []
    for id_doc in ids_mostrar:
        info = cat[id_doc]
        bloques.append(
            f'id_documento {id_doc} — tipo_documento: "{info["documento"]}"\n'
            f'Descripción: {info["descripcion"]}'
        )
    return "\n\n".join(bloques)


# -------------------------- ESQUEMAS JSON ESTRICTOS (CLAUDE) --------------------------

def schema_clasificador(ruta_ods: Path | str, hoja: str = "Hoja 1") -> dict[str, Any]:
    """JSON Schema para Paso 1 (clasificación + verificación). Usa enteros puros para id_documento."""
    cat = leer_catalogo_estructurado(ruta_ods, hoja)
    ids_validos = sorted(cat.keys())
    tipos = [cat[i]["documento"] for i in ids_validos]

    return sanitar_schema_claude({
        "type": "object",
        "properties": {
            "id_documento": {"type": "integer", "enum": ids_validos},
            "tipo_documento": {"type": "string", "enum": tipos},
            "verificacion_identidad": {"type": "string", "enum": ["SI", "NO", "SIN_DATOS"]},
            "verificacion_nombre": {"type": "string", "enum": ["SI", "NO"]},
            "razon_clasificacion": {"type": "string"},
            "fiabilidad": {"type": "number"},
            "pagina_evidencia": {"type": "integer"},
            "texto_identificador": {"type": "string"},
            "evidencia_real": {"type": "boolean"},
        },
        "required": [
            "id_documento",
            "tipo_documento",
            "verificacion_identidad",
            "verificacion_nombre",
            "razon_clasificacion",
            "fiabilidad",
            "pagina_evidencia",
            "texto_identificador",
            "evidencia_real",
        ],
        "additionalProperties": False,
    })


def schema_clasificador_heuristico(ruta_ods: Path | str, id_sugerido: int | str, hoja: str = "Hoja 1") -> dict[str, Any]:
    """JSON Schema restringido al tipo sugerido y a 'otros' (eliminando posibilidad de 4_otros.json)."""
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
    tipos_permitidos = [cat[i]["documento"] for i in ids_permitidos]

    return sanitar_schema_claude({
        "type": "object",
        "properties": {
            "id_documento": {"type": "integer", "enum": ids_permitidos},
            "tipo_documento": {"type": "string", "enum": tipos_permitidos},
            "verificacion_identidad": {"type": "string", "enum": ["SI", "NO", "SIN_DATOS"]},
            "verificacion_nombre": {"type": "string", "enum": ["SI", "NO"]},
            "razon_clasificacion": {"type": "string"},
            "fiabilidad": {"type": "number"},
            "pagina_evidencia": {"type": "integer"},
            "texto_identificador": {"type": "string"},
            "evidencia_real": {"type": "boolean"},
        },
        "required": [
            "id_documento",
            "tipo_documento",
            "verificacion_identidad",
            "verificacion_nombre",
            "razon_clasificacion",
            "fiabilidad",
            "pagina_evidencia",
            "texto_identificador",
            "evidencia_real",
        ],
        "additionalProperties": False,
    })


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
