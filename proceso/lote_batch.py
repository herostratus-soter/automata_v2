"""Modo Batch por oleadas (Message Batches API de Anthropic, -50%).

Oleadas, en orden: ``oleada1_paso1`` -> ``oleada2_reqs_y_seg`` (Paso 2 de las
unidades + segmentación de compilados) -> ``oleada3_segmentos`` (dos pasos de
cada segmento). Cada oleada se arma con las mismas peticiones, el mismo gate
de evidencia y la misma validación de esquema que el modo síncrono
(``proceso/pasos.py``). Lo único que el batch no hace es el auto-escalado a
'high' por fiabilidad baja, porque cada petición se envía una sola vez.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from automata_v2.config import ConfigSistema
from automata_v2.ia.base import SIN_CORRECCION, validar_contra_schema
from automata_v2.ia.cliente_anthropic import ClienteAnthropicHaiku, calcular_costo_usd
from automata_v2.nucleo.estado import EstadoCarpeta, EstadoLote, reconciliar_checklists_y_estados
from automata_v2.nucleo.persistencia import escritura_atomica_json, leer_json
from automata_v2.nucleo.registro import duracion
from automata_v2.nucleo.reintentos import RespuestaInvalidaEstructuraIA
from automata_v2.proceso.evidencia import guardar_json_resultado
from automata_v2.proceso.lote_sync import cargar_inventario, claves_de_carpeta, escribir_ecumenico
from automata_v2.proceso.pasos import (
    aplicar_paso1,
    metadatos_segmento,
    metadatos_unidad,
    peticion_paso1_segmento,
    peticion_paso1_unidad,
    peticion_paso2,
    peticion_segmentador,
    prompt_segmento,
    prompt_unidad,
)
from automata_v2.proceso.segmentos import asegurar_pdf_segmento, crear_plan_y_pdfs_segmentos
from automata_v2.proceso.split import reconciliar_subpartes_split
from automata_v2.reglas.catalogo import reqs_por_tipo
from automata_v2.salidas.humano_ods import generar_checklist_humano_lote


log = logging.getLogger("automata_v2")

_ERROR_LOCAL = "Message Batches no existe en el proveedor local; usa 'sync' o 'piloto'"


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _segundos_desde(iso_str: str | None) -> float | None:
    try:
        dt = datetime.fromisoformat(iso_str or "")
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return round(time.time() - dt.timestamp(), 3)


def _hash_corto(valor: str) -> str:
    return hashlib.sha256(str(valor).encode("utf-8")).hexdigest()[:12]


def _max_tokens_de_accion(cfg: ConfigSistema, accion: str) -> int:
    if accion in {"paso2", "segp2"}:
        return int(cfg.max_tokens_salida_reqs)
    if accion == "segmentar":
        return int(cfg.max_tokens_salida_segmentador)
    return int(cfg.max_tokens_salida_clasif)


def _costo_carpeta(ec: EstadoCarpeta) -> float:
    total = 0.0
    for u in ec.datos.get("unidades", {}).values():
        total += float(u.get("costo_usd", 0.0) or 0.0)
        total += sum(float(seg.get("costo_usd", 0.0) or 0.0) for seg in u.get("segmentos", {}).values())
    return round(total, 6)


# -------------------------- CONSTRUCCIÓN DE LA OLEADA --------------------------

def _construir_oleada_batch(
    inventario: dict[str, Any],
    cfg: ConfigSistema,
    cliente: ClienteAnthropicHaiku,
    estado_lote: EstadoLote,
    solo_carpeta: Path | None = None,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Devuelve (oleada, requests, custom_map) de la siguiente oleada con trabajo pendiente."""
    expedientes = inventario.get("expedientes", {})
    claves = claves_de_carpeta(expedientes, solo_carpeta) if solo_carpeta else list(expedientes)
    if cfg.max_carpetas > 0 and not solo_carpeta:
        claves = claves[: cfg.max_carpetas]

    oleadas: dict[str, list[dict[str, Any]]] = {
        "oleada1_paso1": [], "oleada2_reqs_y_seg": [], "oleada3_segmentos": [],
    }
    custom_map: dict[str, Any] = {}

    def _agregar(oleada: str, key: str, unidad: dict[str, Any], accion: str, ruta: Path, mime: str,
                 peticion: dict[str, Any], seg_id: str | None = None) -> None:
        custom_id = "_".join(filter(None, [_hash_corto(key), _hash_corto(unidad["unidad_id"]), accion, seg_id]))
        custom_map[custom_id] = {"key": key, "uid": unidad["unidad_id"], "action": accion, "seg_id": seg_id}
        params = cliente.construir_params_mensaje(ruta_archivo=ruta, mime_type=mime, **peticion)
        est = calcular_costo_usd(
            {"input_tokens": int(unidad.get("tok_est_claude", 0) or 0), "output_tokens": _max_tokens_de_accion(cfg, accion)},
            cfg, es_batch=True,
        )
        oleadas[oleada].append({"custom_id": custom_id, "params": params, "est_cost_usd": round(est, 6)})

    for key in claves:
        exp = expedientes[key]
        unidades_inv = exp.get("unidades_ia", [])
        if not unidades_inv or estado_lote.ya_completado(key):
            continue
        ec = EstadoCarpeta(cfg.ruta_salida_json / key)

        for u in ec.unidades_pendientes(unidades_inv)[0]:
            u_state = ec.get_unidad(u["unidad_id"]) or {}
            ruta = cfg.ruta_staging / u["ruta_staging_rel"]
            parcial = u_state.get("paso1_parcial")
            if not parcial:
                _agregar("oleada1_paso1", key, u, "paso1", ruta, u["tipo_mime_envio"], peticion_paso1_unidad(u, exp, cfg))
            else:
                reqs = reqs_por_tipo(cfg.ruta_ods_reglas, parcial["tipo_documento"])
                _agregar("oleada2_reqs_y_seg", key, u, "paso2", ruta, u["tipo_mime_envio"],
                         peticion_paso2(reqs, prompt_unidad(u, exp), cfg))

        for u_comp in ec.compilados_pendientes_segmentacion(unidades_inv):
            _agregar("oleada2_reqs_y_seg", key, u_comp, "segmentar", cfg.ruta_staging / u_comp["ruta_staging_rel"],
                     "application/pdf", peticion_segmentador(u_comp, exp, cfg))

        for u_comp, s_info in ec.segmentos_pendientes_verificacion(unidades_inv):
            seg_pdf = asegurar_pdf_segmento(u_comp, s_info, cfg)
            parcial = s_info.get("paso1_parcial")
            if not parcial:
                peticion, accion = peticion_paso1_segmento(s_info, exp, cfg), "segp1"
            else:
                reqs = reqs_por_tipo(cfg.ruta_ods_reglas, parcial["tipo_documento"])
                peticion, accion = peticion_paso2(reqs, prompt_segmento(s_info, exp), cfg), "segp2"
            _agregar("oleada3_segmentos", key, u_comp, accion, seg_pdf, "application/pdf", peticion, s_info["segmento_id"])

    for nombre, requests in oleadas.items():
        if requests:
            return nombre, requests, custom_map
    return "completo", [], custom_map


