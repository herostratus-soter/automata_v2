"""Orquestador de clasificación, requisitos, segunda pasada (compilados) y reconciliación 3-partes.

Conserva explícitamente el algoritmo en DOS pasos por documento/segmento:
  - Paso 1: Clasificación + verificación de identidad/nombre + fiabilidad.
  - Paso 2: Evaluación de requisitos propios del tipo detectado (si existen).

Y en compilados (segunda pasada):
  - Segmentación de rangos -> partición temporal controlada en RUTA_TEMP_SEGMENTOS ->
    Pasada heurística en dos pasos (con fallback explícito a 'otros' id=32) ->
    eliminación limpia de PDFs temporales en finally mientras los JSONs persisten.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pypdf

from automata_v2.catalogo import (
    CONTEXTO_REQUISITOS,
    CONTEXTO_SEGMENTADOR,
    CONTEXTO_VERIFICADOR,
    CONTEXTO_VERIFICADOR_HEURISTICO,
    id_por_tipo,
    ods_fila_con_otros_string,
    ods_string,
    reqs_por_tipo,
    schema_clasificador,
    schema_clasificador_heuristico,
    schema_requisitos,
    schema_segmentador,
)
from automata_v2.clientes_ia import (
    ClienteAnthropicHaiku,
    ClienteIA,
    calcular_costo_usd,
    cargar_estado_batch,
    crear_cliente_ia,
    guardar_estado_batch,
)
from automata_v2.config import ConfigSistema
from automata_v2.estado import (
    EstadoCarpeta,
    EstadoLote,
    normalizar_estado_carpeta,
    reconciliar_checklists_y_estados,
    escritura_atomica_json,
)
from automata_v2.humano_ods import generar_checklist_humano_carpeta, generar_checklist_humano_lote


log = logging.getLogger("automata_v2")


def _persona_log(exp: dict[str, Any]) -> str:
    return exp.get("nombre_sujeto") or exp.get("carpeta_nombre_original") or exp.get("expediente_key") or ""


def _unidad_requiere_vision_local(unidad: dict[str, Any], cfg: ConfigSistema) -> bool:
    modo = cfg.local_modo_pdf
    mime = str(unidad.get("tipo_mime_envio") or "")
    if mime.startswith("image/"):
        return True
    if mime != "application/pdf" or modo == "texto":
        return False
    if modo in ("imagen", "completo"):
        return True
    paginas = int(unidad.get("paginas", unidad.get("total_paginas_origen", 0)) or 0)
    con_texto = unidad.get("paginas_con_texto")
    if con_texto is None:
        return True
    return int(con_texto or 0) < paginas


def _limpiar_cache_local(cliente: ClienteIA, cfg: ConfigSistema) -> None:
    if cfg.proveedor_ia == "local" and hasattr(cliente, "limpiar_cache_expediente"):
        cliente.limpiar_cache_expediente()


# -------------------------- GUARDADO SEGURO DE JSONs DE SALIDA --------------------------

TERMINOS_EVIDENCIA_EXCLUIDA = {"lista", "índice", "checklist", "control", "tabla", "casilla", "cobertura"}
# Términos inherentes a documentos legítimos de cada tipo: el certificado ARL muestra el
# estado "EN COBERTURA", las pruebas psicotécnicas traen "TABLA DE HABILIDADES" y el formato
# checklist es por definición una lista con casillas; escanearlos descartaría documentos reales.
TERMINOS_EXENTOS_POR_TIPO = {
    "checklist_documentos": set(TERMINOS_EVIDENCIA_EXCLUIDA),
    "arl": {"cobertura"},
    "pruebas_psicotecnicas": {"tabla", "casilla"},
}


def _validar_evidencia_clasificacion(
    resultado: dict[str, Any],
    unidad: dict[str, Any],
    exp: dict[str, Any],
) -> dict[str, Any]:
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
    if motivo:
            resultado["descartado_por_evidencia"] = True
            resultado["evidencia_real"] = False
            resultado["verificacion_identidad"] = "NO"
            resultado["verificacion_nombre"] = "NO"
    else:
        resultado["descartado_por_evidencia"] = False

    return resultado


def _normalizar_ciudad(valor: str) -> str:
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
    """Guarda JSON con lock (fin condición de carrera TOCTOU) y nombre canónico '<id>_<tipo>.json'."""
    tipo = resultado["tipo_documento"]
    id_canonico = id_por_tipo(catalogo_path, tipo)
    resultado["id_documento"] = id_canonico
    fiab = float(resultado.get("fiabilidad", 0.0) or 0.0)
    resultado["fiabilidad"] = max(0.0, min(1.0, fiab))
    for clave, valor in list(resultado.items()):
        if clave.endswith("_ciudad") and isinstance(valor, str) and valor.strip():
            resultado[clave] = _normalizar_ciudad(valor)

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


def _prompt_usuario_unidad(unidad: dict[str, Any], exp: dict[str, Any]) -> str:
    lineas = [
        f"id: {exp['id_sujeto']}",
        f"tipo_id: {exp['tipo_id']}",
        f"sujeto: {exp['carpeta_nombre_original']}",
    ]
    if unidad.get("rol_split", "completo") != "completo":
        lineas.append(
            f"[NOTA DE FRAGMENTO: Estás leyendo la parte '{unidad['rol_split']}' "
            f"(páginas {unidad['rango_global_inicio']}-{unidad['rango_global_fin']} de "
            f"{unidad['total_paginas_origen']} totales del archivo '{unidad.get('nombre_original', '')}').]"
        )
    return "\n".join(lineas)


# -------------------------- SEGMENTACIÓN SEGURA EN RUTA_TEMP_SEGMENTOS --------------------------

def crear_plan_y_pdfs_segmentos(
    ruta_pdf_staging: Path,
    segmentos_ia: list[dict[str, Any]],
    unidad: dict[str, Any],
    dir_temp_seg_exp: Path,
    catalogo_path: Path,
) -> list[dict[str, Any]]:
    """Valida rangos del segmentador (1-indexados <= N) y genera trozos PDF temporales."""
    if not segmentos_ia:
        raise ValueError("El segmentador devolvió 0 segmentos para un documento marcado como compilado")

    reader = pypdf.PdfReader(str(ruta_pdf_staging), strict=False)
    total_local = len(reader.pages)
    if total_local <= 0:
        raise ValueError("El compilado no contiene páginas legibles")

    dir_temp_seg_exp.mkdir(parents=True, exist_ok=True)
    g_base = int(unidad.get("rango_global_inicio", 1))
    plan: list[dict[str, Any]] = []

    for idx, seg in enumerate(segmentos_ia, start=1):
        p_ini = int(seg["pagina_inicio"])
        p_fin = int(seg["pagina_fin"])
        if p_ini < 1 or p_fin < p_ini or p_fin > total_local:
            raise ValueError(
                f"Segmento fuera de rango ({p_ini}-{p_fin}) en PDF de {total_local} páginas"
            )
        tipo_seg = str(seg["tipo_documento"]).strip()
        id_seg = id_por_tipo(catalogo_path, tipo_seg)
        g_ini = g_base + p_ini - 1
        g_fin = g_base + p_fin - 1

        writer = pypdf.PdfWriter()
        for p in range(p_ini - 1, p_fin):
            writer.add_page(reader.pages[p])

        seg_id = f"{unidad['unidad_id']}__seg{idx:03d}_p{g_ini}-{g_fin}"
        ruta_seg = dir_temp_seg_exp / f"{seg_id}.pdf"
        with open(ruta_seg, "wb") as f:
            writer.write(f)

        plan.append({
            "segmento_id": seg_id,
            "pagina_inicio": p_ini,
            "pagina_fin": p_fin,
            "rango_global_inicio": g_ini,
            "rango_global_fin": g_fin,
            "id_documento": id_seg,
            "tipo_documento": tipo_seg,
            "ruta_temp": str(ruta_seg),
        })
    return plan


def asegurar_pdf_segmento(
    unidad: dict[str, Any],
    seg_info: dict[str, Any],
    cfg: ConfigSistema,
) -> Path:
    """Reconstruye el trozo PDF temporal bajo RUTA_TEMP_SEGMENTOS si un reintento no lo encuentra en disco."""
    ruta_staging = cfg.ruta_staging / unidad["ruta_staging_rel"]
    dir_temp = cfg.ruta_temp_segmentos / unidad["unidad_id"]
    dir_temp.mkdir(parents=True, exist_ok=True)
    ruta_seg = dir_temp / f"{seg_info['segmento_id']}.pdf"
    if ruta_seg.exists() and ruta_seg.stat().st_size > 0:
        return ruta_seg

    reader = pypdf.PdfReader(str(ruta_staging), strict=False)
    p_ini = int(seg_info["pagina_inicio_local"])
    p_fin = int(seg_info["pagina_fin_local"])
    writer = pypdf.PdfWriter()
    for p in range(p_ini - 1, p_fin):
        writer.add_page(reader.pages[p])
    with open(ruta_seg, "wb") as f:
        writer.write(f)
    return ruta_seg


# -------------------------- FLUJO EN DOS PASOS POR UNIDAD Y SEGMENTO --------------------------

def ciclo_unidad_dos_pasos(
    unidad: dict[str, Any],
    exp: dict[str, Any],
    cfg: ConfigSistema,
    cliente: ClienteIA,
    estado_carpeta: EstadoCarpeta,
    carpeta_salida: Path,
    lock_salida: threading.RLock,
    contador_escalados: Counter | None = None,
    lock_contador: threading.Lock | None = None,
) -> dict[str, Any]:
    """Ejecuta Paso 1 (clasificación) -> Paso 2 (requisitos si no es compilado y tiene reqs)."""
    ruta_archivo = cfg.ruta_staging / unidad["ruta_staging_rel"]
    mime = unidad["tipo_mime_envio"]
    prompt_usr = _prompt_usuario_unidad(unidad, exp)
    log_context = f"{_persona_log(exp)} | {exp.get('expediente_key', '')} | {unidad.get('unidad_id', '')}"

    sistema_p1 = CONTEXTO_VERIFICADOR + ods_string(cfg.ruta_ods_reglas)
    schema_p1 = schema_clasificador(cfg.ruta_ods_reglas)
    effort_p1 = "low" if int(unidad.get("paginas", 1)) <= cfg.max_pags_thinking_low else "medium"
    kwargs_unidad = {"unidad": unidad} if cfg.proveedor_ia == "local" else {}

    # PASO 1: Clasificación + identidad/nombre
    r1 = cliente.invocar_con_escalado_fiabilidad(
        ruta_archivo=ruta_archivo,
        mime_type=mime,
        prompt_usuario=prompt_usr,
        sistema_cacheado=sistema_p1,
        schema_dict=schema_p1,
        effort_inicial=effort_p1,
        max_tokens=cfg.max_tokens_salida_clasif,
        log_context=log_context,
        **kwargs_unidad,
    )
    resultado = dict(r1["json_obj"])
    resultado["ia_validacion"] = {"paso1": dict(r1.get("validacion") or {})}
    costo_total = float(r1["costo_usd"])
    thinking_usado = r1["thinking_usado"]

    if r1.get("escalado") and contador_escalados is not None:
        if lock_contador is not None:
            with lock_contador:
                contador_escalados["escalados"] += 1
        else:
            contador_escalados["escalados"] += 1

    id_canonico = id_por_tipo(cfg.ruta_ods_reglas, resultado["tipo_documento"])
    resultado["id_documento"] = id_canonico
    _validar_evidencia_clasificacion(resultado, unidad, exp)

    # PASO 2: Evaluar requisitos propios (si aplica)
    reqs = reqs_por_tipo(cfg.ruta_ods_reglas, resultado["tipo_documento"])
    if reqs and resultado["tipo_documento"] != "compilado" and not resultado.get("descartado_por_evidencia"):
        ctx_reqs = CONTEXTO_REQUISITOS + "\n".join(
            f"- {r['id_requisito']}: {r['descripcion']} -> formato: {r['output']}" for r in reqs
        )
        r2 = cliente.invocar_estructurado(
            ruta_archivo=ruta_archivo,
            mime_type=mime,
            prompt_usuario=prompt_usr,
            sistema_cacheado=ctx_reqs,
            schema_dict=schema_requisitos(reqs) or {},
            effort="medium",
            max_tokens=cfg.max_tokens_salida_reqs,
            log_context=log_context,
            **kwargs_unidad,
        )
        resultado.update(r2["json_obj"])
        resultado["ia_validacion"]["paso2"] = dict(r2.get("validacion") or {})
        costo_total += float(r2["costo_usd"])

    # Trazabilidad completa y de coordenadas globales para reconciliación 3-partes
    resultado.update({
        "ruta": unidad["ruta_staging_rel"],
        "ruta_original": next(
            (a["ruta_original_rel"] for a in exp["archivos_originales"] if a["archivo_orig_id"] == unidad["archivo_orig_id"]),
            "",
        ),
        "expediente_key": exp["expediente_key"],
        "unidad_id": unidad["unidad_id"],
        "archivo_orig_id": unidad["archivo_orig_id"],
        "split_grupo_id": unidad["split_grupo_id"],
        "rol_split": unidad["rol_split"],
        "rango_global_inicio": unidad["rango_global_inicio"],
        "rango_global_fin": unidad["rango_global_fin"],
        "total_paginas_origen": unidad["total_paginas_origen"],
        "punto_corte_siguiente": unidad.get("punto_corte_siguiente"),
        "es_segmento": False,
        "costo_usd": round(costo_total, 6),
    })

    ruta_json = guardar_json_resultado(resultado, carpeta_salida, lock_salida, cfg.ruta_ods_reglas)
    estado_carpeta.actualizar_unidad(
        unidad["unidad_id"],
        persistir=True,
        ok=True,
        estado="COMPLETADO",
        sha256_staging=unidad["sha256_staging"],
        tipo_documento=resultado["tipo_documento"],
        id_documento=resultado["id_documento"],
        fiabilidad=resultado["fiabilidad"],
        thinking_usado=thinking_usado,
        costo_usd=round(costo_total, 6),
        json_rel=ruta_json.name,
        error="",
    )
    return {"ok": True, "resultado": resultado, "costo_usd": costo_total}


def ciclo_segmento_dos_pasos(
    unidad: dict[str, Any],
    seg_info: dict[str, Any],
    exp: dict[str, Any],
    cfg: ConfigSistema,
    cliente: ClienteIA,
    estado_carpeta: EstadoCarpeta,
    carpeta_salida: Path,
    lock_salida: threading.RLock,
    contador_escalados: Counter | None = None,
    lock_contador: threading.Lock | None = None,
) -> dict[str, Any]:
    """Ejecuta los DOS pasos sobre un segmento temporal y limpia el PDF temporal en finally."""
    ruta_seg = asegurar_pdf_segmento(unidad, seg_info, cfg)
    seg_id = seg_info["segmento_id"]
    id_sug = int(seg_info["id_sugerido"])
    tipo_sug = seg_info["tipo_sugerido"]

    try:
        prompt_usr = (
            f"id: {exp['id_sujeto']}\n"
            f"tipo_id: {exp['tipo_id']}\n"
            f"sujeto: {exp['carpeta_nombre_original']}\n"
            f"tipo sugerido: {tipo_sug} (id_documento={id_sug})"
        )
        ctx_heur = CONTEXTO_VERIFICADOR_HEURISTICO + ods_fila_con_otros_string(cfg.ruta_ods_reglas, id_sug)
        sch_heur = schema_clasificador_heuristico(cfg.ruta_ods_reglas, id_sug)
        log_context = f"{_persona_log(exp)} | {seg_id}"

        # PASO 1 heurístico (medium para alta precisión + schema restringido {sugerido, otros})
        r1 = cliente.invocar_con_escalado_fiabilidad(
            ruta_archivo=ruta_seg,
            mime_type="application/pdf",
            prompt_usuario=prompt_usr,
            sistema_cacheado=ctx_heur,
            schema_dict=sch_heur,
            effort_inicial="medium",
            max_tokens=cfg.max_tokens_salida_clasif,
            log_context=log_context,
        )
        resultado = dict(r1["json_obj"])
        resultado["ia_validacion"] = {"paso1": dict(r1.get("validacion") or {})}
        costo_total = float(r1["costo_usd"])

        if r1.get("escalado") and contador_escalados is not None:
            if lock_contador is not None:
                with lock_contador:
                    contador_escalados["escalados"] += 1
            else:
                contador_escalados["escalados"] += 1

        resultado["id_documento"] = id_por_tipo(cfg.ruta_ods_reglas, resultado["tipo_documento"])
        _validar_evidencia_clasificacion(resultado, seg_info, exp)

        # PASO 2: Requisitos del tipo efectivo (si no bajó a 'otros' o si ese tipo tiene reqs)
        reqs = reqs_por_tipo(cfg.ruta_ods_reglas, resultado["tipo_documento"])
        if reqs and not resultado.get("descartado_por_evidencia"):
            ctx_reqs = CONTEXTO_REQUISITOS + "\n".join(
                f"- {r['id_requisito']}: {r['descripcion']} -> formato: {r['output']}" for r in reqs
            )
            r2 = cliente.invocar_estructurado(
                ruta_archivo=ruta_seg,
                mime_type="application/pdf",
                prompt_usuario=prompt_usr,
                sistema_cacheado=ctx_reqs,
                schema_dict=schema_requisitos(reqs) or {},
                effort="medium",
                max_tokens=cfg.max_tokens_salida_reqs,
                log_context=log_context,
            )
            resultado.update(r2["json_obj"])
            resultado["ia_validacion"]["paso2"] = dict(r2.get("validacion") or {})
            costo_total += float(r2["costo_usd"])

        g_ini = int(seg_info["rango_global_inicio"])
        g_fin = int(seg_info["rango_global_fin"])
        resultado.update({
            "ruta": f"{unidad['ruta_staging_rel']} (páginas {g_ini}-{g_fin})",
            "expediente_key": exp["expediente_key"],
            "unidad_id": unidad["unidad_id"],
            "archivo_orig_id": unidad["archivo_orig_id"],
            "split_grupo_id": unidad["split_grupo_id"],
            "rol_split": unidad["rol_split"],
            "rango_global_inicio": g_ini,
            "rango_global_fin": g_fin,
            "rango_unidad_inicio": unidad["rango_global_inicio"],
            "rango_unidad_fin": unidad["rango_global_fin"],
            "punto_corte_siguiente": unidad.get("punto_corte_siguiente"),
            "es_segmento": True,
            "segmento_id": seg_id,
            "costo_usd": round(costo_total, 6),
        })

        ruta_json = guardar_json_resultado(resultado, carpeta_salida, lock_salida, cfg.ruta_ods_reglas)
        estado_carpeta.actualizar_segmento(
            unidad["unidad_id"],
            seg_id,
            persistir=True,
            estado="COMPLETADO",
            tipo_efectivo=resultado["tipo_documento"],
            id_efectivo=resultado["id_documento"],
            fiabilidad=resultado["fiabilidad"],
            json_rel=ruta_json.name,
            costo_usd=round(costo_total, 6),
            error="",
        )
        return {"ok": True, "resultado": resultado, "costo_usd": costo_total}

    except Exception as e:
        estado_carpeta.actualizar_segmento(
            unidad["unidad_id"],
            seg_id,
            persistir=True,
            ok=False,
            estado="PENDIENTE",
            error=str(e)[:300],
        )
        return {"ok": False, "segmento_id": seg_id, "error": str(e)}

    finally:
        if cfg.limpiar_temp_segmentos and ruta_seg.exists():
            ruta_seg.unlink(missing_ok=True)


# -------------------------- RECONCILIACIÓN DE DIVISIÓN 3-PARTES --------------------------

def _overlap_ratio(a1: int, a2: int, b1: int, b2: int) -> float:
    inter = max(0, min(a2, b2) - max(a1, b1) + 1)
    if inter <= 0:
        return 0.0
    menor = max(1, min(a2 - a1 + 1, b2 - b1 + 1))
    return inter / menor


def reconciliar_subpartes_split(carpeta_salida: Path) -> dict[str, int]:
    """Resuelve duplicados y fragmentos cortados en el borde entre mitad_1, mitad_2 y puente.

    Reglas:
      1. Si un documento/segmento de mitad_1 termina justo en `cut` (g_fin == cut) o uno de
         mitad_2 inicia justo en `cut + 1` (g_ini == cut + 1), y un resultado proveniente del
         bloque `puente` cruza estrictamente el corte (`g_ini <= cut < g_fin`), el fragmento
         truncado del borde se marca `descartado_por_puente = True`.
      2. Si quedan duplicados interiores (solapamiento global >= 0.60 y mismo tipo_documento),
         se conserva el mejor y los redundantes se marcan `duplicado_split_de = <archivo>`.
    """
    carpeta = Path(carpeta_salida)
    if not carpeta.exists():
        return {"descartados_puente": 0, "duplicados_split": 0}

    registros: list[tuple[Path, dict[str, Any]]] = []
    for jp in sorted(carpeta.glob("*.json")):
        if jp.name.startswith(("0_", "_")):
            continue
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("rol_split", "completo") != "completo":
            registros.append((jp, data))

    grupos: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    for jp, data in registros:
        gid = data.get("split_grupo_id")
        if gid:
            grupos.setdefault(gid, []).append((jp, data))

    descartados_puente = 0
    duplicados_split = 0

    for gid, items in grupos.items():
        puentes = [
            (jp, d) for jp, d in items
            if str(d.get("rol_split", "")).startswith("puente") and d.get("tipo_documento") != "compilado"
        ]
        laterales = [
            (jp, d) for jp, d in items
            if not str(d.get("rol_split", "")).startswith("puente") and d.get("tipo_documento") != "compilado"
        ]

        # 1. Descartar fragmentos truncados en el corte cubiertos por el bloque puente
        for jp, d in laterales:
            if d.get("descartado_por_puente"):
                continue
            cut = d.get("punto_corte_siguiente")
            g_ini = int(d.get("rango_global_inicio", 0))
            g_fin = int(d.get("rango_global_fin", 0))
            if not cut:
                continue
            toca_borde = (g_fin == int(cut)) or (g_ini == int(cut) + 1)
            if not toca_borde:
                continue
            cubre_puente = any(
                int(pd.get("rango_global_inicio", 0)) <= int(cut) < int(pd.get("rango_global_fin", 0))
                for _, pd in puentes
            )
            if cubre_puente:
                d["descartado_por_puente"] = True
                escritura_atomica_json(jp, d)
                descartados_puente += 1

        # 2. Deduplicar detecciones equivalentes vistas en dos bloques solapados
        activos = [
            (jp, d) for jp, d in items
            if not d.get("descartado_por_puente")
            and not d.get("duplicado_split_de")
            and d.get("tipo_documento") != "compilado"
        ]
        # Ordenar de mejor a menor calidad para elegir ganador único
        def _score(pair: tuple[Path, dict[str, Any]]) -> tuple[int, float, int, int]:
            _, d = pair
            cut = d.get("punto_corte_siguiente")
            g_ini = int(d.get("rango_global_inicio", 0))
            g_fin = int(d.get("rango_global_fin", 0))
            no_borde = 0 if (cut and (g_fin == int(cut) or g_ini == int(cut) + 1)) else 1
            fiab = float(d.get("fiabilidad", 0.0) or 0.0)
            span = g_fin - g_ini + 1
            no_nulos = sum(
                1 for k, v in d.items()
                if k not in ("ruta", "ruta_original", "expediente_key", "unidad_id", "archivo_orig_id",
                             "split_grupo_id", "rol_split", "rango_global_inicio", "rango_global_fin",
                             "total_paginas_origen", "punto_corte_siguiente", "es_segmento", "segmento_id",
                             "costo_usd", "id_documento", "tipo_documento", "verificacion_identidad",
                             "verificacion_nombre", "razon_clasificacion", "fiabilidad")
                and v not in (None, "", "null")
            )
            return (no_borde, fiab, no_nulos, span)

        activos.sort(key=_score, reverse=True)
        ganadores: list[tuple[Path, dict[str, Any]]] = []
        for jp, d in activos:
            g_ini = int(d.get("rango_global_inicio", 0))
            g_fin = int(d.get("rango_global_fin", 0))
            tipo = d.get("tipo_documento")
            es_dup_de: str | None = None
            for gjp, gd in ganadores:
                if gd.get("tipo_documento") != tipo:
                    continue
                mismo_monolitico = (not d.get("es_segmento")) and (not gd.get("es_segmento"))
                ov = _overlap_ratio(
                    g_ini, g_fin,
                    int(gd.get("rango_global_inicio", 0)), int(gd.get("rango_global_fin", 0)),
                )
                if mismo_monolitico or ov >= 0.45:
                    es_dup_de = gjp.name
                    break
            if es_dup_de:
                d["duplicado_split_de"] = es_dup_de
                escritura_atomica_json(jp, d)
                duplicados_split += 1
            else:
                ganadores.append((jp, d))

    return {"descartados_puente": descartados_puente, "duplicados_split": duplicados_split}


# -------------------------- ORQUESTACIÓN POR EXPEDIENTE (MODO SÍNCRONO) --------------------------

def procesar_expediente(
    exp: dict[str, Any],
    cfg: ConfigSistema,
    cliente: ClienteIA,
    estado_lote: EstadoLote,
) -> dict[str, Any]:
    """Ejecuta primera pasada (dos pasos) + segunda pasada (compilados) + reconciliación sobre 1 expediente."""
    key = exp["expediente_key"]
    carpeta_salida = cfg.ruta_salida_json / key
    carpeta_salida.mkdir(parents=True, exist_ok=True)
    lock_salida = threading.RLock()

    ecumenico = {
        "expediente_key": key,
        "numero_de_identidad_del_contratado": exp["id_sujeto"],
        "tipo_id": exp["tipo_id"],
        "nombre_del_contratado": exp["nombre_sujeto"],
        "ruta_carpeta": exp["ruta_relativa"],
        "cliente": exp["cliente"],
        "asesor": exp["asesor"],
        "lote_grupo": exp["lote_grupo"],
    }
    escritura_atomica_json(carpeta_salida / "0_ecumenico.json", ecumenico)

    unidades_inv = exp.get("unidades_ia", [])
    if not unidades_inv:
        estado_lote.marcar_parcial(key, "Sin unidades válidas tras pre-evaluación", carpeta_salida)
        return {"expediente_key": key, "estado": "PARCIAL", "costo_usd": 0.0}

    estado_lote.marcar_en_proceso(key)
    ec = EstadoCarpeta(carpeta_salida)
    if not ec.datos.get("unidades"):
        ec.reconstruir_desde_jsons(unidades_inv)
    ec.sincronizar_unidades_activas(unidades_inv)
    ec.promover_unidades_completadas_desde_json(carpeta_salida, unidades_inv)

    pendientes, ya_ok = ec.unidades_pendientes(unidades_inv)
    log.info(f"[EXPEDIENTE] {_persona_log(exp)} | {key} | unidades={len(unidades_inv)} (ok_prev={ya_ok}, pendientes={len(pendientes)})")

    costo_exp = 0.0
    fallos_u = 0
    errores_detalle: list[dict[str, Any]] = []
    contador_escalados = Counter()
    lock_contador = threading.Lock()

    # ── Primera Pasada (dos pasos por unidad) ──
    hilos_ia = cfg.hilos_ia_efectivos
    if pendientes:
        with ThreadPoolExecutor(max_workers=min(hilos_ia, max(1, len(pendientes)))) as pool:
            futs = {
                pool.submit(
                    ciclo_unidad_dos_pasos,
                    u,
                    exp,
                    cfg,
                    cliente,
                    ec,
                    carpeta_salida,
                    lock_salida,
                    contador_escalados,
                    lock_contador,
                ): u
                for u in pendientes
            }
            for fut in as_completed(futs):
                u = futs[fut]
                try:
                    res = fut.result()
                    costo_exp += float(res.get("costo_usd", 0.0))
                except Exception as e:
                    fallos_u += 1
                    err_txt = str(e)[:300]
                    errores_detalle.append({"archivo": u["unidad_id"], "error": err_txt})
                    ec.actualizar_unidad(
                        u["unidad_id"],
                        persistir=True,
                        ok=False,
                        estado="PENDIENTE",
                        sha256_staging=u["sha256_staging"],
                        error=err_txt,
                    )

    # ── Segunda Pasada: Segmentar compilados pendientes de segmentación ──
    comp_pendientes = ec.compilados_pendientes_segmentacion(unidades_inv)
    fallos_comp = 0
    for u_comp in comp_pendientes:
        ruta_comp = cfg.ruta_staging / u_comp["ruta_staging_rel"]
        try:
            prompt_seg = f"Segmenta este PDF.\n{_prompt_usuario_unidad(u_comp, exp)}"
            ctx_seg = CONTEXTO_SEGMENTADOR + ods_string(cfg.ruta_ods_reglas)
            r_seg = cliente.invocar_estructurado(
                ruta_archivo=ruta_comp,
                mime_type="application/pdf",
                prompt_usuario=prompt_seg,
                sistema_cacheado=ctx_seg,
                schema_dict=schema_segmentador(cfg.ruta_ods_reglas),
                effort="medium",
                max_tokens=cfg.max_tokens_salida_segmentador,
                log_context=f"{_persona_log(exp)} | compilado {u_comp.get('unidad_id', '')}",
                **({"unidad": u_comp} if cfg.proveedor_ia == "local" else {}),
            )
            costo_exp += float(r_seg["costo_usd"])
            segmentos = r_seg["json_obj"].get("segmentos", [])
            dir_tmp = cfg.ruta_temp_segmentos / u_comp["unidad_id"]
            plan = crear_plan_y_pdfs_segmentos(
                ruta_comp, segmentos, u_comp, dir_tmp, cfg.ruta_ods_reglas
            )
            ec.registrar_segmentacion_compilado(u_comp["unidad_id"], plan, persistir=True)
        except Exception as e:
            fallos_comp += 1
            err_txt = str(e)[:300]
            errores_detalle.append({"archivo": f"{u_comp['unidad_id']} (segmentación)", "error": err_txt})
            ec.actualizar_unidad(
                u_comp["unidad_id"],
                persistir=True,
                segmentacion_ok=False,
                segmentacion_aplicada=True,
                segmentacion_error=err_txt,
            )

    # ── Verificar solo segmentos pendientes (dos pasos heurísticos) ──
    segs_pend = ec.segmentos_pendientes_verificacion(unidades_inv)
    fallos_seg = 0
    if segs_pend:
        with ThreadPoolExecutor(max_workers=min(hilos_ia, max(1, len(segs_pend)))) as pool:
            futs_seg = {
                pool.submit(
                    ciclo_segmento_dos_pasos,
                    u_comp,
                    seg_info,
                    exp,
                    cfg,
                    cliente,
                    ec,
                    carpeta_salida,
                    lock_salida,
                    contador_escalados,
                    lock_contador,
                ): (u_comp, seg_info)
                for u_comp, seg_info in segs_pend
            }
            for fut in as_completed(futs_seg):
                _, s_info = futs_seg[fut]
                try:
                    res_s = fut.result()
                    costo_exp += float(res_s.get("costo_usd", 0.0))
                    if not res_s.get("ok"):
                        fallos_seg += 1
                        errores_detalle.append({"archivo": s_info["segmento_id"], "error": res_s.get("error", "")[:200]})
                except Exception as e:
                    fallos_seg += 1
                    errores_detalle.append({"archivo": s_info["segmento_id"], "error": str(e)[:200]})

        if cfg.limpiar_temp_segmentos:
            for u_comp, _ in segs_pend:
                dir_tmp = cfg.ruta_temp_segmentos / u_comp["unidad_id"]
                if dir_tmp.exists():
                    try:
                        if not any(dir_tmp.iterdir()):
                            dir_tmp.rmdir()
                    except Exception:
                        pass

    total_procesados = len(pendientes) + len(segs_pend)
    escalados = contador_escalados["escalados"]
    if total_procesados > 0 and escalados > 0:
        log.info(
            f"  [ESCALADO_RESUMEN] {_persona_log(exp)} | {key} -> "
            f"{escalados}/{total_procesados} ({100.0 * escalados / total_procesados:.2f}%) "
            f"escalados a high, umbral={cfg.fiabilidad_escalado_high:.2f}"
        )

    # Reconciliar solapamientos si hubo archivos divididos en 3 partes
    if any(u.get("rol_split", "completo") != "completo" for u in unidades_inv):
        reconciliar_subpartes_split(carpeta_salida)

    total_u_ok, total_u_fail, seg_pend_restantes, total_units = ec.resumen()
    total_fallos = fallos_u + fallos_comp + fallos_seg
    completado = total_u_fail == 0 and seg_pend_restantes == 0 and total_u_ok == total_units
    ec.registrar_iteracion(
        resultado="COMPLETADO" if completado else "PARCIAL",
        procesados=total_procesados,
        exitosos=max(0, total_procesados - total_fallos),
        fallidos=total_fallos,
        motivo="; ".join(f"{e['archivo']}: {e['error'][:60]}" for e in errores_detalle[:5]),
    )

    if completado:
        estado_lote.marcar_completado(key, carpeta_salida, unidades_ok=total_u_ok, costo_usd=costo_exp)
        if estado_lote.datos.get(key, {}).get("estado") == "COMPLETADO":
            log.info(
                f"  [COMPLETADO] {_persona_log(exp)} | {key} -> "
                f"{total_u_ok}/{total_units} unidades OK, 0 fallidos, costo={costo_exp:.6f}"
            )
    else:
        motivo = "; ".join(f"{e['archivo']}: {e['error'][:60]}" for e in errores_detalle[:5])
        estado_lote.marcar_parcial(
            key, motivo or "Unidades o segmentos pendientes", carpeta_salida,
            archivos_ok=total_u_ok,
            archivos_fallidos=total_u_fail + seg_pend_restantes,
            costo_usd=costo_exp,
            detalle_fallos=errores_detalle,
        )

    generar_checklist_humano_carpeta(cfg, key, exp=exp)
    _limpiar_cache_local(cliente, cfg)

    return {"expediente_key": key, "estado": estado_lote.datos.get(key, {}).get("estado"), "costo_usd": costo_exp}


def cargar_inventario(cfg: ConfigSistema) -> dict[str, Any]:
    if not cfg.ruta_inventario_json.exists():
        raise FileNotFoundError(
            f"No existe {cfg.ruta_inventario_json}. Ejecuta primero: python -m automata_v2.main preliminar"
        )
    return json.loads(cfg.ruta_inventario_json.read_text(encoding="utf-8"))


def ejecutar_lote_sync(
    cfg: ConfigSistema,
    modo: str = "pendientes",
    solo_carpeta: Path | None = None,
) -> dict[str, Any]:
    """Ejecuta procesamiento síncrono controlado sobre inventario preliminar."""
    cfg.asegurar_directorios()
    inventario = cargar_inventario(cfg)
    expedientes = inventario.get("expedientes", {})

    estado_lote = EstadoLote(cfg.ruta_salida_json)
    estado_lote.inicializar_checklist(list(expedientes.keys()))
    estado_lote.recuperar_huerfanos()
    estado_lote._normalizar_datos()

    if solo_carpeta:
        sol_res = str(Path(solo_carpeta).resolve())
        claves = [k for k, v in expedientes.items() if str(Path(v["ruta_original"]).resolve()) == sol_res]
    elif modo == "reintentar":
        claves = [k for k in estado_lote.listar_reintentables() if k in expedientes]
    elif modo == "todos":
        claves = list(expedientes.keys())
    else:  # "pendientes"
        claves = [k for k in expedientes if normalizar_estado_carpeta(estado_lote.datos.get(k, {}).get("estado"), estado_lote.datos.get(k, {})) != "COMPLETADO"]

    if int(cfg.max_carpetas or 0) > 0 and not solo_carpeta:
        claves = claves[: cfg.max_carpetas]

    cliente = crear_cliente_ia(cfg)
    requiere_vision = any(
        _unidad_requiere_vision_local(u, cfg)
        for k in claves
        for u in expedientes[k].get("unidades_ia", [])
    )
    if cfg.proveedor_ia == "local":
        cliente.preflight(requiere_imagenes=requiere_vision)
    resumen_exec = {
        "procesados": 0,
        "costo_usd_total": 0.0,
        "tokens_estimados_claude": 0,
        "tiempo_seg": 0.0,
        "limitado_por_presupuesto": False,
        "claves_procesadas": [],
    }

    start_time = time.perf_counter()

    for k in claves:
        exp = expedientes[k]
        try:
            res = procesar_expediente(exp, cfg, cliente, estado_lote)
        finally:
            _limpiar_cache_local(cliente, cfg)
        resumen_exec["procesados"] += 1
        resumen_exec["costo_usd_total"] += float(res.get("costo_usd", 0.0))
        resumen_exec["tokens_estimados_claude"] += sum(
            int(u.get("tok_est_claude", 0) or 0) for u in exp.get("unidades_ia", [])
        )
        resumen_exec["claves_procesadas"].append(k)

        if float(cfg.max_costo_usd or 0) > 0 and resumen_exec["costo_usd_total"] >= float(cfg.max_costo_usd or 0):
            resumen_exec["limitado_por_presupuesto"] = True
            break

    reconciliar_checklists_y_estados(cfg, inventario, estado_lote)
    generar_checklist_humano_lote(cfg, inventario, estado_lote)
    resumen_exec["tiempo_seg"] = round(time.perf_counter() - start_time, 3)
    return resumen_exec


# -------------------------- MODO BATCH POR OLEADAS (-50%) --------------------------

def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _elapsed_since_iso(iso_str: str | None) -> float | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return round(time.time() - dt.timestamp(), 3)
    except Exception:
        return None


def _short_hash(value: str, width: int = 12) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:width]


def _batch_custom_id(key: str, uid: str, action: str, seg_id: str | None = None) -> str:
    parts = [_short_hash(key, 12), _short_hash(uid, 12), action]
    if seg_id:
        parts.append(seg_id)
    return "_".join(parts)


def _add_batch_request(
    requests: list[dict[str, Any]],
    custom_map: dict[str, Any],
    key: str,
    uid: str,
    action: str,
    params: dict[str, Any],
    seg_id: str | None = None,
) -> None:
    custom_id = _batch_custom_id(key, uid, action, seg_id)
    custom_map[custom_id] = {
        "key": key,
        "uid": uid,
        "action": action,
        "seg_id": seg_id,
    }
    requests.append({"custom_id": custom_id, "params": params})


def _max_output_tokens_for_action(cfg: ConfigSistema, accion: str) -> int:
    if accion in {"paso1", "segp1"}:
        return int(cfg.max_tokens_salida_clasif)
    if accion in {"paso2", "segp2"}:
        return int(cfg.max_tokens_salida_reqs)
    if accion == "segmentar":
        return int(cfg.max_tokens_salida_segmentador)
    return int(cfg.max_tokens_salida_clasif)


def _est_cost_request(
    custom_id: str,
    inventario: dict[str, Any],
    cfg: ConfigSistema,
    custom_map: dict[str, Any] | None = None,
) -> float:
    mapped = custom_map.get(custom_id) if custom_map else None
    if mapped:
        key = mapped.get("key", "")
        uid = mapped.get("uid", "")
        accion = mapped.get("action", "")
    else:
        partes = custom_id.split("::")
        key = partes[0]
        uid = partes[1] if len(partes) > 1 else ""
        accion = partes[2] if len(partes) > 2 else ""
    exp = inventario.get("expedientes", {}).get(key, {})
    unidad = next((u for u in exp.get("unidades_ia", []) if u.get("unidad_id") == uid), None)
    if not unidad:
        return 0.0
    usage_est = {
        "input_tokens": int(unidad.get("tok_est_claude", 0) or 0),
        "output_tokens": _max_output_tokens_for_action(cfg, accion),
    }
    return round(float(calcular_costo_usd(usage_est, cfg, es_batch=True)), 6)


def _seleccionar_requests_batch(
    inventario: dict[str, Any],
    cfg: ConfigSistema,
    requests: list[dict[str, Any]],
    custom_map: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], float]:
    seleccionados: list[dict[str, Any]] = []
    costo_total = 0.0
    carpetas_vistas: set[str] = set()

    for req in requests:
        custom_id = str(req.get("custom_id", ""))
        mapped = custom_map.get(custom_id) if custom_map else None
        key = mapped.get("key", "") if mapped else custom_id.split("::", 1)[0]
        if cfg.max_carpetas > 0 and key not in carpetas_vistas:
            if len(carpetas_vistas) >= cfg.max_carpetas:
                break
            carpetas_vistas.add(key)
        if cfg.max_batch_requests > 0 and len(seleccionados) >= cfg.max_batch_requests:
            break
        est_cost = float(req.get("est_cost_usd", 0.0) or 0.0)
        if est_cost <= 0:
            est_cost = _est_cost_request(custom_id, inventario, cfg, custom_map)
        if cfg.max_costo_usd > 0 and costo_total + est_cost > cfg.max_costo_usd:
            break
        seleccionados.append({**req, "est_cost_usd": round(est_cost, 6)})
        costo_total += est_cost

    return seleccionados, round(costo_total, 6)


def _registrar_ledger(
    ledger_entries: list[dict[str, Any]],
    item: dict[str, Any],
    json_obj: dict[str, Any] | None,
    costo: float,
    json_rel: str | None = None,
) -> None:
    ledger_entries.append({
        "custom_id": item.get("custom_id"),
        "ok": bool(item.get("ok")),
        "usage": item.get("usage") or {},
        "costo_usd": round(float(costo or 0.0), 6),
        "json_rel": json_rel,
    })


def _costo_carpeta(ec: EstadoCarpeta) -> float:
    total = 0.0
    for u in ec.datos.get("unidades", {}).values():
        total += float(u.get("costo_usd", 0.0) or 0.0)
        for seg in u.get("segmentos", {}).values():
            total += float(seg.get("costo_usd", 0.0) or 0.0)
    return round(total, 6)


def _construir_oleada_batch(
    inventario: dict[str, Any],
    cfg: ConfigSistema,
    cliente: ClienteAnthropicHaiku,
    estado_lote: EstadoLote,
    solo_carpeta: Path | None = None,
    custom_map: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Determina la siguiente oleada pendiente (paso1 -> paso2_reqs_y_seg -> paso1_seg -> paso2_seg)."""
    expedientes = inventario.get("expedientes", {})
    sys_p1 = CONTEXTO_VERIFICADOR + ods_string(cfg.ruta_ods_reglas)
    sch_p1 = schema_clasificador(cfg.ruta_ods_reglas)
    ctx_seg = CONTEXTO_SEGMENTADOR + ods_string(cfg.ruta_ods_reglas)
    sch_seg = schema_segmentador(cfg.ruta_ods_reglas)

    reqs_paso1: list[dict[str, Any]] = []
    reqs_oleada2: list[dict[str, Any]] = []
    reqs_oleada3_seg: list[dict[str, Any]] = []
    key_filter = Path(solo_carpeta).name if solo_carpeta else None
    carpetas_vistas: set[str] = set()
    if custom_map is None:
        custom_map = {}

    for key, exp in expedientes.items():
        if key_filter and key != key_filter:
            continue
        if cfg.max_carpetas > 0 and key not in carpetas_vistas:
            if len(carpetas_vistas) >= cfg.max_carpetas:
                break
            carpetas_vistas.add(key)
        if estado_lote.ya_completado(key):
            continue
        carpeta_salida = cfg.ruta_salida_json / key
        ec = EstadoCarpeta(carpeta_salida)
        unidades_inv = exp.get("unidades_ia", [])
        if not unidades_inv:
            continue

        pend_u, _ = ec.unidades_pendientes(unidades_inv)
        for u in pend_u:
            u_state = ec.get_unidad(u["unidad_id"]) or {}
            # Si aún no pasó el Paso 1
            if not u_state.get("tipo_documento"):
                effort = "low" if int(u.get("paginas", 1)) <= cfg.max_pags_thinking_low else "medium"
                params = cliente.construir_params_mensaje(
                    cfg.ruta_staging / u["ruta_staging_rel"],
                    u["tipo_mime_envio"],
                    _prompt_usuario_unidad(u, exp),
                    sys_p1,
                    sch_p1,
                    effort,
                    cfg.max_tokens_salida_clasif,
                )
                _add_batch_request(
                    reqs_paso1,
                    custom_map,
                    key,
                    u["unidad_id"],
                    "paso1",
                    params,
                )
            elif u_state.get("tipo_documento") != "compilado" and u_state.get("estado") != "COMPLETADO":
                reqs = reqs_por_tipo(cfg.ruta_ods_reglas, u_state["tipo_documento"])
                if reqs:
                    ctx_r = CONTEXTO_REQUISITOS + "\n".join(
                        f"- {r['id_requisito']}: {r['descripcion']} -> formato: {r['output']}" for r in reqs
                    )
                    params = cliente.construir_params_mensaje(
                        cfg.ruta_staging / u["ruta_staging_rel"],
                        u["tipo_mime_envio"],
                        _prompt_usuario_unidad(u, exp),
                        ctx_r,
                        schema_requisitos(reqs) or {},
                        "medium",
                        cfg.max_tokens_salida_reqs,
                    )
                    _add_batch_request(
                        reqs_oleada2,
                        custom_map,
                        key,
                        u["unidad_id"],
                        "paso2",
                        params,
                    )

        for u_comp in ec.compilados_pendientes_segmentacion(unidades_inv):
            params = cliente.construir_params_mensaje(
                cfg.ruta_staging / u_comp["ruta_staging_rel"],
                "application/pdf",
                f"Segmenta este PDF.\n{_prompt_usuario_unidad(u_comp, exp)}",
                ctx_seg,
                sch_seg,
                "medium",
                cfg.max_tokens_salida_segmentador,
            )
            _add_batch_request(
                reqs_oleada2,
                custom_map,
                key,
                u_comp["unidad_id"],
                "segmentar",
                params,
            )

        for u_comp, s_info in ec.segmentos_pendientes_verificacion(unidades_inv):
            seg_pdf = asegurar_pdf_segmento(u_comp, s_info, cfg)
            id_sug = int(s_info["id_sugerido"])
            if not s_info.get("tipo_efectivo"):
                ctx_h = CONTEXTO_VERIFICADOR_HEURISTICO + ods_fila_con_otros_string(cfg.ruta_ods_reglas, id_sug)
                sch_h = schema_clasificador_heuristico(cfg.ruta_ods_reglas, id_sug)
                p_usr = (
                    f"id: {exp['id_sujeto']}\ntipo_id: {exp['tipo_id']}\n"
                    f"sujeto: {exp['carpeta_nombre_original']}\ntipo sugerido: {s_info['tipo_sugerido']} (id_documento={id_sug})"
                )
                params = cliente.construir_params_mensaje(
                    seg_pdf, "application/pdf", p_usr, ctx_h, sch_h, "medium", cfg.max_tokens_salida_clasif
                )
                _add_batch_request(
                    reqs_oleada3_seg,
                    custom_map,
                    key,
                    u_comp["unidad_id"],
                    "segp1",
                    params,
                    s_info["segmento_id"],
                )
            else:
                reqs = reqs_por_tipo(cfg.ruta_ods_reglas, s_info["tipo_efectivo"])
                if reqs:
                    ctx_r = CONTEXTO_REQUISITOS + "\n".join(
                        f"- {r['id_requisito']}: {r['descripcion']} -> formato: {r['output']}" for r in reqs
                    )
                    p_usr = f"id: {exp['id_sujeto']}\ntipo_id: {exp['tipo_id']}\nsujeto: {exp['carpeta_nombre_original']}"
                    params = cliente.construir_params_mensaje(
                        seg_pdf, "application/pdf", p_usr, ctx_r, schema_requisitos(reqs) or {}, "medium", cfg.max_tokens_salida_reqs
                    )
                    _add_batch_request(
                        reqs_oleada3_seg,
                        custom_map,
                        key,
                        u_comp["unidad_id"],
                        "segp2",
                        params,
                        s_info["segmento_id"],
                    )

    if reqs_paso1:
        return "oleada1_paso1", reqs_paso1
    if reqs_oleada2:
        return "oleada2_reqs_y_seg", reqs_oleada2
    if reqs_oleada3_seg:
        return "oleada3_segmentos", reqs_oleada3_seg
    return "completo", []


