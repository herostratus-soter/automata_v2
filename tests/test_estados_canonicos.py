"""Verifica estados canónicos de carpeta, normalización legacy y reconciliación de checklist."""

import json
import logging
from pathlib import Path

import pytest

from automata_v2.config import ConfigSistema
from automata_v2.estado import (
    EstadoCarpeta,
    EstadoLote,
    RespuestaInvalidaEstructuraIA,
    matriz_metodos_estados,
    reconciliar_checklists_y_estados,
    reintentar,
)


def test_reintentar_no_repite_errores_de_estructura():
    llamadas = []

    @reintentar(max_intentos=5, base_espera=0.0)
    def fallar():
        llamadas.append(1)
        raise RespuestaInvalidaEstructuraIA("JSON local inválido en <raíz>: campo extra")

    with pytest.raises(RespuestaInvalidaEstructuraIA):
        fallar()
    assert len(llamadas) == 1


def test_reintentar_si_repite_errores_transitorios():
    llamadas = []

    @reintentar(max_intentos=3, base_espera=0.0)
    def fallar():
        llamadas.append(1)
        raise ConnectionError("connection reset")

    with pytest.raises(ConnectionError):
        fallar()
    assert len(llamadas) == 3


def test_normaliza_estados_legacy_canonicos(tmp_path: Path):
    estado_lote = EstadoLote(tmp_path)
    estado_lote.datos = {
        "exp1": {
            "estado": "FALLIDO",
            "detalle_fallos": [{"archivo": "u1", "error": "fallo"}],
        },
        "exp2": {"estado": "APROBADO"},
        "exp3": {
            "estado": "COMPLETADO",
            "error": "fallo consolidación",
            "detalle_fallos": [{"archivo": "u2", "error": "fallo"}],
            "archivos_fallidos": 1,
            "consolidacion": {"errores_json": [{"archivo": "u2", "error": "fallo"}]},
        },
        "exp4": {
            "estado": "COMPLETADO",
            "consolidacion": {
                "errores_json": [],
                "docs_faltantes_obligatorios": ["arl"],
            },
        },
        "exp5": {"estado": "REVISAR_COMPILADOS"},
    }
    estado_lote._guardar()

    estado_lote = EstadoLote(tmp_path)
    assert estado_lote.datos["exp1"]["estado"] == "PARCIAL"
    assert estado_lote.datos["exp2"]["estado"] == "COMPLETADO"
    assert estado_lote.datos["exp3"]["estado"] == "PARCIAL"
    assert estado_lote.datos["exp4"]["estado"] == "COMPLETADO"
    assert estado_lote.datos["exp5"]["estado"] == "PARCIAL"

    assert estado_lote.listar_reintentables() == ["exp1", "exp3", "exp5"]
    assert estado_lote.listar_no_completados() == ["exp1", "exp3", "exp5"]
    assert estado_lote.resumen() == (2, 3, 0, 0, 5)


def test_matriz_metodos_estados_canonica(tmp_path: Path):
    assert matriz_metodos_estados() == {
        "pendientes": ["PENDIENTE", "PARCIAL"],
        "reintentar": ["PARCIAL"],
        "todos": ["PENDIENTE", "EN_PROCESO", "PARCIAL", "COMPLETADO"],
        "listar_pendientes": ["PENDIENTE"],
        "listar_no_completados": ["PENDIENTE", "PARCIAL"],
        "listar_reintentables": ["PARCIAL"],
        "marcar_en_proceso": ["EN_PROCESO"],
        "marcar_parcial": ["PARCIAL"],
        "marcar_completado": ["COMPLETADO"],
        "reconciliar_checklists_y_estados": ["PENDIENTE", "EN_PROCESO", "PARCIAL", "COMPLETADO"],
    }


def test_reconciliar_checklists_booleanos_y_estado_carpeta(tmp_path: Path):
    cfg = ConfigSistema(ruta_salida_json=tmp_path, ruta_inventario_json=tmp_path / "inventario.json")

    exp_ok = "exp_ok"
    exp_fail = "exp_fail"

    ec_ok = EstadoCarpeta(tmp_path / exp_ok)
    ec_ok.actualizar_unidad(
        "u1",
        persistir=True,
        ok=True,
        tipo_documento="compilado",
        segmentacion_ok=True,
        segmentacion_aplicada=True,
        error="",
    )
    ec_ok.actualizar_segmento("u1", "seg1", persistir=True, ok=True, error="")

    ec_fail = EstadoCarpeta(tmp_path / exp_fail)
    ec_fail.actualizar_unidad(
        "u2",
        persistir=True,
        ok=False,
        tipo_documento="documento_id",
        error="unidad pendiente",
    )

    estado_lote = EstadoLote(tmp_path)
    estado_lote.datos = {
        exp_ok: {
            "estado": "FALLIDO",
            "consolidacion": {
                "errores_json": [],
                "docs_faltantes_obligatorios": ["arl"],
                "tiene_problemas": True,
            },
        },
        exp_fail: {
            "estado": "COMPLETADO",
            "consolidacion": {
                "errores_json": [{"archivo": "u2", "error": "unidad pendiente"}],
                "docs_faltantes_obligatorios": [],
                "tiene_problemas": True,
            },
        },
    }

    inventario = {
        "expedientes": {
            exp_ok: {"unidades_ia": [{"unidad_id": "u1", "sha256_staging": "h1"}]},
            exp_fail: {"unidades_ia": [{"unidad_id": "u2", "sha256_staging": "h2"}]},
        }
    }

    res = reconciliar_checklists_y_estados(cfg, inventario, estado_lote)

    assert res["reconciliados"] == 2
    assert res["con_error_json"] == 1
    assert estado_lote.datos[exp_ok]["estado"] == "COMPLETADO"
    assert estado_lote.datos[exp_ok]["consolidacion"]["docs_faltantes_obligatorios"] == ["arl"]
    assert estado_lote.datos[exp_fail]["estado"] == "PARCIAL"
    assert json.loads((tmp_path / "estado_lote.json").read_text(encoding="utf-8"))[exp_ok]["estado"] == "COMPLETADO"