def _limitar_por_presupuesto(cfg: ConfigSistema, requests: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float]:
    """Recorta la oleada a max_batch_requests y al presupuesto max_costo_usd (por costo estimado)."""
    seleccionados: list[dict[str, Any]] = []
    costo_total = 0.0
    for req in requests:
        if cfg.max_batch_requests > 0 and len(seleccionados) >= cfg.max_batch_requests:
            break
        if cfg.max_costo_usd > 0 and costo_total + req["est_cost_usd"] > cfg.max_costo_usd:
            break
        seleccionados.append(req)
        costo_total += req["est_cost_usd"]
    return seleccionados, round(costo_total, 6)


def enviar_siguiente_oleada_batch(
    cfg: ConfigSistema,
    dry_run: bool = False,
    solo_carpeta: Path | None = None,
) -> dict[str, Any]:
    if cfg.proveedor_ia == "local":
        raise RuntimeError(_ERROR_LOCAL)
    cfg.asegurar_directorios()
    inventario = cargar_inventario(cfg)
    estado_lote = EstadoLote(cfg.ruta_salida_json)
    estado_lote.inicializar_checklist(list(inventario["expedientes"].keys()))
    cliente = ClienteAnthropicHaiku(cfg)

    oleada, requests, custom_map = _construir_oleada_batch(inventario, cfg, cliente, estado_lote, solo_carpeta)
    total_pendiente = len(requests)
    requests, costo_est = _limitar_por_presupuesto(cfg, requests)
    if not requests:
        vacio = {"oleada": oleada, "batch_id": None, "total_requests": 0, "dry_run": dry_run, "costo_est_usd": 0.0}
        if total_pendiente:
            vacio["error"] = f"El presupuesto máximo {cfg.max_costo_usd:.6f} USD no alcanza para ninguna petición"
        log.info(f"[BATCH] {oleada}: nada que enviar")
        return vacio

    selected_map = {r["custom_id"]: custom_map[r["custom_id"]] for r in requests}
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
        log.info(f"[BATCH DRY RUN] {oleada}: {len(requests)}/{total_pendiente} requests, costo_est_usd={costo_est:.6f}")
        return resumen

    info = cliente.enviar_batch([{"custom_id": r["custom_id"], "params": r["params"]} for r in requests])
    estado_batch = {
        "oleada": oleada,
        "enviado_en": _iso_now(),
        "total_requests": len(requests),
        "costo_est_usd": costo_est,
        "custom_map": selected_map,
        **info,
    }
    escritura_atomica_json(cfg.ruta_batch_state, estado_batch)
    log.info(
        f"[BATCH ENVIADO] {oleada}: batch_id={info['batch_id']} "
        f"({len(requests)}/{total_pendiente} requests, costo_est_usd={costo_est:.6f})"
    )
    return estado_batch


