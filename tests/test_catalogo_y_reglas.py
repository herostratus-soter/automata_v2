"""Verifica lectura canónica de reglas.ods, sin saneamientos silenciosos."""

import json
from pathlib import Path

import pandas as pd

from automata_v2.reglas.catalogo import (
    id_por_tipo,
    leer_catalogo_estructurado,
    limpiar_cache_catalogo,
    ods_fila_con_otros_string,
    ods_string,
    schema_clasificador,
    schema_clasificador_heuristico,
    schema_requisitos,
    schema_segmentador,
)
from automata_v2.reglas.reglas_canon import (
    ReglasInvalidasError,
    construir_report_reglas,
    sanitar_schema_claude,
    validar_reglas_canonicas,
)
from automata_v2.tests.helpers import escribir_reglas


def _escribir_reglas(
    ruta: Path,
    filas: list[dict[str, object]],
    hoja: str = "Hoja 1",
) -> Path:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(filas)
    with pd.ExcelWriter(ruta, engine="odf") as writer:
        df.to_excel(writer, sheet_name=hoja, index=False)
    return ruta


def test_lee_reglas_canonicas_preserva_id_requisito_y_no_renombra_typo(tmp_path: Path):
    limpiar_cache_catalogo()
    ruta = _escribir_reglas(
        tmp_path / "reglas_canon_test.ods",
        [
            {
                "id documento": 1,
                "tipo de documento": "prensiones",
                "descripcion tipo de documento": "documento presional",
                "id_requisito": "prensiones_resultado",
                "descripcion requisito": "resultado presional",
                "output": "SI/NO",
            },
            {
                "id documento": 1,
                "tipo de documento": "prensiones",
                "descripcion tipo de documento": "documento presional",
                "id_requisito": "prensiones_fecha",
                "descripcion requisito": "fecha",
                "output": "formato:aaaammdd",
            },
            {
                "id documento": 2,
                "tipo de documento": "contrato",
                "descripcion tipo de documento": "contrato de prestación de servicios",
                "id_requisito": "contrato_laboral_firma",
                "descripcion requisito": "firma",
                "output": "SI/NO",
            },
        ],
    )

    cat = validar_reglas_canonicas(ruta, strict=False)[0]
    assert sorted(cat) == [1, 2]
    assert cat[1]["documento"] == "prensiones"
    assert cat[1]["obligatorio"] is None
    assert cat[1]["grupo_exclusion"] is None
    assert len(cat[1]["reqs"]) == 2
    assert cat[1]["reqs"][0]["id_requisito"] == "prensiones_resultado"
    assert cat[1]["reqs"][0]["schema"]["enum"] == ["SI", "NO"]
    assert cat[1]["reqs"][1]["schema"]["pattern"] == r"^\d{8}$"

    cat2 = leer_catalogo_estructurado(ruta)
    assert cat2 == cat

    sch_clas = schema_clasificador(ruta)
    assert sch_clas["properties"]["id_documento"]["enum"] == [1, 2]
    assert sch_clas["properties"]["tipo_documento"]["enum"] == ["prensiones", "contrato"]

    sch_req = schema_requisitos(cat2[1]["reqs"])
    assert sch_req is not None
    assert sch_req["properties"]["prensiones_resultado"]["anyOf"][0]["enum"] == ["SI", "NO"]
    assert sch_req["properties"]["prensiones_fecha"]["anyOf"][0]["pattern"] == r"^\d{8}$"
    assert id_por_tipo(ruta, "prensiones") == 1


