"""Gate determinista de evidencia y guardado canónico de los JSON de resultado."""

from __future__ import annotations

import threading
import unicodedata
from pathlib import Path
from typing import Any

from automata_v2.nucleo.persistencia import escritura_atomica_json
from automata_v2.reglas.catalogo import id_por_tipo


TERMINOS_EVIDENCIA_EXCLUIDA = {"lista", "índice", "checklist", "control", "tabla", "casilla", "cobertura"}
# Términos inherentes a documentos legítimos de cada tipo: el certificado ARL muestra "EN COBERTURA" y "listado",
# estado "EN COBERTURA", las pruebas psicotécnicas traen "TABLA DE HABILIDADES" y el formato
# checklist es por definición una lista con casillas; escanearlos descartaría documentos reales.
TERMINOS_EXENTOS_POR_TIPO = {
    "checklist_documentos": set(TERMINOS_EVIDENCIA_EXCLUIDA),
    "arl": {"cobertura", "lista"},  # "siguiente listado" figura en el certificado ARL Sura
    "pruebas_psicotecnicas": {"tabla", "casilla"},
}


def validar_evidencia_clasificacion(resultado: dict[str, Any], unidad: dict[str, Any]) -> dict[str, Any]:
    """Gate determinista: una clasificación solo cuenta si hay página, texto y documento real.

    Los términos de exclusión se evalúan solo sobre `texto_identificador` (la razón de
    clasificación es una explicación del modelo, no evidencia del documento) y se omite
    todo término inherente al tipo clasificado según `TERMINOS_EXENTOS_POR_TIPO`.
    """
    texto = str(resultado.get("texto_identificador", "")).strip()
    texto_bajo = texto.lower()
    tipo = str(resultado.get("tipo_documento", "") or "")
    exclusion_terms = TERMINOS_EVIDENCIA_EXCLUIDA - TERMINOS_EXENTOS_POR_TIPO.get(tipo, set())

    if not resultado.get("evidencia_real", False):
        motivo = "evidencia_real=false"
    elif not texto:
        motivo = "texto_identificador vacío"
    elif any(term in texto_bajo for term in exclusion_terms):
        motivo = "evidencia excluida: lista/checklist/control"
    else:
        try:
            pagina = int(resultado.get("pagina_evidencia", 0))
            g_ini = int(unidad.get("rango_global_inicio", 1))
            g_fin = int(unidad.get("rango_global_fin", 1))
            local_max = max(1, g_fin - g_ini + 1)

            if g_ini <= pagina <= g_fin:
                pagina_local = pagina - g_ini + 1
                pagina_global = pagina
            elif 1 <= pagina <= local_max:
                pagina_local = pagina
                pagina_global = g_ini + pagina - 1
            else:
                pagina_local = None
                pagina_global = None

            if pagina_global is not None:
                resultado["pagina_evidencia_local"] = pagina_local
                resultado["pagina_evidencia_global"] = pagina_global
                resultado["pagina_evidencia"] = pagina_global
                motivo = ""
            else:
                motivo = f"pagina_evidencia fuera de rango {g_ini}-{g_fin}"
        except Exception:
            motivo = "pagina_evidencia inválida"

    resultado["evidencia_validacion_motivo"] = motivo
    resultado["descartado_por_evidencia"] = bool(motivo)
    if motivo:
        resultado["evidencia_real"] = False
        resultado["verificacion_identidad"] = "NO"
        resultado["verificacion_nombre"] = "NO"

    return resultado


def normalizar_ciudad(valor: str) -> str:
    """Estandariza campos *_ciudad a MAYÚSCULAS sin tildes (formato canónico del seguimiento)."""
    nfd = unicodedata.normalize("NFD", valor)
    sin_tildes = "".join(c for c in nfd if unicodedata.category(c) != "Mn")
    return sin_tildes.strip().upper()


def guardar_json_resultado(
    resultado: dict[str, Any],
    carpeta_salida: Path,
    lock: threading.RLock,
    catalogo_path: Path,
) -> Path:
    """Guarda el JSON con lock y nombre canónico '<id>_<tipo>.json' (sufijo _N si ya existe)."""
    tipo = resultado["tipo_documento"]
    id_canonico = id_por_tipo(catalogo_path, tipo)
    resultado["id_documento"] = id_canonico
    fiab = float(resultado.get("fiabilidad", 0.0) or 0.0)
    resultado["fiabilidad"] = max(0.0, min(1.0, fiab))
    for clave, valor in list(resultado.items()):
        if clave.endswith("_ciudad") and isinstance(valor, str) and valor.strip():
            resultado[clave] = normalizar_ciudad(valor)

    base = f"{id_canonico}_{tipo}"
    with lock:
        carpeta_salida.mkdir(parents=True, exist_ok=True)
        ruta_json = carpeta_salida / f"{base}.json"
        contador = 1
        while ruta_json.exists():
            ruta_json = carpeta_salida / f"{base}_{contador}.json"
            contador += 1
        escritura_atomica_json(ruta_json, resultado)
    return ruta_json
