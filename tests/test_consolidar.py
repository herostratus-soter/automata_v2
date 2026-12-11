"""Verifica consolidación Excel sin colisión de cédulas, sin falsos faltantes y sin corromper estado_lote.json."""

import json
from pathlib import Path

import pandas as pd

from automata_v2.config import cargar_config
from automata_v2.salidas.consolidar import consolidar_resultados
from automata_v2.nucleo.estado import EstadoLote


def _escribir_reglas_canonicas(ruta: Path) -> Path:
    fila = lambda tipo, desc, id_doc, oblig, grupo: {
        "id documento": id_doc,
        "tipo de documento": tipo,
        "descripcion tipo de documento": desc,
        "id_requisito": "",
        "descripcion requisito": "",
        "output": "",
        "obligatorio": oblig,
        "grupo_exclusion": grupo,
    }

    filas = [
        fila("documento_id", "documento de identidad", 1, "SI", ""),
        fila("arl", "documentos de ARL", 2, "SI", ""),
        fila("pension_y_cesantias", "pensión y cesantías", 3, "SI", "fondo_pension_cesantias"),
        fila("pensiones", "pensiones", 4, "NO", "fondo_pension_cesantias"),
        fila("cesantias", "cesantias", 5, "NO", "fondo_pension_cesantias"),
        fila("compilado", "compilado", 6, "NO", ""),
        fila("otros", "otros", 7, "NO", ""),
    ]

    ruta.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(ruta, engine="odf") as writer:
        pd.DataFrame(filas).to_excel(writer, sheet_name="Hoja 1", index=False)
    return ruta


def test_consolidar_cédulas_duplicadas_y_exclusiones_y_estado_lote_intacto(tmp_path: Path):
    origen = tmp_path / "origen"
    work = tmp_path / "work"
    rules = _escribir_reglas_canonicas(work / origen.name / "reglas.ods")
    cfg = cargar_config(ruta_origen=origen, ruta_base_work=work, ruta_ods_reglas=rules)
    assert cfg.ruta_work == cfg.ruta_auditoria
    assert cfg.ruta_work == work / origen.name
    cfg.asegurar_directorios()

    # Dos carpetas distintas con exactamente la MISMA cédula 1045725257 (asesor/cliente distintos)
    exp1 = "1045725257__ALEJANDRA__EXPANSION__1111aaaa"
    exp2 = "1045725257__DANIELA__TIGO__2222bbbb"

    for exp_key, asesor, cliente in [(exp1, "ALEJANDRA", "EXPANSION"), (exp2, "DANIELA", "TIGO")]:
        cdir = cfg.ruta_salida_json / exp_key
        cdir.mkdir(parents=True)
        (cdir / "0_ecumenico.json").write_text(json.dumps({
            "expediente_key": exp_key,
            "numero_de_identidad_del_contratado": "1045725257",
            "tipo_id": "CC",
            "nombre_del_contratado": "ARRIETA DEYANIRA",
            "ruta_carpeta": f"{asesor}/{cliente}/1045725257",
            "asesor": asesor,
            "cliente": cliente,
            "lote_grupo": "",
        }), encoding="utf-8")
        (cdir / "1_documento_id.json").write_text(json.dumps({
            "id_documento": 1,
            "tipo_documento": "documento_id",
            "verificacion_identidad": "SI",
            "verificacion_nombre": "SI",
            "fiabilidad": 0.99,
            "documento_id_tipo": "CC",
        }), encoding="utf-8")

        # Satisfacer grupo de exclusión fondo_pension_cesantias usando pension_y_cesantias
        (cdir / "16_pension_y_cesantias.json").write_text(json.dumps({
            "id_documento": 3,
            "tipo_documento": "pension_y_cesantias",
            "verificacion_identidad": "SI",
            "verificacion_nombre": "SI",
            "fiabilidad": 0.95,
        }), encoding="utf-8")

        # Fragmento descartado por puente que NO debe contar en consolidación
        (cdir / "9_arl.json").write_text(json.dumps({
            "id_documento": 2,
            "tipo_documento": "arl",
            "verificacion_identidad": "SI",
            "verificacion_nombre": "SI",
            "fiabilidad": 0.80,
            "descartado_por_puente": True,
        }), encoding="utf-8")

    # Escribir estado_lote COMPLETADO legítimo antes de consolidar
    lote = EstadoLote(cfg.ruta_salida_json)
    lote.inicializar_checklist([exp1, exp2])
    lote.marcar_completado(exp1, cfg.ruta_salida_json / exp1, unidades_ok=2)
    lote.marcar_completado(exp2, cfg.ruta_salida_json / exp2, unidades_ok=2)

    res = consolidar_resultados(cfg, exportar_ods=False)
    assert res["total_expedientes"] == 2

    df = pd.read_excel(res["ruta_excel"], sheet_name="contratados", dtype=str)
    assert len(df) == 2
    assert set(df["expediente_key"]) == {exp1, exp2}

    # El ARL descartado_por_puente NO debe aparecer como SI
    assert set(df["arl_existe"]) == {"NO"}
    assert set(df["pension_y_cesantias_existe"]) == {"SI"}

    # Bug antiguo corregido: constructor NO debe degradar 'estado' de COMPLETADO a PARCIAL ni crear clave cédula
    lote_post = EstadoLote(cfg.ruta_salida_json)
    assert set(lote_post.datos.keys()) == {exp1, exp2}
    assert lote_post.datos[exp1]["estado"] == "COMPLETADO"
    falt = lote_post.datos[exp1]["consolidacion"]["docs_faltantes_obligatorios"]
    assert "arl" in falt

    # No deben figurar como faltantes tipos no obligatorios o satisfechos por exclusión
    assert "pensiones" not in falt
    assert "cesantias" not in falt
    assert "otros" not in falt
    assert "compilado" not in falt
    assert "pension_y_cesantias" not in falt


