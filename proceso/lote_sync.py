"""Orquestador síncrono: primera pasada, segunda pasada (compilados) y cierre de estado por expediente.

Por expediente:
  1. Primera pasada: dos pasos por unidad pendiente (en paralelo).
  2. Segunda pasada: segmentar los compilados -> PDFs temporales bajo
     RUTA_TEMP_SEGMENTOS -> dos pasos heurísticos por segmento.
  3. Reconciliación de archivos divididos en 3 partes y cierre de estado.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from automata_v2.config import ConfigSistema
from automata_v2.ia.base import ClienteIA
from automata_v2.ia.fabrica import crear_cliente_ia
from automata_v2.nucleo.estado import (
    EstadoCarpeta,
    EstadoLote,
    reconciliar_checklists_y_estados,
)
from automata_v2.nucleo.persistencia import escritura_atomica_json
from automata_v2.nucleo.registro import duracion, recortar
from automata_v2.proceso.pasos import (
    ciclo_segmento_dos_pasos,
    ciclo_unidad_dos_pasos,
    persona_log,
    peticion_segmentador,
)
from automata_v2.proceso.segmentos import crear_plan_y_pdfs_segmentos
from automata_v2.proceso.split import reconciliar_subpartes_split
from automata_v2.salidas.humano_ods import generar_checklist_humano_carpeta, generar_checklist_humano_lote


log = logging.getLogger("automata_v2")


def cargar_inventario(cfg: ConfigSistema) -> dict[str, Any]:
    if not cfg.ruta_inventario_json.exists():
        raise FileNotFoundError(
            f"No existe {cfg.ruta_inventario_json}. Ejecuta primero: python main.py preliminar"
        )
    return json.loads(cfg.ruta_inventario_json.read_text(encoding="utf-8"))


def claves_de_carpeta(expedientes: dict[str, Any], solo_carpeta: Path | str) -> list[str]:
    """Claves de expediente cuya carpeta origen es exactamente `solo_carpeta`."""
    objetivo = str(Path(solo_carpeta).resolve())
    return [k for k, v in expedientes.items() if str(Path(v["ruta_original"]).resolve()) == objetivo]


def escribir_ecumenico(exp: dict[str, Any], carpeta_salida: Path) -> None:
    """Ficha del expediente (0_ecumenico.json) que usa la consolidación."""
    escritura_atomica_json(carpeta_salida / "0_ecumenico.json", {
        "expediente_key": exp["expediente_key"],
        "numero_de_identidad_del_contratado": exp["id_sujeto"],
        "tipo_id": exp["tipo_id"],
        "nombre_del_contratado": exp["nombre_sujeto"],
        "ruta_carpeta": exp["ruta_relativa"],
        "cliente": exp["cliente"],
        "asesor": exp["asesor"],
        "lote_grupo": exp["lote_grupo"],
    })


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


def _segmentar_compilado(
    u_comp: dict[str, Any],
    exp: dict[str, Any],
    cfg: ConfigSistema,
    cliente: ClienteIA,
    ec: EstadoCarpeta,
) -> float:
    """Pide al segmentador los rangos del compilado y registra el plan de segmentos. Devuelve el costo."""
    ruta_comp = cfg.ruta_staging / u_comp["ruta_staging_rel"]
    r_seg = cliente.invocar_estructurado(
        ruta_archivo=ruta_comp,
        mime_type="application/pdf",
        log_context=f"{persona_log(exp)} | compilado {u_comp['unidad_id']}",
        unidad=u_comp,
        **peticion_segmentador(u_comp, exp, cfg),
    )
    plan = crear_plan_y_pdfs_segmentos(
        ruta_comp,
        r_seg["json_obj"].get("segmentos", []),
        u_comp,
        cfg.ruta_temp_segmentos / u_comp["unidad_id"],
        cfg.ruta_ods_reglas,
    )
    ec.registrar_segmentacion_compilado(u_comp["unidad_id"], plan, persistir=True)
    log.info(
        "  [COMPILADO] %s -> %s segmentos: %s",
        recortar(u_comp.get("nombre_original") or u_comp["unidad_id"]),
        len(plan),
        recortar(", ".join(f"{s['tipo_documento']}(p{s['rango_global_inicio']}-{s['rango_global_fin']})" for s in plan), 170),
    )
    return float(r_seg["costo_usd"])


def procesar_expediente(
    exp: dict[str, Any],
    cfg: ConfigSistema,
    cliente: ClienteIA,
    estado_lote: EstadoLote,
    posicion: str = "",
) -> dict[str, Any]:
    """Primera pasada (dos pasos) + segunda pasada (compilados) + reconciliación sobre 1 expediente."""
    inicio = time.perf_counter()
    key = exp["expediente_key"]
    quien = f"{persona_log(exp)} | {key}"
    carpeta_salida = cfg.ruta_salida_json / key
    carpeta_salida.mkdir(parents=True, exist_ok=True)
    lock_salida = threading.RLock()
    escribir_ecumenico(exp, carpeta_salida)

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
    log.info(
        f"[EXPEDIENTE{' ' + posicion if posicion else ''}] {quien} | "
        f"unidades={len(unidades_inv)} (ok_prev={ya_ok}, pendientes={len(pendientes)})"
    )

    costo_exp = 0.0
    escalados = 0
    errores_detalle: list[dict[str, Any]] = []
    hilos_ia = cfg.hilos_ia_efectivos

    def _fallo(archivo: str, error: Any) -> str:
        err_txt = str(error)[:300]
        errores_detalle.append({"archivo": archivo, "error": err_txt})
        log.warning("  [FALLO] %s: %s", recortar(archivo), recortar(err_txt, 200))
        return err_txt

    # ── Primera pasada (dos pasos por unidad) ──
    if pendientes:
        with ThreadPoolExecutor(max_workers=min(hilos_ia, len(pendientes))) as pool:
            futs = {
                pool.submit(ciclo_unidad_dos_pasos, u, exp, cfg, cliente, ec, carpeta_salida, lock_salida): u
                for u in pendientes
            }
            for fut in as_completed(futs):
                u = futs[fut]
                try:
                    res = fut.result()
                    costo_exp += float(res.get("costo_usd", 0.0))
                    escalados += bool(res.get("escalado"))
                except Exception as e:
                    ec.actualizar_unidad(
                        u["unidad_id"],
                        persistir=True,
                        ok=False,
                        estado="PENDIENTE",
                        sha256_staging=u["sha256_staging"],
                        error=_fallo(u["unidad_id"], e),
                    )

    # ── Segunda pasada: segmentar compilados aún sin plan de segmentos ──
    for u_comp in ec.compilados_pendientes_segmentacion(unidades_inv):
        try:
            costo_exp += _segmentar_compilado(u_comp, exp, cfg, cliente, ec)
        except Exception as e:
            ec.actualizar_unidad(
                u_comp["unidad_id"],
                persistir=True,
                segmentacion_ok=False,
                segmentacion_aplicada=True,
                segmentacion_error=_fallo(f"{u_comp['unidad_id']} (segmentación)", e),
            )

    # ── Verificar solo los segmentos pendientes (dos pasos heurísticos) ──
    segs_pend = ec.segmentos_pendientes_verificacion(unidades_inv)
    if segs_pend:
        with ThreadPoolExecutor(max_workers=min(hilos_ia, len(segs_pend))) as pool:
            futs_seg = {
                pool.submit(ciclo_segmento_dos_pasos, u_comp, seg, exp, cfg, cliente, ec, carpeta_salida, lock_salida): seg
                for u_comp, seg in segs_pend
            }
            for fut in as_completed(futs_seg):
                seg = futs_seg[fut]
                try:
                    res_s = fut.result()
                    costo_exp += float(res_s.get("costo_usd", 0.0))
                    escalados += bool(res_s.get("escalado"))
                    if not res_s.get("ok"):
                        _fallo(seg["segmento_id"], res_s.get("error", ""))
                except Exception as e:
                    _fallo(seg["segmento_id"], e)

        if cfg.limpiar_temp_segmentos:
            for uid in {u_comp["unidad_id"] for u_comp, _ in segs_pend}:
                dir_tmp = cfg.ruta_temp_segmentos / uid
                try:
                    if dir_tmp.exists() and not any(dir_tmp.iterdir()):
                        dir_tmp.rmdir()
                except OSError:
                    pass

    total_procesados = len(pendientes) + len(segs_pend)
    if total_procesados > 0 and escalados > 0:
        log.info(
            f"  [ESCALADO_RESUMEN] {quien} -> "
            f"{escalados}/{total_procesados} ({100.0 * escalados / total_procesados:.2f}%) "
            f"escalados a high, umbral={cfg.fiabilidad_escalado_high:.2f}"
        )

    # Reconciliar solapamientos si hubo archivos divididos en 3 partes
    if any(u.get("rol_split", "completo") != "completo" for u in unidades_inv):
        reconciliar_subpartes_split(carpeta_salida)

    total_u_ok, total_u_fail, seg_pend_restantes, total_units = ec.resumen()
    total_fallos = len(errores_detalle)
    completado = total_u_fail == 0 and seg_pend_restantes == 0 and total_u_ok == total_units
    motivo = "; ".join(f"{e['archivo']}: {e['error'][:60]}" for e in errores_detalle[:5])
    ec.registrar_iteracion(
        resultado="COMPLETADO" if completado else "PARCIAL",
        procesados=total_procesados,
        exitosos=max(0, total_procesados - total_fallos),
        fallidos=total_fallos,
        motivo=motivo,
    )

    if completado:
        estado_lote.marcar_completado(key, carpeta_salida, unidades_ok=total_u_ok, costo_usd=costo_exp)
        if estado_lote.datos.get(key, {}).get("estado") == "COMPLETADO":
            log.info(
                f"  [COMPLETADO] {quien} -> {total_u_ok}/{total_units} unidades OK, 0 fallidos, "
                f"costo={costo_exp:.6f} | {duracion(time.perf_counter() - inicio)}"
            )
    else:
        estado_lote.marcar_parcial(
            key, motivo or "Unidades o segmentos pendientes", carpeta_salida,
            archivos_ok=total_u_ok,
            archivos_fallidos=total_u_fail + seg_pend_restantes,
            costo_usd=costo_exp,
            detalle_fallos=errores_detalle,
        )

    generar_checklist_humano_carpeta(cfg, key, exp=exp)
    return {"expediente_key": key, "estado": estado_lote.datos.get(key, {}).get("estado"), "costo_usd": costo_exp}


def ejecutar_lote_sync(
    cfg: ConfigSistema,
    modo: str = "pendientes",
    solo_carpeta: Path | None = None,
) -> dict[str, Any]:
    """Procesa en modo síncrono las carpetas del inventario preliminar que correspondan a `modo`."""
    cfg.asegurar_directorios()
    inventario = cargar_inventario(cfg)
    expedientes = inventario.get("expedientes", {})

    estado_lote = EstadoLote(cfg.ruta_salida_json)
    estado_lote.inicializar_checklist(list(expedientes.keys()))
    estado_lote.recuperar_huerfanos()

    if solo_carpeta:
        claves = claves_de_carpeta(expedientes, solo_carpeta)
    elif modo == "reintentar":
        claves = [k for k in estado_lote.listar_reintentables() if k in expedientes]
    elif modo == "todos":
        claves = list(expedientes.keys())
    else:  # "pendientes"
        no_completados = set(estado_lote.listar_no_completados())
        claves = [k for k in expedientes if k in no_completados]

    if int(cfg.max_carpetas or 0) > 0 and not solo_carpeta:
        claves = claves[: cfg.max_carpetas]

    cliente = crear_cliente_ia(cfg)
    cliente.preflight(
        requiere_imagenes=cfg.proveedor_ia == "local" and any(
            _unidad_requiere_vision_local(u, cfg)
            for k in claves
            for u in expedientes[k].get("unidades_ia", [])
        )
    )
    modelo = cfg.modelo_local if cfg.proveedor_ia == "local" else cfg.modelo_principal
    presupuesto = float(cfg.max_costo_usd or 0)
    log.info(
        f"[LOTE] proveedor={cfg.proveedor_ia} modelo={modelo} modo={'solo-carpeta' if solo_carpeta else modo} | "
        f"carpetas={len(claves)}/{len(expedientes)} hilos_ia={cfg.hilos_ia_efectivos} "
        f"presupuesto={f'{presupuesto:.2f} USD' if presupuesto > 0 else 'sin límite'}"
    )

    resumen_exec = {
        "procesados": 0,
        "completados": 0,
        "parciales": 0,
        "costo_usd_total": 0.0,
        "tokens_estimados_claude": 0,
        "tiempo_seg": 0.0,
        "limitado_por_presupuesto": False,
        "claves_procesadas": [],
    }
    start_time = time.perf_counter()

    for n, k in enumerate(claves, start=1):
        exp = expedientes[k]
        try:
            res = procesar_expediente(exp, cfg, cliente, estado_lote, posicion=f"{n}/{len(claves)}")
        finally:
            cliente.limpiar_cache_expediente()
        resumen_exec["procesados"] += 1
        resumen_exec["completados" if res.get("estado") == "COMPLETADO" else "parciales"] += 1
        resumen_exec["costo_usd_total"] += float(res.get("costo_usd", 0.0))
        resumen_exec["tokens_estimados_claude"] += sum(
            int(u.get("tok_est_claude", 0) or 0) for u in exp.get("unidades_ia", [])
        )
        resumen_exec["claves_procesadas"].append(k)

        transcurrido = time.perf_counter() - start_time
        restante = transcurrido / n * (len(claves) - n)
        log.info(
            f"[AVANCE] {n}/{len(claves)} carpetas ({resumen_exec['completados']} completadas, "
            f"{resumen_exec['parciales']} parciales) | transcurrido {duracion(transcurrido)} | "
            f"restante ~{duracion(restante)} | costo {resumen_exec['costo_usd_total']:.4f} USD"
        )

        if presupuesto > 0 and resumen_exec["costo_usd_total"] >= presupuesto:
            resumen_exec["limitado_por_presupuesto"] = True
            log.warning(f"[LOTE] Presupuesto alcanzado ({presupuesto:.2f} USD); se detiene el lote.")
            break

    reconciliar_checklists_y_estados(cfg, inventario, estado_lote)
    generar_checklist_humano_lote(cfg, inventario, estado_lote)
    resumen_exec["tiempo_seg"] = round(time.perf_counter() - start_time, 3)
    comp, parc, _, pend, total = estado_lote.resumen()
    log.info(
        f"[RESUMEN] corrida: {resumen_exec['procesados']} carpetas en {duracion(resumen_exec['tiempo_seg'])}, "
        f"costo {resumen_exec['costo_usd_total']:.4f} USD | lote: {comp}/{total} completadas, "
        f"{parc} parciales, {pend} pendientes"
    )
    return resumen_exec