def enviar_siguiente_oleada_batch(
    cfg: ConfigSistema,
    dry_run: bool = False,
    solo_carpeta: Path | None = None,
) -> dict[str, Any]:
    if cfg.proveedor_ia == "local":
        raise RuntimeError("Message Batches no existe en el proveedor local; usa 'procesar --modo sync'")
    cfg.asegurar_directorios()
    inventario = cargar_inventario(cfg)
    estado_lote = EstadoLote(cfg.ruta_salida_json)
    estado_lote.inicializar_checklist(list(inventario["expedientes"].keys()))
    cliente = ClienteAnthropicHaiku(cfg)
    custom_map: dict[str, Any] = {}

    oleada, requests = _construir_oleada_batch(
        inventario,
        cfg,
        cliente,
        estado_lote,
        solo_carpeta=solo_carpeta,
        custom_map=custom_map,
    )
    requests, costo_est = _seleccionar_requests_batch(inventario, cfg, requests, custom_map)
    if oleada == "completo" or not requests:
        return {
            "oleada": oleada,
            "batch_id": None,
            "total_requests": 0,
            "dry_run": dry_run,
            "costo_est_usd": 0.0,
        }

    selected_map = {
        r["custom_id"]: custom_map.get(r["custom_id"], {})
        for r in requests
        if custom_map.get(r["custom_id"])
    }

    if dry_run:
        resumen = {
            "oleada": oleada,
            "batch_id": None,
            "dry_run": True,
            "solo_carpeta": str(solo_carpeta) if solo_carpeta else None,
            "total_requests": len(requests),
            "costo_est_usd": costo_est,
            "requests": requests,
            "custom_map": selected_map,
            "generated_at": _iso_now(),
        }
        escritura_atomica_json(cfg.ruta_cost_ledger, resumen)
        log.info(f"[BATCH DRY RUN] {oleada}: {len(requests)} requests, costo_est_usd={costo_est:.6f}")
        return resumen

    if cfg.max_costo_usd > 0 and costo_est > cfg.max_costo_usd:
        return {
            "oleada": oleada,
            "batch_id": None,
            "total_requests": 0,
            "dry_run": False,
            "costo_est_usd": costo_est,
            "error": f"Excede presupuesto máximo {cfg.max_costo_usd:.6f} USD",
        }

    payload_requests = [{"custom_id": r["custom_id"], "params": r["params"]} for r in requests]
    info = cliente.enviar_batch(payload_requests)
    estado_batch = {
        "oleada": oleada,
        "enviado_en": _iso_now(),
        "total_requests": len(payload_requests),
        "costo_est_usd": costo_est,
        "custom_map": selected_map,
        **info,
    }
    guardar_estado_batch(cfg.ruta_batch_state, estado_batch)
    log.info(f"[BATCH ENVIADO] {oleada}: batch_id={info['batch_id']} ({len(payload_requests)} requests)")
    return estado_batch


