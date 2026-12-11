"""Hoja BASE 1 de auditoría generada desde el Excel consolidado."""

from pathlib import Path

import pandas as pd

from automata_v2.config import cargar_config
from automata_v2.salidas.auditoria_base1 import (
    ENCABEZADOS,
    HOJA_BASE1,
    VERIFICACIONES,
    construir_fila_base1,
    generar_auditoria_base1,
)
from automata_v2.salidas.consolidar import HOJA_CONTRATADOS, ruta_excel_consolidado

TODOS = sorted({t for v in VERIFICACIONES for t in v.tipos} | {"curso_etica", "curso_cultura", "curso_otro"})


def _fila(cliente: str = "LG", faltan: tuple[str, ...] = (), **extra) -> dict:
    fila = {f"{t}_existe": ("NO" if t in faltan else "SI") for t in TODOS}
    fila.update({
        "numero de identidad del contratado": "80072496",
        "tipo_id": "CC",
        "nombre del contratado": "OLIVARES WILLIAM",
        "cliente": cliente,
        "contrato_laboral_ciudad": "BOGOTA",
        "contrato_laboral_fecha": "20260907",
    })
    fila.update(extra)
    return fila


def _por_columna(fila: list) -> dict:
    # «CEDULA» aparece dos veces: la primera es el número, la segunda la verificación.
    d = {}
    for i, col in enumerate(ENCABEZADOS):
        d[col if col not in d else f"{col}#2"] = fila[i]
    return d


def test_expediente_completo_queda_ok():
    r = _por_columna(construir_fila_base1(_fila(cliente="BANCO DE BOGOTA")))
    assert len(ENCABEZADOS) == 34 and len(r) == 34
    assert (r["TIPO DOCUMENTO"], r["CEDULA"], r["CIUDAD"], r["FECHA DE INGRESO"]) == ("CC", 80072496, "BOGOTA", "9/7/2026")
    assert r["OBSERVACIONES DE CONTRATACION (DOCUMENTO PENDIENTE)"] == "OK"
    assert r["OBSERVACIONES DE SELECCIÓN"] == "OK"
    assert r["OBSERVACIONES DE FORMACION (DOCUMENTO PENDIENTE)"] == "OK"
    assert all(r[c] == "SI" for c in list(r)[10:])
    assert r["CEDULA#2"] == "SI"


def test_faltantes_van_a_su_columna_de_observaciones():
    fila = _fila(
        cliente="TIGO SVR",
        faltan=("cesantias", "pension_y_cesantias", "ccf", "pruebas_psicotecnicas", "evaluaciones_plataforma",
                "verificacion_referencias", "informe_datacredito", "curso_etica"),
    )
    r = _por_columna(construir_fila_base1(fila))
    assert r["OBSERVACIONES DE CONTRATACION (DOCUMENTO PENDIENTE)"] == "CESANTIAS, CAJA DE COMPENSACION"
    assert r["OBSERVACIONES DE SELECCIÓN"] == "DATA CREDITO, PRUEBA, REFERENCIACION"
    assert r["OBSERVACIONES DE FORMACION (DOCUMENTO PENDIENTE)"] == "ETICA"
    assert (r["AFC"], r["AFP"], r["CAJA DE COMPENSASION"], r["CURSOS "], r["DATA CREDITO"]) == ("NO", "SI", "NO", "NO", "NO")
    assert r["MANUAL"] == "SI"  # no se exige a TIGO, pero existe


def test_curso_otro_cubre_el_curso_de_cultura():
    r = _por_columna(construir_fila_base1(_fila(faltan=("curso_cultura",))))
    assert (r["CURSOS "], r["OBSERVACIONES DE FORMACION (DOCUMENTO PENDIENTE)"]) == ("SI", "OK")
    r = _por_columna(construir_fila_base1(_fila(faltan=("curso_cultura", "curso_otro"))))
    assert (r["CURSOS "], r["OBSERVACIONES DE FORMACION (DOCUMENTO PENDIENTE)"]) == ("NO", "CULTURA")


def test_documentos_condicionales_no_se_exigen_a_otros_clientes():
    fila = _fila(cliente="LG", faltan=("informe_datacredito", "visita_domiciliaria", "informe_bases", "manual_de_funciones"))
    r = _por_columna(construir_fila_base1(fila))
    assert (r["DATA CREDITO"], r["VISITA DOMICILIARIA"], r["BASES"], r["MANUAL"]) == ("", "", "", "")
    assert r["OBSERVACIONES DE SELECCIÓN"] == "OK"
    assert r["OBSERVACIONES DE CONTRATACION (DOCUMENTO PENDIENTE)"] == "OK"


def test_pension_y_cesantias_cubre_afp_y_afc_y_sin_cursos_dice_cursos():
    fila = _fila(faltan=("prensiones", "cesantias", "curso_etica", "curso_cultura", "curso_otro"), tipo_id="PPT")
    r = _por_columna(construir_fila_base1(fila))
    assert (r["AFP"], r["AFC"], r["TIPO DOCUMENTO"]) == ("SI", "SI", "PT")
    assert r["OBSERVACIONES DE FORMACION (DOCUMENTO PENDIENTE)"] == "CURSOS"


def test_expediente_sin_documentos_queda_sin_evaluar():
    r = _por_columna(construir_fila_base1(_fila(faltan=tuple(TODOS))))
    assert r["OBSERVACIONES DE CONTRATACION (DOCUMENTO PENDIENTE)"] == "SIN EVALUAR"
    assert all(r[c] == "" for c in list(r)[10:])


def test_genera_ods_desde_el_excel_consolidado(tmp_path: Path):
    cfg = cargar_config(ruta_origen=tmp_path / "ARCHIVO", ruta_base_work=tmp_path / "work", anio="2026", mes="09")
    cfg.asegurar_directorios()
    filas = [_fila(), _fila(cliente="TIGO", faltan=("arl",), **{"numero de identidad del contratado": "0012345"})]
    with pd.ExcelWriter(ruta_excel_consolidado(cfg), engine="openpyxl") as writer:
        pd.DataFrame(filas).to_excel(writer, sheet_name=HOJA_CONTRATADOS, index=False)

    res = generar_auditoria_base1(cfg)

    assert res["total_expedientes"] == 2 and res["contratacion_ok"] == 1
    assert Path(res["ruta_ods"]).name == "2026-09-AUDITORIA_automata.ods"
    hoja = pd.read_excel(res["ruta_ods"], engine="odf", sheet_name=HOJA_BASE1, header=None, dtype=str)
    assert hoja.iloc[0].tolist() == ENCABEZADOS
    assert hoja.iloc[2, 1] == "0012345"  # conserva ceros iniciales
    assert hoja.iloc[2, 4] == "ARL"
