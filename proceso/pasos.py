"""Flujo en DOS pasos por documento, compartido por los modos sync y batch.

  - Paso 1: clasificación + verificación de identidad/nombre + fiabilidad,
    seguida del gate determinista de evidencia.
  - Paso 2: requisitos propios del tipo detectado (si existen).

Las unidades normales y los segmentos de compilados usan las mismas piezas:
prompts, esquemas, post-proceso del Paso 1 y metadatos de trazabilidad.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from automata_v2.config import ConfigSistema
from automata_v2.ia.base import ClienteIA
from automata_v2.nucleo.estado import EstadoCarpeta
from automata_v2.nucleo.registro import recortar
from automata_v2.proceso.evidencia import guardar_json_resultado, validar_evidencia_clasificacion
from automata_v2.proceso.segmentos import asegurar_pdf_segmento
from automata_v2.reglas.catalogo import (
    id_por_tipo,
    ods_fila_con_otros_string,
    ods_string,
    reqs_por_tipo,
    schema_clasificador,
    schema_clasificador_heuristico,
    schema_requisitos,
    schema_segmentador,
)
from automata_v2.reglas.prompts import (
    CONTEXTO_SEGMENTADOR,
    CONTEXTO_VERIFICADOR,
    CONTEXTO_VERIFICADOR_HEURISTICO,
    contexto_requisitos,
)


log = logging.getLogger("automata_v2")


def persona_log(exp: dict[str, Any]) -> str:
    return exp.get("nombre_sujeto") or exp.get("carpeta_nombre_original") or exp.get("expediente_key") or ""


# -------------------------- PETICIONES (prompt + sistema + esquema) --------------------------

def _prompt_sujeto(exp: dict[str, Any]) -> list[str]:
    return [
        f"id: {exp['id_sujeto']}",
        f"tipo_id: {exp['tipo_id']}",
        f"sujeto: {exp['carpeta_nombre_original']}",
    ]


def prompt_unidad(unidad: dict[str, Any], exp: dict[str, Any]) -> str:
    lineas = _prompt_sujeto(exp)
    if unidad.get("rol_split", "completo") != "completo":
        lineas.append(
            f"[NOTA DE FRAGMENTO: Estás leyendo la parte '{unidad['rol_split']}' "
            f"(páginas {unidad['rango_global_inicio']}-{unidad['rango_global_fin']} de "
            f"{unidad['total_paginas_origen']} totales del archivo '{unidad.get('nombre_original', '')}').]"
        )
    return "\n".join(lineas)


def prompt_segmento(seg_info: dict[str, Any], exp: dict[str, Any]) -> str:
    return "\n".join([
        *_prompt_sujeto(exp),
        f"tipo sugerido: {seg_info['tipo_sugerido']} (id_documento={int(seg_info['id_sugerido'])})",
    ])


def peticion_paso1_unidad(unidad: dict[str, Any], exp: dict[str, Any], cfg: ConfigSistema) -> dict[str, Any]:
    return {
        "prompt_usuario": prompt_unidad(unidad, exp),
        "sistema_cacheado": CONTEXTO_VERIFICADOR + ods_string(cfg.ruta_ods_reglas),
        "schema_dict": schema_clasificador(cfg.ruta_ods_reglas),
        "effort": "low" if int(unidad.get("paginas", 1)) <= cfg.max_pags_thinking_low else "medium",
        "max_tokens": cfg.max_tokens_salida_clasif,
    }


def peticion_paso1_segmento(seg_info: dict[str, Any], exp: dict[str, Any], cfg: ConfigSistema) -> dict[str, Any]:
    """Paso 1 heurístico: esquema restringido a {tipo sugerido, otros}."""
    id_sug = int(seg_info["id_sugerido"])
    return {
        "prompt_usuario": prompt_segmento(seg_info, exp),
        "sistema_cacheado": CONTEXTO_VERIFICADOR_HEURISTICO + ods_fila_con_otros_string(cfg.ruta_ods_reglas, id_sug),
        "schema_dict": schema_clasificador_heuristico(cfg.ruta_ods_reglas, id_sug),
        "effort": "medium",
        "max_tokens": cfg.max_tokens_salida_clasif,
    }


def peticion_paso2(reqs: list[dict[str, Any]], prompt_usuario: str, cfg: ConfigSistema) -> dict[str, Any]:
    return {
        "prompt_usuario": prompt_usuario,
        "sistema_cacheado": contexto_requisitos(reqs),
        "schema_dict": schema_requisitos(reqs) or {},
        "effort": "medium",
        "max_tokens": cfg.max_tokens_salida_reqs,
    }


def peticion_segmentador(unidad: dict[str, Any], exp: dict[str, Any], cfg: ConfigSistema) -> dict[str, Any]:
    return {
        "prompt_usuario": f"Segmenta este PDF.\n{prompt_unidad(unidad, exp)}",
        "sistema_cacheado": CONTEXTO_SEGMENTADOR + ods_string(cfg.ruta_ods_reglas),
        "schema_dict": schema_segmentador(cfg.ruta_ods_reglas),
        "effort": "medium",
        "max_tokens": cfg.max_tokens_salida_segmentador,
    }


# -------------------------- POST-PROCESO Y TRAZABILIDAD --------------------------

def aplicar_paso1(
    resultado: dict[str, Any],
    unidad_o_segmento: dict[str, Any],
    cfg: ConfigSistema,
    es_segmento: bool = False,
) -> list[dict[str, Any]]:
    """Fija el id canónico, pasa el gate de evidencia y devuelve los requisitos a evaluar en el Paso 2.

    Sin requisitos pendientes (tipo sin requisitos, compilado sin segmentar o
    clasificación descartada por evidencia) devuelve una lista vacía.
    """
    tipo = resultado["tipo_documento"]
    resultado["id_documento"] = id_por_tipo(cfg.ruta_ods_reglas, tipo)
    validar_evidencia_clasificacion(resultado, unidad_o_segmento)
    if resultado.get("descartado_por_evidencia") or (tipo == "compilado" and not es_segmento):
        return []
    return reqs_por_tipo(cfg.ruta_ods_reglas, tipo)


def metadatos_unidad(unidad: dict[str, Any], exp: dict[str, Any]) -> dict[str, Any]:
    """Trazabilidad y coordenadas globales para la reconciliación 3-partes."""
    return {
        "ruta": unidad["ruta_staging_rel"],
        "ruta_original": next(
            (
                a["ruta_original_rel"]
                for a in exp.get("archivos_originales", [])
                if a["archivo_orig_id"] == unidad["archivo_orig_id"]
            ),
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
    }


def metadatos_segmento(unidad: dict[str, Any], seg_info: dict[str, Any], exp: dict[str, Any]) -> dict[str, Any]:
    g_ini = int(seg_info.get("rango_global_inicio", 1))
    g_fin = int(seg_info.get("rango_global_fin", 1))
    return {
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
        "segmento_id": seg_info["segmento_id"],
    }


def _log_resultado(nombre: str, resultado: dict[str, Any], thinking: str, inicio: float) -> None:
    detalle = f"fiab={float(resultado.get('fiabilidad', 0.0) or 0.0):.2f} thinking={thinking} {time.perf_counter() - inicio:.1f}s"
    if resultado.get("descartado_por_evidencia"):
        log.info(
            "  [DESCARTADO] %s -> %s sin evidencia válida (%s) | %s",
            recortar(nombre), resultado["tipo_documento"], resultado.get("evidencia_validacion_motivo", ""), detalle,
        )
    else:
        log.info("  [OK] %s -> %s | %s", recortar(nombre), resultado["tipo_documento"], detalle)


# -------------------------- CICLOS SÍNCRONOS --------------------------

def _dos_pasos(
    cliente: ClienteIA,
    ruta_archivo: Path,
    mime: str,
    paso1: dict[str, Any],
    fuente: dict[str, Any],
    unidad: dict[str, Any] | None,
    cfg: ConfigSistema,
    log_context: str,
    es_segmento: bool,
) -> tuple[dict[str, Any], float, dict[str, Any]]:
    """Ejecuta Paso 1 (+ gate) y Paso 2; devuelve (resultado, costo, respuesta del paso 1)."""
    paso1 = dict(paso1)
    r1 = cliente.invocar_con_escalado_fiabilidad(
        ruta_archivo=ruta_archivo,
        mime_type=mime,
        effort_inicial=paso1.pop("effort"),
        log_context=log_context,
        unidad=unidad,
        **paso1,
    )
    resultado = dict(r1["json_obj"])
    resultado["ia_validacion"] = {"paso1": dict(r1.get("validacion") or {})}
    costo = float(r1["costo_usd"])

    reqs = aplicar_paso1(resultado, fuente, cfg, es_segmento=es_segmento)
    if reqs:
        r2 = cliente.invocar_estructurado(
            ruta_archivo=ruta_archivo,
            mime_type=mime,
            log_context=log_context,
            unidad=unidad,
            **peticion_paso2(reqs, paso1["prompt_usuario"], cfg),
        )
        resultado.update(r2["json_obj"])
        resultado["ia_validacion"]["paso2"] = dict(r2.get("validacion") or {})
        costo += float(r2["costo_usd"])
    return resultado, costo, r1


def ciclo_unidad_dos_pasos(
    unidad: dict[str, Any],
    exp: dict[str, Any],
    cfg: ConfigSistema,
    cliente: ClienteIA,
    estado_carpeta: EstadoCarpeta,
    carpeta_salida: Path,
    lock_salida: threading.RLock,
) -> dict[str, Any]:
    """Paso 1 (clasificación) -> Paso 2 (requisitos si no es compilado y tiene reqs) sobre una unidad."""
    inicio = time.perf_counter()
    resultado, costo, r1 = _dos_pasos(
        cliente,
        cfg.ruta_staging / unidad["ruta_staging_rel"],
        unidad["tipo_mime_envio"],
        peticion_paso1_unidad(unidad, exp, cfg),
        unidad,
        unidad,
        cfg,
        f"{persona_log(exp)} | {unidad.get('unidad_id', '')}",
        es_segmento=False,
    )
    resultado.update(metadatos_unidad(unidad, exp), costo_usd=round(costo, 6))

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
        thinking_usado=r1["thinking_usado"],
        costo_usd=round(costo, 6),
        json_rel=ruta_json.name,
        error="",
    )
    _log_resultado(unidad.get("nombre_original") or unidad["unidad_id"], resultado, r1["thinking_usado"], inicio)
    return {"ok": True, "resultado": resultado, "costo_usd": costo, "escalado": bool(r1.get("escalado"))}


def ciclo_segmento_dos_pasos(
    unidad: dict[str, Any],
    seg_info: dict[str, Any],
    exp: dict[str, Any],
    cfg: ConfigSistema,
    cliente: ClienteIA,
    estado_carpeta: EstadoCarpeta,
    carpeta_salida: Path,
    lock_salida: threading.RLock,
) -> dict[str, Any]:
    """Dos pasos sobre un segmento temporal de compilado; borra el PDF temporal en finally."""
    inicio = time.perf_counter()
    seg_id = seg_info["segmento_id"]
    ruta_seg = asegurar_pdf_segmento(unidad, seg_info, cfg)
    try:
        resultado, costo, r1 = _dos_pasos(
            cliente,
            ruta_seg,
            "application/pdf",
            peticion_paso1_segmento(seg_info, exp, cfg),
            seg_info,
            None,
            cfg,
            f"{persona_log(exp)} | {seg_id}",
            es_segmento=True,
        )
        resultado.update(metadatos_segmento(unidad, seg_info, exp), costo_usd=round(costo, 6))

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
            costo_usd=round(costo, 6),
            error="",
        )
        _log_resultado(
            f"{unidad.get('nombre_original') or unidad['unidad_id']} [p{seg_info['rango_global_inicio']}-{seg_info['rango_global_fin']}]",
            resultado, r1["thinking_usado"], inicio,
        )
        return {"ok": True, "resultado": resultado, "costo_usd": costo, "escalado": bool(r1.get("escalado"))}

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
        if cfg.limpiar_temp_segmentos:
            ruta_seg.unlink(missing_ok=True)