# -------------------------- APLICACIÓN DE RESULTADOS --------------------------

def _aplicar_resultado(
    item: dict[str, Any],
    mapped: dict[str, Any],
    exp: dict[str, Any],
    u_inv: dict[str, Any],
    ec: EstadoCarpeta,
    carpeta_salida: Path,
    lock: threading.RLock,
    cfg: ConfigSistema,
) -> str | None:
    """Aplica un resultado exitoso del batch al estado de la carpeta. Devuelve el JSON escrito, si lo hubo."""
    uid, accion, seg_id = mapped["uid"], mapped["action"], mapped.get("seg_id")
    costo = float(item.get("costo_usd", 0.0))
    json_obj = dict(item["json_obj"])
    s_info = (ec.get_unidad(uid) or {}).get("segmentos", {}).get(seg_id, {}) if seg_id else {}
    es_segmento = bool(seg_id)

    def _guardar(resultado: dict[str, Any], costo_total: float) -> str:
        resultado["costo_usd"] = round(costo_total, 6)
        ruta = guardar_json_resultado(resultado, carpeta_salida, lock, cfg.ruta_ods_reglas)
        comunes = dict(persistir=True, ok=True, estado="COMPLETADO", json_rel=ruta.name,
                       costo_usd=round(costo_total, 6), fiabilidad=resultado["fiabilidad"], paso1_parcial=None, error="")
        if es_segmento:
            ec.actualizar_segmento(uid, seg_id, tipo_efectivo=resultado["tipo_documento"],
                                   id_efectivo=resultado["id_documento"], **comunes)
            if cfg.limpiar_temp_segmentos:
                (cfg.ruta_temp_segmentos / uid / f"{seg_id}.pdf").unlink(missing_ok=True)
        else:
            ec.actualizar_unidad(uid, sha256_staging=u_inv["sha256_staging"], tipo_documento=resultado["tipo_documento"],
                                 id_documento=resultado["id_documento"], **comunes)
        return ruta.name

    if accion in ("paso1", "segp1"):
        fuente = s_info if es_segmento else u_inv
        peticion = peticion_paso1_segmento(s_info, exp, cfg) if es_segmento else peticion_paso1_unidad(u_inv, exp, cfg)
        validar_contra_schema(json_obj, peticion["schema_dict"], "Anthropic")
        json_obj["usage"] = dict(item.get("usage") or {})
        json_obj["ia_validacion"] = {"paso1": dict(SIN_CORRECCION)}
        reqs = aplicar_paso1(json_obj, fuente, cfg, es_segmento=es_segmento)
        json_obj.update(metadatos_segmento(u_inv, s_info, exp) if es_segmento else metadatos_unidad(u_inv, exp))
        if not reqs:
            return _guardar(json_obj, costo)
        # Queda pendiente el Paso 2: se guarda el Paso 1 en el estado hasta la siguiente oleada.
        parcial = dict(persistir=True, ok=False, estado="PENDIENTE", error="",
                       paso1_parcial={**json_obj, "costo_usd": round(costo, 6)}, costo_usd=round(costo, 6))
        if es_segmento:
            ec.actualizar_segmento(uid, seg_id, tipo_efectivo=json_obj["tipo_documento"],
                                   id_efectivo=json_obj["id_documento"], **parcial)
        else:
            ec.actualizar_unidad(uid, sha256_staging=u_inv["sha256_staging"], tipo_documento=json_obj["tipo_documento"],
                                 id_documento=json_obj["id_documento"], fiabilidad=json_obj["fiabilidad"], **parcial)
        return None

    if accion in ("paso2", "segp2"):
        parcial = dict((s_info if es_segmento else (ec.get_unidad(uid) or {})).get("paso1_parcial") or {})
        if not parcial:
            raise RuntimeError("Llegó un Paso 2 sin Paso 1 guardado en el estado de la carpeta")
        reqs = reqs_por_tipo(cfg.ruta_ods_reglas, parcial["tipo_documento"])
        validar_contra_schema(json_obj, peticion_paso2(reqs, "", cfg)["schema_dict"], "Anthropic")
        parcial.update(json_obj)
        parcial.setdefault("ia_validacion", {})["paso2"] = dict(SIN_CORRECCION)
        return _guardar(parcial, float(parcial.get("costo_usd", 0.0)) + costo)

    if accion == "segmentar":
        validar_contra_schema(json_obj, peticion_segmentador(u_inv, exp, cfg)["schema_dict"], "Anthropic")
        plan = crear_plan_y_pdfs_segmentos(
            cfg.ruta_staging / u_inv["ruta_staging_rel"],
            json_obj.get("segmentos", []),
            u_inv,
            cfg.ruta_temp_segmentos / uid,
            cfg.ruta_ods_reglas,
        )
        ec.registrar_segmentacion_compilado(uid, plan, persistir=True)
        return None

    raise RuntimeError(f"Acción de batch desconocida: {accion}")


