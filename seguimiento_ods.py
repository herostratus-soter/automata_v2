"""Generación y actualización atómica del libro legible de control en formato .ods.

Abre sin errores en LibreOffice Calc, Microsoft Excel y Google Sheets.
Hojas:
  1. Resumen_Lote
  2. Carpetas_Control
  3. Archivos_Control
  4. Errores_y_Alertas
"""

from __future__ import annotations

import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from automata_v2.config import ConfigSistema
from automata_v2.estado import EstadoCarpeta, EstadoLote, ESTADOS_CARPETA_CANONICOS, normalizar_estado_carpeta
from automata_v2.reglas_canon import construir_report_reglas


_ODS_LOCK = threading.RLock()


def _unir_cadena(items: list[str]) -> str:
    return ", ".join(str(x) for x in items if x) if items else ""


def construir_dataframes_seguimiento(
    inventario: dict[str, Any],
    cfg: ConfigSistema,
    estado_lote: EstadoLote | None = None,
) -> dict[str, pd.DataFrame]:
    """Construye los DataFrames de seguimiento y revisión humana del lote."""
    expedientes = inventario.get("expedientes", {})
    if estado_lote is None and (cfg.ruta_salida_json / EstadoLote.ARCHIVO).exists():
        estado_lote = EstadoLote(cfg.ruta_salida_json)
    datos_lote = estado_lote.datos if estado_lote else {}

    filas_carpetas: list[dict[str, Any]] = []
    filas_archivos: list[dict[str, Any]] = []
    filas_alertas: list[dict[str, Any]] = []
    filas_revision_carpetas: list[dict[str, Any]] = []
    filas_revision_faltantes: list[dict[str, Any]] = []

    conteo_acciones: dict[str, int] = {}
    conteo_estados_pre: dict[str, int] = {}
    conteo_estados_ia_carpetas: dict[str, int] = {}

    total_orig_archivos = 0
    total_unidades_ia = 0
    total_mb_orig = 0.0
    total_mb_staging = 0.0
    total_tok_est = 0
    total_costo_real = 0.0

    for key in sorted(expedientes):
        exp = expedientes[key]
        ec_path = cfg.ruta_salida_json / key / EstadoCarpeta.ARCHIVO
        ec_datos = EstadoCarpeta(cfg.ruta_salida_json / key).datos if ec_path.exists() else {"unidades": {}}
        unidades_estado = ec_datos.get("unidades", {})
        info_lote = datos_lote.get(key, {})
        consolidacion = info_lote.get("consolidacion", {})

        archivos_orig = exp.get("archivos_originales", [])
        unidades_ia = exp.get("unidades_ia", [])
        total_orig_archivos += len(archivos_orig)
        total_unidades_ia += len(unidades_ia)

        mb_orig_exp = sum(a.get("bytes_original", 0) for a in archivos_orig) / (1024 * 1024)
        mb_stag_exp = sum(u.get("bytes_staging", 0) for u in unidades_ia) / (1024 * 1024)
        tok_est_exp = sum(u.get("tok_est_claude", 0) for u in unidades_ia)
        total_mb_orig += mb_orig_exp
        total_mb_staging += mb_stag_exp
        total_tok_est += tok_est_exp

        errores_pre = [a for a in archivos_orig if a.get("estado_preliminar") not in ("LISTO", "OMITIDO_SISTEMA")]
        if not archivos_orig:
            estado_pre_exp = "CARPETA_VACIA"
        elif errores_pre and not unidades_ia:
            estado_pre_exp = "SIN_ARCHIVOS_VALIDOS"
        elif errores_pre:
            estado_pre_exp = "CON_OBSERVACIONES"
        else:
            estado_pre_exp = "LISTO"

        estado_ia_exp = normalizar_estado_carpeta(info_lote.get("estado", "PENDIENTE"), info_lote)
        if estado_ia_exp not in ESTADOS_CARPETA_CANONICOS:
            estado_ia_exp = "PENDIENTE"
        conteo_estados_ia_carpetas[estado_ia_exp] = conteo_estados_ia_carpetas.get(estado_ia_exp, 0) + 1

        u_ok = sum(1 for u in unidades_ia if unidades_estado.get(u["unidad_id"], {}).get("ok") is True)
        u_err = sum(1 for u in unidades_ia if unidades_estado.get(u["unidad_id"], {}).get("ok") is not True)
        comp_pend = sum(
            1 for u in unidades_ia
            if unidades_estado.get(u["unidad_id"], {}).get("ok") is True
            and unidades_estado.get(u["unidad_id"], {}).get("tipo_documento") == "compilado"
            and (
                not unidades_estado.get(u["unidad_id"], {}).get("segmentacion_aplicada")
                or not unidades_estado.get(u["unidad_id"], {}).get("segmentacion_ok")
                or any(
                    s.get("ok") is not True
                    for s in unidades_estado.get(u["unidad_id"], {}).get("segmentos", {}).values()
                )
            )
        )
        costo_exp = float(info_lote.get("costo_usd", 0.0) or 0.0)
        total_costo_real += costo_exp
        faltantes = consolidacion.get("docs_faltantes_obligatorios", [])
        anomalias_carp = exp.get("anomalias_carpeta", [])

        fila_carp = {
            "expediente_key": key,
            "asesor": exp.get("asesor", ""),
            "cliente": exp.get("cliente", ""),
            "lote_grupo": exp.get("lote_grupo", ""),
            "id_sujeto": exp.get("id_sujeto", ""),
            "tipo_id": exp.get("tipo_id", ""),
            "nombre_sujeto": exp.get("nombre_sujeto", ""),
            "profundidad": exp.get("profundidad", 0),
            "anomalias_carpeta": _unir_cadena(anomalias_carp),
            "ruta_original": exp.get("ruta_relativa", ""),
            "ruta_staging": exp.get("ruta_staging", ""),
            "total_archivos_orig": len(archivos_orig),
            "unidades_ia_total": len(unidades_ia),
            "archivos_error_pre": len(errores_pre),
            "mb_orig": round(mb_orig_exp, 3),
            "mb_staging": round(mb_stag_exp, 3),
            "tok_est_total": tok_est_exp,
            "estado_preliminar": estado_pre_exp,
            "estado_ia": estado_ia_exp,
            "unidades_ia_ok": u_ok,
            "unidades_ia_error": u_err,
            "compilados_pendientes": comp_pend,
            "docs_faltantes_obligatorios": _unir_cadena(faltantes),
            "costo_usd_real": round(costo_exp, 6),
            "ultimo_error": info_lote.get("error", ""),
            "actualizado_en": info_lote.get("fecha", inventario.get("generado_en", "")),
        }
        filas_carpetas.append(fila_carp)

        estado_revision = estado_ia_exp
        if consolidacion.get("errores_json") or u_err > 0 or comp_pend > 0:
            estado_revision = "PARCIAL"
        elif estado_revision not in ESTADOS_CARPETA_CANONICOS:
            estado_revision = "PENDIENTE"

        detalle_revision = info_lote.get("error", "") or _unir_cadena(anomalias_carp) or _unir_cadena(
            a.get("error_preliminar", "") for a in errores_pre
        )
        fila_rev = {
            "expediente_key": key,
            "carpeta": exp.get("carpeta_nombre_original", ""),
            "asesor": exp.get("asesor", ""),
            "cliente": exp.get("cliente", ""),
            "ruta_original": exp.get("ruta_relativa", ""),
            "estado_revision": estado_revision,
            "archivos_originales": len(archivos_orig),
            "unidades_ia": len(unidades_ia),
            "unidades_completadas": u_ok,
            "compilados_pendientes": comp_pend,
            "docs_faltantes_obligatorios": _unir_cadena(faltantes),
            "detalle_error": detalle_revision,
            "salida_json": f"salida_json/{key}",
        }
        filas_revision_carpetas.append(fila_rev)

        salida_json_revision = f"salida_json/{key}"
        for doc in faltantes:
            filas_revision_faltantes.append({
                "expediente_key": key,
                "carpeta": exp.get("carpeta_nombre_original", ""),
                "asesor": exp.get("asesor", ""),
                "cliente": exp.get("cliente", ""),
                "ruta_original": exp.get("ruta_relativa", ""),
                "nivel": "DOC_FALTANTE_OBLIGATORIO",
                "nombre_o_codigo": doc,
                "detalle": info_lote.get("error", ""),
                "salida_json": salida_json_revision,
            })

        for arch in errores_pre:
            filas_revision_faltantes.append({
                "expediente_key": key,
                "carpeta": exp.get("carpeta_nombre_original", ""),
                "asesor": exp.get("asesor", ""),
                "cliente": exp.get("cliente", ""),
                "ruta_original": exp.get("ruta_relativa", ""),
                "nivel": arch.get("estado_preliminar", "ERROR_PRELIMINAR"),
                "nombre_o_codigo": arch.get("nombre_original", ""),
                "detalle": arch.get("error_preliminar", ""),
                "salida_json": salida_json_revision,
            })

        if anomalias_carp or estado_ia_exp == "PARCIAL" or consolidacion.get("errores_json"):
            filas_revision_faltantes.append({
                "expediente_key": key,
                "carpeta": exp.get("carpeta_nombre_original", ""),
                "asesor": exp.get("asesor", ""),
                "cliente": exp.get("cliente", ""),
                "ruta_original": exp.get("ruta_relativa", ""),
                "nivel": _unir_cadena(anomalias_carp) or estado_ia_exp or estado_pre_exp,
                "nombre_o_codigo": exp.get("carpeta_nombre_original", ""),
                "detalle": info_lote.get("error", "") or f"Errores JSON: {len(consolidacion.get('errores_json') or [])}",
                "salida_json": salida_json_revision,
            })

        if anomalias_carp or errores_pre or estado_ia_exp == "PARCIAL" or consolidacion.get("errores_json") or faltantes:
            filas_alertas.append({
                "nivel": "CARPETA",
                "expediente_key": key,
                "asesor": exp.get("asesor", ""),
                "cliente": exp.get("cliente", ""),
                "id_sujeto": exp.get("id_sujeto", ""),
                "archivo_o_unidad": exp.get("carpeta_nombre_original", ""),
                "codigo_alerta": _unir_cadena(anomalias_carp) or estado_ia_exp or estado_pre_exp,
                "detalle": info_lote.get("error", "") or f"Faltantes: {_unir_cadena(faltantes)}",
                "ruta_relativa": exp.get("ruta_relativa", ""),
            })

        # Mapear unidades por archivo origen
        unidades_por_orig: dict[str, list[dict[str, Any]]] = {}
        for u in unidades_ia:
            unidades_por_orig.setdefault(u["archivo_orig_id"], []).append(u)

        for arch in archivos_orig:
            aid = arch["archivo_orig_id"]
            st_pre = arch.get("estado_preliminar", "DESCONOCIDO")
            conteo_estados_pre[st_pre] = conteo_estados_pre.get(st_pre, 0) + 1
            for acc in arch.get("acciones", []):
                conteo_acciones[acc] = conteo_acciones.get(acc, 0) + 1

            sub_unidades = unidades_por_orig.get(aid, [])
            mb_antes = arch.get("bytes_original", 0) / (1024 * 1024)

            if not sub_unidades:
                fila_arch = {
                    "archivo_orig_id": aid,
                    "unidad_id": "",
                    "expediente_key": key,
                    "asesor": exp.get("asesor", ""),
                    "cliente": exp.get("cliente", ""),
                    "id_sujeto": exp.get("id_sujeto", ""),
                    "nombre_original": arch.get("nombre_original", ""),
                    "ruta_original": arch.get("ruta_original_rel", ""),
                    "ruta_staging": "",
                    "ext_original": arch.get("ext_original", ""),
                    "magic_real": arch.get("magic_real", ""),
                    "acciones_preliminar": _unir_cadena(arch.get("acciones", [])),
                    "rol_split": "no_enviable",
                    "rango_global": "",
                    "paginas": 0,
                    "paginas_con_texto": 0,
                    "text_chars": 0,
                    "mb_antes": round(mb_antes, 3),
                    "mb_despues": 0.0,
                    "ahorro_pct": 0.0,
                    "alerta_tokens": "N/A",
                    "tok_est_claude": 0,
                    "estado_preliminar": st_pre,
                    "estado_ia": "NO_APLICA",
                    "tipo_documento_final": "",
                    "id_documento_final": "",
                    "fiabilidad": "",
                    "thinking_usado": "",
                    "costo_usd_real": 0.0,
                    "json_salida": "",
                    "detalle_error": arch.get("error_preliminar", ""),
                }
                filas_archivos.append(fila_arch)
                if st_pre != "OMITIDO_SISTEMA":
                    filas_alertas.append({
                        "nivel": "ARCHIVO",
                        "expediente_key": key,
                        "asesor": exp.get("asesor", ""),
                        "cliente": exp.get("cliente", ""),
                        "id_sujeto": exp.get("id_sujeto", ""),
                        "archivo_o_unidad": arch.get("nombre_original", ""),
                        "codigo_alerta": st_pre,
                        "detalle": arch.get("error_preliminar", ""),
                        "ruta_relativa": arch.get("ruta_original_rel", ""),
                    })
                continue

            for u in sub_unidades:
                uid = u["unidad_id"]
                ust = unidades_estado.get(uid, {})
                mb_despues = u.get("bytes_staging", 0) / (1024 * 1024)
                ahorro = ((mb_antes - mb_despues) / mb_antes * 100.0) if (mb_antes > 0 and u.get("rol_split") == "completo") else 0.0
                st_ia = normalizar_estado_carpeta(
                    ust.get("estado", "PENDIENTE"),
                    {
                        "error": ust.get("error", ""),
                        "detalle_fallos": [],
                        "consolidacion": {"errores_json": []},
                    },
                )
                if ust.get("ok") is True:
                    st_ia = "COMPLETADO"
                rango = f"{u.get('rango_global_inicio', 1)}-{u.get('rango_global_fin', u.get('paginas', 1))}"

                fila_u = {
                    "archivo_orig_id": aid,
                    "unidad_id": uid,
                    "expediente_key": key,
                    "asesor": exp.get("asesor", ""),
                    "cliente": exp.get("cliente", ""),
                    "id_sujeto": exp.get("id_sujeto", ""),
                    "nombre_original": arch.get("nombre_original", ""),
                    "ruta_original": arch.get("ruta_original_rel", ""),
                    "ruta_staging": u.get("ruta_staging_rel", ""),
                    "ext_original": arch.get("ext_original", ""),
                    "magic_real": arch.get("magic_real", ""),
                    "acciones_preliminar": _unir_cadena(arch.get("acciones", [])),
                    "rol_split": u.get("rol_split", "completo"),
                    "rango_global": rango,
                    "paginas": u.get("paginas", 0),
                    "paginas_con_texto": u.get("paginas_con_texto", 0),
                    "text_chars": u.get("text_chars", 0),
                    "mb_antes": round(mb_antes, 3),
                    "mb_despues": round(mb_despues, 3),
                    "ahorro_pct": round(ahorro, 1),
                    "alerta_tokens": u.get("alerta_tokens", "OK"),
                    "tok_est_claude": u.get("tok_est_claude", 0),
                    "estado_preliminar": st_pre,
                    "estado_ia": st_ia,
                    "tipo_documento_final": ust.get("tipo_documento", ""),
                    "id_documento_final": ust.get("id_documento", ""),
                    "fiabilidad": ust.get("fiabilidad", ""),
                    "thinking_usado": ust.get("thinking_usado", ""),
                    "costo_usd_real": round(float(ust.get("costo_usd", 0.0) or 0.0), 6),
                    "json_salida": ust.get("json_rel", ""),
                    "detalle_error": ust.get("error", "") or ust.get("segmentacion_error", ""),
                }
                filas_archivos.append(fila_u)

                if st_ia != "COMPLETADO" or not ust.get("segmentacion_ok") or u.get("alerta_tokens") == "RECARGO_RIESGO_>85K":
                    filas_alertas.append({
                        "nivel": "UNIDAD_IA",
                        "expediente_key": key,
                        "asesor": exp.get("asesor", ""),
                        "cliente": exp.get("cliente", ""),
                        "id_sujeto": exp.get("id_sujeto", ""),
                        "archivo_o_unidad": f"{arch.get('nombre_original', '')} [{uid}]",
                        "codigo_alerta": "ERROR_IA" if st_ia != "COMPLETADO" else (
                            "ERROR_SEGMENTACION" if not ust.get("segmentacion_ok") else u.get("alerta_tokens")
                        ),
                        "detalle": ust.get("error", "") or ust.get("segmentacion_error", ""),
                        "ruta_relativa": arch.get("ruta_original_rel", ""),
                    })

    ahorro_global_pct = ((total_mb_orig - total_mb_staging) / total_mb_orig * 100.0) if total_mb_orig > 0 else 0.0
    resumen_rows = [
        {"metrica": "fecha_actualizacion", "valor": datetime.now().isoformat(timespec="seconds"), "detalle": ""},
        {"metrica": "modelo_ia", "valor": cfg.modelo_principal, "detalle": "Claude Haiku 5.5 + Cache + Adaptativo"},
        {"metrica": "total_expedientes", "valor": len(expedientes), "detalle": str(conteo_estados_ia_carpetas)},
        {"metrica": "total_archivos_originales", "valor": total_orig_archivos, "detalle": str(conteo_estados_pre)},
        {"metrica": "total_unidades_ia", "valor": total_unidades_ia, "detalle": "Incluye subpartes 3-partes solapadas"},
        {"metrica": "mb_originales_total", "valor": round(total_mb_orig, 2), "detalle": "Tamaño fuente"},
        {"metrica": "mb_staging_total", "valor": round(total_mb_staging, 2), "detalle": f"Ahorro neto {ahorro_global_pct:.1f}%"},
        {"metrica": "tokens_estimados_claude_1x", "valor": total_tok_est, "detalle": "Estimado base sin caché ni split x5"},
        {"metrica": "costo_usd_acumulado_real", "valor": round(total_costo_real, 4), "detalle": "Suma reportada por llamadas IA"},
    ]
    for acc, cnt in sorted(conteo_acciones.items()):
        resumen_rows.append({"metrica": f"accion_{acc}", "valor": cnt, "detalle": "Conteo acumulado preliminar"})

    return {
        "Resumen_Lote": pd.DataFrame(resumen_rows),
        "Carpetas_Control": pd.DataFrame(filas_carpetas),
        "Archivos_Control": pd.DataFrame(filas_archivos),
        "Errores_y_Alertas": pd.DataFrame(filas_alertas),
        "Errores_de_Reglas": construir_report_reglas(cfg.ruta_ods_reglas),
        "Revision_Carpetas": pd.DataFrame(filas_revision_carpetas),
        "Revision_Faltantes": pd.DataFrame(filas_revision_faltantes),
    }


def exportar_seguimiento_ods(
    inventario: dict[str, Any],
    cfg: ConfigSistema,
    estado_lote: EstadoLote | None = None,
    ruta_destino: Path | None = None,
) -> Path:
    """Escribe atómicamente el libro .ods de seguimiento y revisión humana del lote."""
    destino = Path(ruta_destino or cfg.ruta_seguimiento_ods)
    destino.parent.mkdir(parents=True, exist_ok=True)
    dfs = construir_dataframes_seguimiento(inventario, cfg, estado_lote)

    with _ODS_LOCK:
        tmp = destino.with_name(f".{destino.stem}.tmp.{os.getpid()}.ods")
        with pd.ExcelWriter(tmp, engine="odf") as writer:
            for hoja, df in dfs.items():
                if df.empty:
                    df = pd.DataFrame([{"sin_registros": "Sin novedades"}])
                df.to_excel(writer, sheet_name=hoja, index=False)
        os.replace(tmp, destino)
    return destino
