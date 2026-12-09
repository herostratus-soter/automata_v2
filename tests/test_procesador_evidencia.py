from pathlib import Path
from typing import Any

from automata_v2.consolidar import leer_carpeta_contratado
from automata_v2.procesador import _validar_evidencia_clasificacion


def test_validar_evidencia_rechaza_checklist_control():
    resultado: dict[str, Any] = {
        "tipo_documento": "checklist_documentos",
        "pagina_evidencia": 3,
        "texto_identificador": "tabla de control checklist",
        "evidencia_real": True,
        "razon_clasificacion": "control",
    }
    unidad = {"rango_global_inicio": 1, "rango_global_fin": 5}
    res = _validar_evidencia_clasificacion(resultado, unidad, {})
    assert res["descartado_por_evidencia"] is True
    assert res["evidencia_real"] is False
    assert "checklist" in res["evidencia_validacion_motivo"]


def test_validar_evidencia_normaliza_pagina_local_segmento():
    resultado: dict[str, Any] = {
        "tipo_documento": "antecedente_policia",
        "pagina_evidencia": 1,
        "texto_identificador": "certificado de antecedentes",
        "evidencia_real": True,
        "razon_clasificacion": "documento real",
    }
    unidad = {"rango_global_inicio": 24, "rango_global_fin": 24}
    res = _validar_evidencia_clasificacion(resultado, unidad, {})
    assert res["descartado_por_evidencia"] is False
    assert res["pagina_evidencia_local"] == 1
    assert res["pagina_evidencia_global"] == 24
    assert res["pagina_evidencia"] == 24


def test_validar_evidencia_acepta_pagina_texto_real():
    resultado: dict[str, Any] = {
        "tipo_documento": "contrato_laboral",
        "pagina_evidencia": 2,
        "texto_identificador": "firma contrato",
        "evidencia_real": True,
        "razon_clasificacion": "contrato real",
    }
    unidad = {"rango_global_inicio": 1, "rango_global_fin": 5}
    res = _validar_evidencia_clasificacion(resultado, unidad, {})
    assert res["descartado_por_evidencia"] is False
    assert res["evidencia_real"] is True


def test_validar_evidencia_rechaza_pagina_fuera_de_rango():
    resultado: dict[str, Any] = {
        "tipo_documento": "formatos_para_la_contratacion",
        "pagina_evidencia": 11,
        "texto_identificador": "firma formato",
        "evidencia_real": True,
        "razon_clasificacion": "formato real",
        "verificacion_identidad": "SI",
        "verificacion_nombre": "SI",
    }
    unidad = {"rango_global_inicio": 1, "rango_global_fin": 5}
    res = _validar_evidencia_clasificacion(resultado, unidad, {})
    assert res["descartado_por_evidencia"] is True
    assert res["evidencia_real"] is False
    assert res["verificacion_identidad"] == "NO"
    assert res["verificacion_nombre"] == "NO"
    assert "fuera de rango" in res["evidencia_validacion_motivo"]


def test_consolidar_ignora_descartado_por_evidencia(tmp_path: Path):
    carpeta = tmp_path / "carpeta"
    carpeta.mkdir()
    valid = {
        "id_documento": 2,
        "tipo_documento": "contrato_laboral",
        "verificacion_identidad": "SI",
        "verificacion_nombre": "SI",
        "fiabilidad": 0.9,
        "evidencia_real": True,
        "pagina_evidencia": 1,
        "texto_identificador": "contrato real",
    }
    falso = {
        "id_documento": 28,
        "tipo_documento": "checklist_documentos",
        "verificacion_identidad": "SI",
        "verificacion_nombre": "SI",
        "fiabilidad": 0.9,
        "descartado_por_evidencia": True,
        "evidencia_real": False,
        "pagina_evidencia": 1,
        "texto_identificador": "checklist",
    }
    import json

    (carpeta / "2_contrato_laboral.json").write_text(json.dumps(valid), encoding="utf-8")
    (carpeta / "28_checklist_documentos.json").write_text(json.dumps(falso), encoding="utf-8")

    por_tipo, _, _, cant = leer_carpeta_contratado(carpeta)
    assert cant == 1
    assert "contrato_laboral" in por_tipo
    assert "checklist_documentos" not in por_tipo