def test_actualizar_unidad_promueve_ok_cuando_estado_completado(tmp_path: Path):
    ec = EstadoCarpeta(tmp_path)
    ec.actualizar_unidad("u1", persistir=True, ok=False, error="fallo")
    ec.actualizar_unidad("u1", persistir=True, estado="COMPLETADO", error="")

    assert ec.get_unidad("u1")["ok"] is True
    assert ec.get_unidad("u1")["estado"] == "COMPLETADO"


def test_actualizar_segmento_promueve_ok_cuando_estado_completado(tmp_path: Path):
    ec = EstadoCarpeta(tmp_path)
    ec.actualizar_unidad(
        "u1",
        persistir=True,
        ok=True,
        tipo_documento="compilado",
        segmentacion_ok=True,
        segmentacion_aplicada=True,
        error="",
    )
    ec.actualizar_segmento("u1", "seg1", persistir=True, ok=False, estado="COMPLETADO", error="")

    assert ec.datos["unidades"]["u1"]["segmentos"]["seg1"]["ok"] is True
    assert ec.datos["unidades"]["u1"]["segmentos"]["seg1"]["estado"] == "COMPLETADO"


def test_reconciliar_promueve_segmentos_con_json_valido(tmp_path: Path):
    cfg = ConfigSistema(ruta_salida_json=tmp_path, ruta_inventario_json=tmp_path / "inventario.json")
    key = "exp1"
    carpeta = tmp_path / key
    carpeta.mkdir(parents=True, exist_ok=True)

    ec = EstadoCarpeta(carpeta)
    ec.actualizar_unidad(
        "u1",
        persistir=True,
        ok=False,
        error="",
        tipo_documento="compilado",
        segmentacion_ok=True,
        segmentacion_aplicada=True,
        sha256_staging="h1",
    )
    ec.actualizar_segmento("u1", "seg1", persistir=True, ok=False, error="", json_rel="seg1.json")
    (carpeta / "seg1.json").write_text('{"ok": true}', encoding="utf-8")

    estado_lote = EstadoLote(tmp_path)
    estado_lote.datos = {key: {"estado": "PARCIAL"}}

    inventario = {
        "expedientes": {
            key: {
                "unidades_ia": [
                    {"unidad_id": "u1", "sha256_staging": "h1"}
                ]
            }
        }
    }

    reconciliar_checklists_y_estados(cfg, inventario, estado_lote)

    ec = EstadoCarpeta(carpeta)
    assert ec.datos["unidades"]["u1"]["segmentos"]["seg1"]["ok"] is True
    assert ec.datos["unidades"]["u1"]["ok"] is True
    assert estado_lote.datos[key]["estado"] == "COMPLETADO"
    assert estado_lote.datos[key]["archivos_ok"] == 1


def test_reconciliar_promueve_unidades_con_resultado_json_valido(tmp_path: Path):
    cfg = ConfigSistema(ruta_salida_json=tmp_path, ruta_inventario_json=tmp_path / "inventario.json")
    key = "exp1"

    ec = EstadoCarpeta(tmp_path / key)
    ec.actualizar_unidad(
        "u1",
        persistir=True,
        ok=False,
        error="",
        json_rel="res.json",
        sha256_staging="h1",
    )
    (tmp_path / key / "res.json").write_text('{"ok": true}', encoding="utf-8")

    estado_lote = EstadoLote(tmp_path)
    estado_lote.datos = {key: {"estado": "PARCIAL"}}

    inventario = {
        "expedientes": {
            key: {
                "unidades_ia": [
                    {"unidad_id": "u1", "sha256_staging": "h1"}
                ]
            }
        }
    }

    reconciliar_checklists_y_estados(cfg, inventario, estado_lote)

    assert estado_lote.datos[key]["estado"] == "COMPLETADO"
    assert estado_lote.datos[key]["archivos_ok"] == 1
    assert estado_lote.datos[key]["unidades_ok"] == 1


