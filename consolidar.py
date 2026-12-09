"""Consolidador final de Excel (automata_v2).

Corrige todos los defectos de automata/constructor.py:
  1. Indexa por expediente_key (jamás colisiona las 3 cédulas duplicadas).
  2. Descarta artefactos temporales de split ('descartado_por_puente' / 'duplicado_split_de').
  3. elegir_mejor() prioriza verificación identidad/nombre + fiabilidad + completitud requisitos.
  4. docs_faltantes_obligatorios evalúa únicamente tipos obligatorios + grupo_exclusion real.
  5. No inyecta entradas PARCIAL fantasma ni claves de cédula en estado_lote.json;
     actualiza seguimiento_pre_y_lote.ods de forma limpia.
  6. Preserva IDs con ceros iniciales como texto sin drift Int64/str.
"""

from __future__ import annotations

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import pandas as pd

from automata_v2.catalogo import leer_catalogo_estructurado
from automata_v2.config import ConfigSistema
from automata_v2.estado import EstadoCarpeta, EstadoLote, normalizar_estado_carpeta, reconciliar_checklists_y_estados
from automata_v2.reglas_canon import construir_columnas_canonicas, construir_leyenda_canonica
from automata_v2.humano_ods import generar_checklist_humano_lote


log = logging.getLogger("automata_v2")


def construir_columnas(catalogo: dict[int, dict[str, Any]], base_columns: list[str] | None = None) -> list[str]:
    """Construye columnas canónicas del Excel: base + columnas exactas por id_requisito."""
    return construir_columnas_canonicas(catalogo, base_columns=base_columns, incluir_sistema=True)


def construir_leyenda(catalogo: dict[int, dict[str, Any]], base_columns: list[str] | None = None) -> pd.DataFrame:
    """Construye la leyenda canónica. Cada columna Excel queda trazable a reglas.ods."""
    columnas = construir_columnas_canonicas(catalogo, base_columns=base_columns, incluir_sistema=True)
    return construir_leyenda_canonica(catalogo, columnas, base_columns=base_columns)