def recoger_oleada_batch(cfg: ConfigSistema, esperar: bool = False, intervalo_s: int = 30) -> dict[str, Any]:
    if cfg.proveedor_ia == "local":
        raise RuntimeError("Message Batches no existe en el proveedor local; usa 'procesar --modo sync'")
    cfg.asegurar_directorios()
    st_batch = cargar_estado_batch(cfg.ruta_batch_state)
    batch_id = st_batch.get("batch_id")
    if not batch_id:
        return {"estado": "sin_batch_activo"}

    inicio_recoger = time.perf_counter()
    cliente = ClienteAnthropicHaiku(cfg)
    while True:
        status = cliente.estado_batch(batch_id)
        if status["processing_status"] == "ended":
            break
        if not esperar:
            return status
        time.sleep(intervalo_s)

    inventario = cargar_inventario(cfg)
    expedientes = inventario["expedientes"]
    estado_lote = EstadoLote(cfg.ruta_salida_json)
    resultados = cliente.descargar_resultados_batch(batch_id)

    locks: dict[str, threading.RLock] = {}
    tocado_exps: set[str] = set()
    ledger_entries: list[dict[str, Any]] = []
    costo_total = 0.0

    custom_map = st_batch.get("custom_map") or {}
    for item in resultados:
        mapped = custom_map.get(item["custom_id"], {})
        if mapped:
            key, uid, accion = mapped.get("key", ""), mapped.get("uid", ""), mapped.get("action", "")
            seg_id = mapped.get("seg_id")
        else:
            partes_id = item["custom_id"].split("_")
            key, uid, accion = partes_id[0], partes_id[1], partes_id[2]
            seg_id = partes_id[3] if len(partes_id) > 3 else None
        if key not in expedientes:
            continue
        tocado_exps.add(key)
        exp = expedientes[key]
        carpeta_salida = cfg.ruta_salida_json / key
        carpeta_salida.mkdir(parents=True, exist_ok=True)
        ec = EstadoCarpeta(carpeta_salida)
        lock = locks.setdefault(key, threading.RLock())
        u_inv = next((u for u in exp["unidades_ia"] if u["unidad_id"] == uid), None)
        if not u_inv:
            continue

        if not item.get("ok"):
            costo = float(item.get("costo_usd", 0.0))
            costo_total += costo
            ledger_entries.append({
                "custom_id": item["custom_id"],
                "ok": False,
                "error": item.get("error", "")[:300],
                "usage": item.get("usage") or {},
                "costo_usd": round(costo, 6),
                "json_rel": None,
            })
            if seg_id:
                ec.actualizar_segmento(uid, seg_id, persistir=True, ok=False, estado="PENDIENTE", error=item.get("error", "")[:300])
            else:
                ec.actualizar_unidad(uid, persistir=True, ok=False, estado="PENDIENTE", error=item.get("error", "")[:300])
            continue

        json_obj = dict(item["json_obj"])
        usage = dict(item.get("usage") or {})
        json_obj["usage"] = usage
        costo = float(item.get("costo_usd", 0.0))
        costo_total += costo

        if accion == "paso1":
            tipo = json_obj["tipo_documento"]
            id_can = id_por_tipo(cfg.ruta_ods_reglas, tipo)
            json_obj["id_documento"] = id_can
            reqs = reqs_por_tipo(cfg.ruta_ods_reglas, tipo)
            base_meta = {
                "ruta": u_inv["ruta_staging_rel"],
                "expediente_key": key,
                "unidad_id": uid,
                "archivo_orig_id": u_inv["archivo_orig_id"],
                "split_grupo_id": u_inv["split_grupo_id"],
                "rol_split": u_inv["rol_split"],
                "rango_global_inicio": u_inv["rango_global_inicio"],
                "rango_global_fin": u_inv["rango_global_fin"],
                "total_paginas_origen": u_inv["total_paginas_origen"],
                "punto_corte_siguiente": u_inv.get("punto_corte_siguiente"),
                "es_segmento": False,
                "costo_usd": round(costo, 6),
            }
            if reqs and tipo != "compilado":
                ec.actualizar_unidad(
                    uid, persistir=True, ok=False, estado="PENDIENTE",
                    sha256_staging=u_inv["sha256_staging"], tipo_documento=tipo,
                    id_documento=id_can, fiabilidad=json_obj["fiabilidad"],
                    paso1_parcial={**json_obj, **base_meta}, costo_usd=round(costo, 6),
                )
                _registrar_ledger(ledger_entries, item, json_obj, costo)
            else:
                json_obj.update(base_meta)
                rj = guardar_json_resultado(json_obj, carpeta_salida, lock, cfg.ruta_ods_reglas)
                ec.actualizar_unidad(
                    uid, persistir=True, estado="COMPLETADO",
                    sha256_staging=u_inv["sha256_staging"], tipo_documento=tipo,
                    id_documento=id_can, fiabilidad=json_obj["fiabilidad"],
                    json_rel=rj.name, costo_usd=round(costo, 6), error="",
                )
                _registrar_ledger(ledger_entries, item, json_obj, costo, rj.name)

        elif accion == "paso2":
            u_st = ec.get_unidad(uid) or {}
            combinado = dict(u_st.get("paso1_parcial", {}))
            combinado.update(json_obj)
            costo_tot = float(combinado.get("costo_usd", 0.0)) + costo
            combinado["costo_usd"] = round(costo_tot, 6)
            rj = guardar_json_resultado(combinado, carpeta_salida, lock, cfg.ruta_ods_reglas)
            ec.actualizar_unidad(
                uid, persistir=True, estado="COMPLETADO",
                json_rel=rj.name, costo_usd=round(costo_tot, 6), paso1_parcial=None, error="",
            )
            _registrar_ledger(ledger_entries, item, combinado, costo, rj.name)

        elif accion == "segmentar":
            try:
                plan = crear_plan_y_pdfs_segmentos(
                    cfg.ruta_staging / u_inv["ruta_staging_rel"],
                    json_obj.get("segmentos", []),
                    u_inv,
                    cfg.ruta_temp_segmentos / uid,
                    cfg.ruta_ods_reglas,
                )
                ec.registrar_segmentacion_compilado(uid, plan, persistir=True)
                _registrar_ledger(ledger_entries, item, json_obj, costo)
            except Exception as e:
                ec.actualizar_unidad(
                    uid,
                    persistir=True,
                    segmentacion_ok=False,
                    segmentacion_aplicada=True,
                    segmentacion="PENDIENTE",
                    segmentacion_error=str(e)[:300],
                )
                _registrar_ledger(ledger_entries, item, json_obj, costo)

        elif accion == "segp1" and seg_id:
            tipo = json_obj["tipo_documento"]
            id_can = id_por_tipo(cfg.ruta_ods_reglas, tipo)
            json_obj["id_documento"] = id_can
            s_info = (ec.get_unidad(uid) or {}).get("segmentos", {}).get(seg_id, {})
            g_ini, g_fin = int(s_info.get("rango_global_inicio", 1)), int(s_info.get("rango_global_fin", 1))
            meta_s = {
                "ruta": f"{u_inv['ruta_staging_rel']} (páginas {g_ini}-{g_fin})",
                "expediente_key": key,
                "unidad_id": uid,
                "archivo_orig_id": u_inv["archivo_orig_id"],
                "split_grupo_id": u_inv["split_grupo_id"],
                "rol_split": u_inv["rol_split"],
                "rango_global_inicio": g_ini,
                "rango_global_fin": g_fin,
                "punto_corte_siguiente": u_inv.get("punto_corte_siguiente"),
                "es_segmento": True,
                "segmento_id": seg_id,
                "costo_usd": round(costo, 6),
            }
            reqs = reqs_por_tipo(cfg.ruta_ods_reglas, tipo)
            if reqs:
                ec.actualizar_segmento(
                    uid, seg_id, persistir=True, ok=False, estado="PENDIENTE",
                    tipo_efectivo=tipo, id_efectivo=id_can,
                    paso1_parcial={**json_obj, **meta_s}, costo_usd=round(costo, 6),
                )
                _registrar_ledger(ledger_entries, item, json_obj, costo)
            else:
                json_obj.update(meta_s)
                rj = guardar_json_resultado(json_obj, carpeta_salida, lock, cfg.ruta_ods_reglas)
                ec.actualizar_segmento(
                    uid, seg_id, persistir=True, ok=True, estado="COMPLETADO",
                    tipo_efectivo=tipo, id_efectivo=id_can, fiabilidad=json_obj["fiabilidad"],
                    json_rel=rj.name, costo_usd=round(costo, 6),
                )
                _registrar_ledger(ledger_entries, item, json_obj, costo, rj.name)
                if cfg.limpiar_temp_segmentos:
                    (cfg.ruta_temp_segmentos / uid / f"{seg_id}.pdf").unlink(missing_ok=True)

        elif accion == "segp2" and seg_id:
            s_info = (ec.get_unidad(uid) or {}).get("segmentos", {}).get(seg_id, {})
            combinado = dict(s_info.get("paso1_parcial", {}))
            combinado.update(json_obj)
            costo_tot = float(combinado.get("costo_usd", 0.0)) + costo
            combinado["costo_usd"] = round(costo_tot, 6)
            rj = guardar_json_resultado(combinado, carpeta_salida, lock, cfg.ruta_ods_reglas)
            ec.actualizar_segmento(
                uid, seg_id, persistir=True, ok=True, estado="COMPLETADO",
                fiabilidad=combinado.get("fiabilidad", 1.0),
                json_rel=rj.name, costo_usd=round(costo_tot, 6), paso1_parcial=None,
            )
            _registrar_ledger(ledger_entries, item, combinado, costo, rj.name)
            if cfg.limpiar_temp_segmentos:
                (cfg.ruta_temp_segmentos / uid / f"{seg_id}.pdf").unlink(missing_ok=True)

    # Cierre de estado por expediente afectado
    for key in sorted(tocado_exps):
        carpeta_salida = cfg.ruta_salida_json / key
        ec = EstadoCarpeta(carpeta_salida)
        if any(u.get("rol_split", "completo") != "completo" for u in expedientes[key].get("unidades_ia", [])):
            reconciliar_subpartes_split(carpeta_salida)
        ok_u, fail_u, seg_pend, _ = ec.resumen()
        costo_k = _costo_carpeta(ec)
        if fail_u == 0 and seg_pend == 0 and ok_u == len(expedientes[key].get("unidades_ia", [])):
            estado_lote.marcar_completado(key, carpeta_salida, unidades_ok=ok_u, costo_usd=costo_k)
        else:
            estado_lote.marcar_parcial(
                key, "En progreso / parcial por Batch", carpeta_salida,
                archivos_ok=ok_u, archivos_fallidos=fail_u + seg_pend, costo_usd=costo_k,
            )

    reconciliar_checklists_y_estados(cfg, inventario, estado_lote)
    generar_checklist_humano_lote(cfg, inventario, estado_lote)

    ok_count = sum(1 for e in ledger_entries if e.get("ok"))
    error_count = len(ledger_entries) - ok_count
    tiempo_seg = _elapsed_since_iso(st_batch.get("enviado_en"))
    if tiempo_seg is None:
        tiempo_seg = round(time.perf_counter() - inicio_recoger, 3)

    resumen_ledger = {
        "batch_id": batch_id,
        "oleada": st_batch.get("oleada"),
        "dry_run": False,
        "enviado_en": st_batch.get("enviado_en"),
        "recogido_en": _iso_now(),
        "tiempo_seg": tiempo_seg,
        "total_requests": len(resultados),
        "ok_count": ok_count,
        "error_count": error_count,
        "costo_est_usd": float(st_batch.get("costo_est_usd", 0.0) or 0.0),
        "costo_real_usd": round(costo_total, 6),
        "entries": ledger_entries,
    }
    escritura_atomica_json(cfg.ruta_cost_ledger, resumen_ledger)

    return {
        "batch_id": batch_id,
        "oleada": st_batch.get("oleada"),
        "resultados_recibidos": len(resultados),
        "ok_count": ok_count,
        "error_count": error_count,
        "costo_real_usd": round(costo_total, 6),
        "tiempo_seg": tiempo_seg,
        "ledger_path": str(cfg.ruta_cost_ledger),
    }