def test_canon_rechaza_id_documento_duplicado_sin_reenumar(tmp_path: Path):
    limpiar_cache_catalogo()
    ruta = _escribir_reglas(
        tmp_path / "reglas_duplicadas.ods",
        [
            {
                "id documento": 1,
                "tipo de documento": "referencia_laboral",
                "descripcion tipo de documento": "referencia laboral",
                "id_requisito": "referencia_firma",
                "descripcion requisito": "firma",
                "output": "SI/NO",
            },
            {
                "id documento": 1,
                "tipo de documento": "hoja_de_vida",
                "descripcion tipo de documento": "hoja de vida",
                "id_requisito": "hoja_de_vida_firma",
                "descripcion requisito": "firma",
                "output": "SI/NO",
            },
        ],
    )

    catalogo, errores = validar_reglas_canonicas(ruta, strict=False)
    assert catalogo
    assert any("ya pertenece" in e["error"] for e in errores)

    report = construir_report_reglas(ruta)
    assert not report.empty
    assert report.iloc[0]["origen"] == "error_reglas"

    try:
        validar_reglas_canonicas(ruta, strict=True)
    except ReglasInvalidasError as exc:
        assert "reglas_duplicadas.ods" in str(exc)
    else:
        raise AssertionError("validar_reglas_canonicas no lanzó ReglasInvalidasError")

    try:
        leer_catalogo_estructurado(ruta)
    except ReglasInvalidasError as exc:
        assert "ya pertenece" in str(exc)
    else:
        raise AssertionError("leer_catalogo_estructurado no lanzó ReglasInvalidasError")


def test_ods_fila_con_otros_heuristico_usa_catalogo_canonico(tmp_path: Path):
    limpiar_cache_catalogo()
    ruta = _escribir_reglas(
        tmp_path / "reglas_heur_test.ods",
        [
            {
                "id documento": 4,
                "tipo de documento": "curso_cultura",
                "descripcion tipo de documento": "certificado de curso de cultura",
                "id_requisito": "curso_cultura_firma",
                "descripcion requisito": "firma",
                "output": "SI/NO",
            },
            {
                "id documento": 32,
                "tipo de documento": "otros",
                "descripcion tipo de documento": "tipo residual",
                "id_requisito": "otros_firma",
                "descripcion requisito": "firma",
                "output": "SI/NO",
            },
        ],
    )

    ctx = ods_fila_con_otros_string(ruta, 4)
    assert 'tipo_documento: "curso_cultura"' in ctx
    assert 'id_documento 32 — tipo_documento: "otros"' in ctx
    assert "req" not in ctx and "comentario" not in ctx
    assert "formato esperado" not in ctx

    sch = schema_clasificador_heuristico(ruta, 4)
    assert sch["properties"]["id_documento"]["enum"] == [4, 32]
    assert sch["properties"]["tipo_documento"]["enum"] == ["curso_cultura", "otros"]

    sch_seg = schema_segmentador(ruta)
    assert sch_seg["properties"]["segmentos"]["items"]["additionalProperties"] is False


def test_schemas_para_claude_respetan_formatos_canonicos(tmp_path: Path):
    limpiar_cache_catalogo()
    ruta = escribir_reglas(
        tmp_path / "reglas_claude_test.ods",
        [
            {
                "id documento": 15,
                "tipo de documento": "cuenta_bancaria",
                "descripcion tipo de documento": "certificado de cuenta bancaria",
                "id_requisito": "cuenta_bancaria_numero",
                "descripcion requisito": "numero de cuenta bancaria completo",
                "output": "entero sin espacios ni puntos",
            },
            {
                "id documento": 16,
                "tipo de documento": "prensiones",
                "descripcion tipo de documento": "documento presional",
                "id_requisito": "prensiones_numero",
                "descripcion requisito": "numero presional",
                "output": "entero",
            },
        ],
    )

    cat, errores = validar_reglas_canonicas(ruta, strict=False)
    assert not errores

    req_num = cat[15]["reqs"][0]
    assert req_num["schema"] == {"type": "string", "pattern": r"^\d+$"}
    assert req_num["formato_validado"] == r"pattern: ^\d+$"

    req_int = cat[16]["reqs"][0]
    assert req_int["schema"] == {"type": "integer"}
    assert req_int["formato_validado"] == "integer"

    sch_req = schema_requisitos(cat[15]["reqs"])
    assert sch_req is not None
    assert "minimum" not in sch_req["properties"]["cuenta_bancaria_numero"]["anyOf"][0]
    assert sch_req["properties"]["cuenta_bancaria_numero"]["anyOf"][0]["pattern"] == r"^\d+$"

    sch_int = schema_requisitos(cat[16]["reqs"])
    assert sch_int is not None
    assert "minimum" not in sch_int["properties"]["prensiones_numero"]["anyOf"][0]