def elegir_mejor(lista_jsons: list[dict[str, Any]], reqs_tipo: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Selecciona el mejor JSON por tipo: no parcial, identidad SI, nombre SI, fiabilidad y requisitos completos."""
    claves_reqs = {r["id_requisito"] for r in (reqs_tipo or [])}

    def _puntaje(doc: dict[str, Any]) -> tuple[int, int, int, float, int]:
        ver_id = 1 if doc.get("verificacion_identidad") == "SI" else 0
        ver_nom = 1 if doc.get("verificacion_nombre") == "SI" else 0
        fiab = float(doc.get("fiabilidad", 0.0) or 0.0)
        completos = sum(
            1 for k in claves_reqs if doc.get(k) not in (None, "", "null")
        )
        no_cortado = 1 if not doc.get("descartado_por_puente") else 0
        return (no_cortado, ver_id, ver_nom, fiab, completos)

    return max(lista_jsons, key=_puntaje)


def leer_carpeta_contratado(carpeta_salida: Path) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any], list[dict[str, str]], int]:
    """Lee JSONs de resultados de una carpeta ignorando metadatos y descartados por puente."""
    por_tipo: dict[str, list[dict[str, Any]]] = {}
    eco_dict: dict[str, Any] = {}
    errores_detalle: list[dict[str, str]] = []
    cant_jsons = 0

    try:
        entries = sorted(os.scandir(carpeta_salida), key=lambda e: e.name)
    except Exception as e:
        return {}, {}, [{"archivo": str(carpeta_salida.name), "error": f"Error leyendo carpeta: {e}"}], 0

    for entry in entries:
        if not entry.name.endswith(".json") or entry.name.startswith("_"):
            continue
        if entry.name == "0_ecumenico.json":
            try:
                eco_dict = json.loads(Path(entry.path).read_text(encoding="utf-8"))
            except Exception as e:
                errores_detalle.append({"archivo": entry.name, "error": f"Ecuménico ilegible: {e}"})
            continue

        try:
            datos = json.loads(Path(entry.path).read_text(encoding="utf-8"))
        except Exception as e:
            errores_detalle.append({"archivo": entry.name, "error": f"JSON corrupto: {e}"})
            continue

        if datos.get("descartado_por_puente") or datos.get("duplicado_split_de") or datos.get("descartado_por_evidencia"):
            continue

        tipo = datos.get("tipo_documento")
        if tipo:
            por_tipo.setdefault(tipo, []).append(datos)
            cant_jsons += 1
        else:
            errores_detalle.append({"archivo": entry.name, "error": "JSON sin campo 'tipo_documento'"})

    return por_tipo, eco_dict, errores_detalle, cant_jsons


def evaluar_docs_faltantes_reales(
    por_tipo: dict[str, list[dict[str, Any]]],
    catalogo: dict[int, dict[str, Any]],
) -> list[str]:
    """Calcula documentos realmente faltantes respetando obligatorio='SI' y grupos de exclusión mutua."""
    presentes = set(por_tipo.keys())
    grupos_presentes: set[str] = set()
    for info in catalogo.values():
        if info["documento"] in presentes and info["grupo_exclusion"]:
            grupos_presentes.add(info["grupo_exclusion"])

    faltantes: list[str] = []
    grupos_ya_reportados: set[str] = set()

    for id_doc in sorted(catalogo):
        info = catalogo[id_doc]
        if not info["obligatorio"]:
            continue
        tipo = info["documento"]
        grupo = info["grupo_exclusion"]
        if tipo in presentes:
            continue
        if grupo:
            if grupo in grupos_presentes or grupo in grupos_ya_reportados:
                continue
            grupos_ya_reportados.add(grupo)
            faltantes.append(f"grupo:{grupo}")
        else:
            faltantes.append(tipo)

    return faltantes


def _procesar_carpeta_consolidacion(
    carpeta: Path,
    catalogo: dict[int, dict[str, Any]],
    columnas: list[str],
) -> dict[str, Any] | None:
    por_tipo, eco_dict, errores_detalle, cant_jsons = leer_carpeta_contratado(carpeta)
    if not por_tipo and not eco_dict:
        return None

    key = eco_dict.get("expediente_key") or carpeta.name
    fila: dict[str, Any] = {col: None for col in columnas}
    fila["expediente_key"] = key
    fila["numero de identidad del contratado"] = str(eco_dict.get("numero_de_identidad_del_contratado") or "")
    fila["tipo_id"] = eco_dict.get("tipo_id", "")
    fila["nombre del contratado"] = eco_dict.get("nombre_del_contratado", "")
    fila["asesor"] = eco_dict.get("asesor", "")
    fila["cliente"] = eco_dict.get("cliente", "")
    fila["lote_grupo"] = eco_dict.get("lote_grupo", "")
    fila["ruta_carpeta"] = eco_dict.get("ruta_carpeta", "")

    for id_doc in sorted(catalogo):
        info = catalogo[id_doc]
        tipo = info["documento"]
        if tipo in por_tipo:
            mejor = elegir_mejor(por_tipo[tipo], info["reqs"])
            fila[f"{tipo}_existe"] = "SI"
            fila[f"{tipo}_numeroid"] = mejor.get("verificacion_identidad")
            fila[f"{tipo}_nombre"] = mejor.get("verificacion_nombre")
            for req in info["reqs"]:
                fila[req["id_requisito"]] = mejor.get(req["id_requisito"])
        else:
            fila[f"{tipo}_existe"] = "NO"

    docs_faltantes = evaluar_docs_faltantes_reales(por_tipo, catalogo)
    return {
        "expediente_key": key,
        "carpeta": carpeta,
        "fila": fila,
        "errores_detalle": errores_detalle,
        "docs_faltantes": docs_faltantes,
        "cant_jsons": cant_jsons,
    }


def consolidar_resultados(cfg: ConfigSistema, exportar_ods: bool = True) -> dict[str, Any]:
    """Consolida JSONs en Excel final por expediente_key y sincroniza con seguimiento .ods."""
    cfg.asegurar_directorios()
    catalogo = leer_catalogo_estructurado(cfg.ruta_ods_reglas)
    columnas = construir_columnas(catalogo)
    leyenda = construir_leyenda(catalogo)

    nombre_excel = f"{cfg.anio}_{cfg.mes}_contratacion_automata.xlsx"
    ruta_excel = cfg.ruta_salida_excel / nombre_excel

    inventario: dict[str, Any] = {}
    if cfg.ruta_inventario_json.exists():
        inventario = json.loads(cfg.ruta_inventario_json.read_text(encoding="utf-8"))
    inventario_expedientes = inventario.get("expedientes", {})

    filas_existentes: dict[str, dict[str, Any]] = {}

    if inventario_expedientes:
        for key, exp in inventario_expedientes.items():
            fila: dict[str, Any] = {col: None for col in columnas}
            fila["expediente_key"] = key
            fila["numero de identidad del contratado"] = str(exp.get("id_sujeto") or "")
            fila["tipo_id"] = exp.get("tipo_id", "")
            fila["nombre del contratado"] = exp.get("nombre_sujeto", "")
            fila["asesor"] = exp.get("asesor", "")
            fila["cliente"] = exp.get("cliente", "")
            fila["lote_grupo"] = exp.get("lote_grupo", "")
            fila["ruta_carpeta"] = exp.get("ruta_relativa", "")
            filas_existentes[key] = fila
    elif ruta_excel.exists():
        df_prev = pd.read_excel(ruta_excel, sheet_name="contratados", dtype=str)
        if "expediente_key" in df_prev.columns:
            for _, row in df_prev.iterrows():
                k = str(row["expediente_key"])
                filas_existentes[k] = row.to_dict()

    fuera_del_inventario = []
    if inventario_expedientes:
        fuera_del_inventario = sorted(
            c.name for c in cfg.ruta_salida_json.iterdir()
            if c.is_dir() and c.name not in inventario_expedientes
        )

    carpetas = sorted(
        c for c in cfg.ruta_salida_json.iterdir()
        if c.is_dir() and (not inventario_expedientes or c.name in inventario_expedientes)
    )
    estado_lote = EstadoLote(cfg.ruta_salida_json)

    total_corruptos = 0
    total_faltantes = 0
    carpetas_con_prob = 0

    with ThreadPoolExecutor(max_workers=min(16, max(1, cfg.hilos_preliminar))) as pool:
        futs = {pool.submit(_procesar_carpeta_consolidacion, c, catalogo, columnas): c for c in carpetas}
        for fut in as_completed(futs):
            res = fut.result()
            if res is None:
                continue
            key = res["expediente_key"]
            filas_existentes[key] = res["fila"]
            err = res["errores_detalle"]
            falt = res["docs_faltantes"]
            estado_carpeta = EstadoCarpeta(res["carpeta"])
            _, fail_u, seg_pend_u, _ = estado_carpeta.resumen()
            total_corruptos += len(err)
            total_faltantes += len(falt)
            estado_lote.registrar_consolidacion(key, err, falt)

    reconciliar_checklists_y_estados(cfg, inventario, estado_lote)
    carpetas_con_prob = 0
    for entrada in estado_lote.datos.values():
        estado_carpeta_canon = normalizar_estado_carpeta(entrada.get("estado"), entrada)
        consol = entrada.get("consolidacion", {})
        if bool(consol.get("errores_json")) or bool(consol.get("docs_faltantes_obligatorios")) or estado_carpeta_canon != "COMPLETADO":
            carpetas_con_prob += 1

    todas = [filas_existentes[k] for k in sorted(filas_existentes)]
    df = pd.DataFrame(todas, columns=columnas)
    if "numero de identidad del contratado" in df.columns:
        df["numero de identidad del contratado"] = df["numero de identidad del contratado"].astype(str)

    tmp_xlsx = ruta_excel.with_name(f".{ruta_excel.stem}.tmp.{os.getpid()}.xlsx")
    with pd.ExcelWriter(tmp_xlsx, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="contratados", index=False)
        leyenda.to_excel(writer, sheet_name="leyenda", index=False)
    os.replace(tmp_xlsx, ruta_excel)
    log.info(f"[CONSOLIDAR] Excel guardado en {ruta_excel} ({len(todas)} expedientes)")

    if exportar_ods and inventario:
        generar_checklist_humano_lote(cfg, inventario, estado_lote)

    return {
        "ruta_excel": str(ruta_excel),
        "total_expedientes": len(todas),
        "carpetas_con_problemas": carpetas_con_prob,
        "jsons_corruptos": total_corruptos,
        "docs_faltantes_obligatorios": total_faltantes,
        "expedientes_fuera_del_inventario": fuera_del_inventario,
    }