def test_procesar_expediente_no_gasta_ia_si_resultado_json_existe(tmp_path: Path, monkeypatch, caplog):
    import automata_v2.procesador as pr

    monkeypatch.setattr(pr, "generar_checklist_humano_carpeta", lambda *args, **kwargs: None)

    cfg = ConfigSistema(ruta_salida_json=tmp_path, ruta_inventario_json=tmp_path / "inventario.json")
    key = "exp1"
    carpeta = tmp_path / key
    carpeta.mkdir(parents=True, exist_ok=True)

    ec = EstadoCarpeta(carpeta)
    ec.actualizar_unidad(
        "u1",
        persistir=True,
        ok=False,
        error="",
        json_rel="res.json",
        sha256_staging="h1",
    )
    (carpeta / "res.json").write_text(
        '{"unidad_id": "u1", "tipo_documento": "test", "ok": true}',
        encoding="utf-8",
    )

    exp = {
        "expediente_key": key,
        "id_sujeto": "100",
        "tipo_id": "CC",
        "nombre_sujeto": "TEST",
        "ruta_relativa": key,
        "cliente": "",
        "asesor": "",
        "lote_grupo": "",
        "unidades_ia": [
            {"unidad_id": "u1", "sha256_staging": "h1"}
        ],
    }

    estado_lote = EstadoLote(tmp_path)
    estado_lote.datos = {key: {"estado": "PARCIAL"}}

    caplog.set_level(logging.INFO)

    res = pr.procesar_expediente(exp, cfg, None, estado_lote)

    assert res["estado"] == "COMPLETADO"
    assert res["costo_usd"] == 0.0
    assert estado_lote.datos[key]["estado"] == "COMPLETADO"
    assert estado_lote.datos[key]["archivos_ok"] == 1
    completion_logs = [r.message for r in caplog.records if "[COMPLETADO]" in r.message]
    assert any("TEST | exp1" in msg for msg in completion_logs)


def test_procesar_expediente_registra_resumen_de_escalado(tmp_path: Path, monkeypatch, caplog):
    import automata_v2.procesador as pr

    monkeypatch.setattr(pr, "generar_checklist_humano_carpeta", lambda *args, **kwargs: None)
    monkeypatch.setattr(pr, "reconciliar_subpartes_split", lambda *args, **kwargs: None)

    def fake_ciclo(u, exp, cfg, client, ec, carpeta_salida, lock_salida, contador, lock_contador):
        contador["escalados"] += 1
        (Path(carpeta_salida) / "u1.json").write_text('{"ok": true}', encoding="utf-8")
        ec.actualizar_unidad(
            "u1",
            persistir=True,
            ok=True,
            error="",
            json_rel="u1.json",
            sha256_staging=u["sha256_staging"],
        )
        return {"ok": True, "costo_usd": 0.0, "error": ""}

    monkeypatch.setattr(pr, "ciclo_unidad_dos_pasos", fake_ciclo)

    cfg = ConfigSistema(ruta_salida_json=tmp_path, ruta_inventario_json=tmp_path / "inventario.json")
    key = "exp1"
    carpeta = tmp_path / key
    carpeta.mkdir(parents=True, exist_ok=True)

    unidades_inv = [
        {
            "unidad_id": "u1",
            "sha256_staging": "h1",
            "ruta_staging_rel": "u1.pdf",
            "tipo_mime_envio": "application/pdf",
            "paginas": 2,
            "rol_split": "completo",
            "archivo_orig_id": "a1",
            "split_grupo_id": "",
            "rango_global_inicio": 1,
            "rango_global_fin": 2,
        }
    ]

    exp = {
        "expediente_key": key,
        "id_sujeto": "100",
        "tipo_id": "CC",
        "nombre_sujeto": "TEST",
        "ruta_relativa": key,
        "cliente": "",
        "asesor": "",
        "lote_grupo": "",
        "unidades_ia": unidades_inv,
    }

    estado_lote = EstadoLote(tmp_path)
    estado_lote.datos = {key: {"estado": "PENDIENTE"}}

    caplog.set_level(logging.INFO)
    res = pr.procesar_expediente(exp, cfg, None, estado_lote)

    assert res["estado"] == "COMPLETADO"
    summary_logs = [r.message for r in caplog.records if "[ESCALADO_RESUMEN]" in r.message]
    assert any("1/1 (100.00%)" in msg for msg in summary_logs)

def test_actualizar_unidad_persiste_campos_no_normalizados(tmp_path: Path):
    ec = EstadoCarpeta(tmp_path)
    ec.datos["unidades"] = {"u1": {"ok": False, "estado": "PENDIENTE", "error": "old"}}
    ec.actualizar_unidad(
        "u1",
        persistir=True,
        ok=False,
        estado="PENDIENTE",
        error="old",
        paso1_parcial={"tipo_documento": "otros"},
    )
    saved = json.loads((tmp_path / "_estado_carpeta.json").read_text(encoding="utf-8"))["unidades"]["u1"]
    assert saved["paso1_parcial"] == {"tipo_documento": "otros"}
    assert "persist" not in saved