def test_consolidar_cuenta_parciales_reales(tmp_path: Path):
    origen = tmp_path / "origen"
    work = tmp_path / "work"
    rules = _escribir_reglas_canonicas(work / origen.name / "reglas.ods")
    cfg = cargar_config(ruta_origen=origen, ruta_base_work=work, ruta_ods_reglas=rules)
    cfg.asegurar_directorios()

    key = "1045725257__PARTIAL__PARTIAL__3333cccc"
    cdir = cfg.ruta_salida_json / key
    cdir.mkdir(parents=True)
    (cdir / "0_ecumenico.json").write_text(json.dumps({
        "expediente_key": key,
        "numero_de_identidad_del_contratado": "1045725257",
        "tipo_id": "CC",
        "nombre_del_contratado": "PARTIAL",
        "ruta_carpeta": "asesor/cliente/1045725257",
        "asesor": "PARTIAL",
        "cliente": "PARTIAL",
        "lote_grupo": "",
    }), encoding="utf-8")
    (cdir / "1_documento_id.json").write_text(json.dumps({
        "id_documento": 1,
        "tipo_documento": "documento_id",
        "verificacion_identidad": "SI",
        "verificacion_nombre": "SI",
        "fiabilidad": 0.99,
        "documento_id_tipo": "CC",
    }), encoding="utf-8")

    lote = EstadoLote(cfg.ruta_salida_json)
    lote.inicializar_checklist([key])
    lote.marcar_parcial(
        key,
        "segmento 2 fallido",
        cdir,
        archivos_ok=1,
        archivos_fallidos=1,
        detalle_fallos=[{"archivo": "seg002", "error": "segmento fallido"}],
    )

    res = consolidar_resultados(cfg, exportar_ods=False)
    assert res["carpetas_con_problemas"] >= 1
    assert res["total_expedientes"] == 1

    lote_post = EstadoLote(cfg.ruta_salida_json)
    assert lote_post.datos[key]["estado"] == "PARCIAL"