def test_sanitar_schema_claude_elimina_properties_no_soportadas():
    cleaned = sanitar_schema_claude({"type": "integer", "minimum": 0, "pattern": r"^\d+$"})
    assert cleaned == {"type": "integer"}
    assert sanitar_schema_claude({"type": "string", "pattern": r"^\d+$"}) == {
        "type": "string",
        "pattern": r"^\d+$",
    }


def test_prompts_de_clasificacion_excluyen_requisitos(tmp_path: Path):
    limpiar_cache_catalogo()
    ruta = _escribir_reglas(
        tmp_path / "reglas_prompt_test.ods",
        [
            {
                "id documento": 32,
                "tipo de documento": "otros",
                "descripcion tipo de documento": "tipo residual",
                "id_requisito": "otros_comentario",
                "descripcion requisito": "comentario explicativo del tipo de documento",
                "output": "string entre comillas \"comentario\"",
            },
        ],
    )

    ctx = ods_string(ruta)
    assert 'tipo_documento: "otros"' in ctx
    assert "comentario" not in ctx
    assert "req1" not in ctx
    assert "formato esperado" not in ctx

    heur = ods_fila_con_otros_string(ruta, 32)
    assert "comentario" not in heur
    assert "req1" not in heur


def test_requisito_texto_libre_genera_schema_sin_pattern(tmp_path: Path):
    limpiar_cache_catalogo()
    ruta = _escribir_reglas(
        tmp_path / "reglas_texto_libre.ods",
        [
            {
                "id documento": 32,
                "tipo de documento": "otros",
                "descripcion tipo de documento": "tipo residual",
                "id_requisito": "otros_comentario",
                "descripcion requisito": "comentario explicativo del tipo de documento",
                "output": "texto libre",
            },
        ],
    )

    cat, errores = validar_reglas_canonicas(ruta, strict=False)
    assert not errores
    req = cat[32]["reqs"][0]
    assert req["schema"] == {"type": "string"}
    assert "pattern" not in req["schema"]

    sch = schema_requisitos(cat[32]["reqs"])
    assert sch is not None
    prop = sch["properties"]["otros_comentario"]
    assert "pattern" not in json.dumps(prop)


def test_leyenda_canonica_formato_validado_fiel(tmp_path: Path):
    limpiar_cache_catalogo()
    ruta = escribir_reglas(
        tmp_path / "reglas_fiel_test.ods",
        [
            {
                "id documento": 15,
                "tipo de documento": "cuenta_bancaria",
                "descripcion tipo de documento": "certificado de cuenta bancaria",
                "id_requisito": "cuenta_bancaria_numero",
                "descripcion requisito": "numero de cuenta bancaria completo",
                "output": "entero sin espacios ni puntos",
            },
            {
                "id documento": 16,
                "tipo de documento": "prensiones",
                "descripcion tipo de documento": "documento presional",
                "id_requisito": "prensiones_numero",
                "descripcion requisito": "numero presional",
                "output": "entero",
            },
        ],
    )

    report = construir_report_reglas(ruta)
    row_num = report[report["columna_excel"] == "cuenta_bancaria_numero"].iloc[0]
    row_int = report[report["columna_excel"] == "prensiones_numero"].iloc[0]
    assert row_num["formato_validado"] == r"pattern: ^\d+$"
    assert row_int["formato_validado"] == "integer"