def _marcar_fallo(ec: EstadoCarpeta, mapped: dict[str, Any], error: str) -> None:
    uid, seg_id = mapped["uid"], mapped.get("seg_id")
    if seg_id:
        ec.actualizar_segmento(uid, seg_id, persistir=True, ok=False, estado="PENDIENTE", error=error)
    elif mapped["action"] == "segmentar":
        ec.actualizar_unidad(uid, persistir=True, segmentacion_ok=False, segmentacion_aplicada=True,
                             segmentacion="PENDIENTE", segmentacion_error=error)
    else:
        ec.actualizar_unidad(uid, persistir=True, ok=False, estado="PENDIENTE", error=error)


def recoger_oleada_batch(cfg: ConfigSistema, esperar: bool = False, intervalo_s: int = 30) -> dict[str, Any]:
    if cfg.proveedor_ia == "local":
        raise RuntimeError(_ERROR_LOCAL)
    cfg.asegurar_directorios()
    st_batch = leer_json(cfg.ruta_batch_state)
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
        log.info(f"[BATCH] {batch_id} sigue en {status['processing_status']} {status.get('request_counts') or ''}")
        time.sleep(intervalo_s)

    inventario = cargar_inventario(cfg)
    expedientes = inventario["expedientes"]
    estado_lote = EstadoLote(cfg.ruta_salida_json)
    resultados = cliente.descargar_resultados_batch(batch_id)
    custom_map = st_batch.get("custom_map") or {}

    locks: dict[str, threading.RLock] = {}
    carpetas: dict[str, EstadoCarpeta] = {}
    ledger_entries: list[dict[str, Any]] = []
    costo_total = 0.0

    for item in resultados:
        mapped = custom_map.get(item["custom_id"]) or {}
        key = mapped.get("key", "")
        exp = expedientes.get(key)
        u_inv = next((u for u in (exp or {}).get("unidades_ia", []) if u["unidad_id"] == mapped.get("uid")), None)
        if not u_inv:
            continue
        carpeta_salida = cfg.ruta_salida_json / key
        if key not in carpetas:
            carpeta_salida.mkdir(parents=True, exist_ok=True)
            escribir_ecumenico(exp, carpeta_salida)
            carpetas[key] = EstadoCarpeta(carpeta_salida)
        ec = carpetas[key]

        costo = float(item.get("costo_usd", 0.0))
        costo_total += costo
        entrada = {"custom_id": item["custom_id"], "ok": bool(item.get("ok")), "usage": item.get("usage") or {},
                   "costo_usd": round(costo, 6), "json_rel": None}
        error = str(item.get("error", ""))[:300] if not item.get("ok") else ""
        if not error:
            try:
                entrada["json_rel"] = _aplicar_resultado(
                    item, mapped, exp, u_inv, ec, carpeta_salida, locks.setdefault(key, threading.RLock()), cfg
                )
            except (RespuestaInvalidaEstructuraIA, RuntimeError, ValueError, KeyError) as exc:
                error = str(exc)[:300]
        if error:
            entrada.update(ok=False, error=error)
            _marcar_fallo(ec, mapped, error)
            log.warning(f"  [FALLO] {key} | {mapped.get('uid')} | {mapped.get('action')}: {error[:200]}")
        ledger_entries.append(entrada)

    # Cierre de estado por expediente afectado
    for key, ec in sorted(carpetas.items()):
        carpeta_salida = cfg.ruta_salida_json / key
        unidades_inv = expedientes[key].get("unidades_ia", [])
        if any(u.get("rol_split", "completo") != "completo" for u in unidades_inv):
            reconciliar_subpartes_split(carpeta_salida)
        ok_u, fail_u, seg_pend, _ = ec.resumen()
        costo_k = _costo_carpeta(ec)
        if fail_u == 0 and seg_pend == 0 and ok_u == len(unidades_inv):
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
    tiempo_seg = _segundos_desde(st_batch.get("enviado_en"))
    if tiempo_seg is None:
        tiempo_seg = round(time.perf_counter() - inicio_recoger, 3)

    escritura_atomica_json(cfg.ruta_cost_ledger, {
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
    })
    comp, parc, _, pend, total = estado_lote.resumen()
    log.info(
        f"[BATCH RECOGIDO] {st_batch.get('oleada')}: {ok_count} OK, {error_count} con error, "
        f"costo_real_usd={costo_total:.6f}, {duracion(tiempo_seg)} desde el envío | "
        f"lote: {comp}/{total} completadas, {parc} parciales, {pend} pendientes"
    )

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
