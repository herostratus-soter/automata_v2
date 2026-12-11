"""Modo batch de punta a punta con un cliente falso: mismas reglas de calidad que el modo sync."""

import json
from pathlib import Path

import pytest

import automata_v2.proceso.lote_batch as lb
from automata_v2.config import cargar_config
from automata_v2.ia.cliente_anthropic import ClienteAnthropicHaiku
from automata_v2.nucleo.estado import EstadoLote
from automata_v2.preparacion.preliminar import ejecutar_preliminar
from automata_v2.reglas.catalogo import limpiar_cache_catalogo
from automata_v2.tests.test_segundapasada_y_split import _crear_pdf, _escribir_reglas_canonicas


def _cliente_falso(evidencia_real: bool, fecha: str = "20260901"):
    class _BatchFalso(ClienteAnthropicHaiku):
        ultimo: list[dict] = []

        def enviar_batch(self, requests):
            type(self).ultimo = requests
            return {"batch_id": "b1", "processing_status": "in_progress", "total_requests": len(requests)}

        def estado_batch(self, batch_id):
            return {"batch_id": batch_id, "processing_status": "ended", "request_counts": {}}

        def descargar_resultados_batch(self, batch_id):
            salida = []
            for req in type(self).ultimo:
                props = req["params"]["output_config"]["format"]["schema"]["properties"]
                if "tipo_documento" in props:
                    obj = {
                        "id_documento": 2, "tipo_documento": "contrato_laboral", "verificacion_identidad": "SI",
                        "verificacion_nombre": "SI", "razon_clasificacion": "contrato", "fiabilidad": 0.9,
                        "pagina_evidencia": 1, "texto_identificador": "CONTRATO DE TRABAJO", "evidencia_real": evidencia_real,
                    }
                else:
                    obj = {"contrato_laboral_fecha": fecha, "contrato_laboral_firma": "SI", "contrato_laboral_ciudad": "Bogotá"}
                salida.append({"custom_id": req["custom_id"], "ok": True, "json_obj": obj,
                               "usage": {"input_tokens": 500, "output_tokens": 50}, "costo_usd": 0.0001})
            return salida

    return _BatchFalso


@pytest.fixture
def cfg(tmp_path: Path):
    limpiar_cache_catalogo()
    origen, work = tmp_path / "origen", tmp_path / "work"
    _crear_pdf(origen / "ASESOR" / "CLIENTE" / "79976825 JUAN TEST" / "contrato.pdf", paginas=2)
    cfg = cargar_config(
        ruta_origen=origen, ruta_base_work=work, proveedor_ia="anthropic", anthropic_api_key="test",
        ruta_ods_reglas=_escribir_reglas_canonicas(work / "reglas.ods"), max_carpetas=0, max_costo_usd=0,
    )
    ejecutar_preliminar(cfg, exportar_ods=False)
    return cfg


def _jsons(cfg) -> list[dict]:
    return [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(cfg.ruta_salida_json.glob("*/*.json"))
        if not p.name.startswith(("0_", "_"))
    ]


def test_batch_dos_oleadas_produce_el_mismo_json_que_sync(cfg, monkeypatch):
    monkeypatch.setattr(lb, "ClienteAnthropicHaiku", _cliente_falso(evidencia_real=True))

    assert lb.enviar_siguiente_oleada_batch(cfg)["oleada"] == "oleada1_paso1"
    assert lb.recoger_oleada_batch(cfg)["ok_count"] == 1
    assert _jsons(cfg) == []  # falta el Paso 2

    assert lb.enviar_siguiente_oleada_batch(cfg)["oleada"] == "oleada2_reqs_y_seg"
    assert lb.recoger_oleada_batch(cfg)["ok_count"] == 1

    (doc,) = _jsons(cfg)
    assert doc["tipo_documento"] == "contrato_laboral" and doc["id_documento"] == 2
    assert doc["contrato_laboral_fecha"] == "20260901" and doc["contrato_laboral_ciudad"] == "BOGOTA"
    assert doc["descartado_por_evidencia"] is False and doc["pagina_evidencia_global"] == 1
    assert set(doc["ia_validacion"]) == {"paso1", "paso2"}
    assert doc["ruta_original"].endswith("contrato.pdf") and doc["es_segmento"] is False
    assert doc["costo_usd"] == pytest.approx(0.0002)

    (estado,) = EstadoLote(cfg.ruta_salida_json).datos.values()
    assert estado["estado"] == "COMPLETADO"
    assert lb.enviar_siguiente_oleada_batch(cfg)["oleada"] == "completo"


def test_batch_aplica_gate_de_evidencia_y_no_pide_paso2(cfg, monkeypatch):
    monkeypatch.setattr(lb, "ClienteAnthropicHaiku", _cliente_falso(evidencia_real=False))

    lb.enviar_siguiente_oleada_batch(cfg)
    lb.recoger_oleada_batch(cfg)

    (doc,) = _jsons(cfg)
    assert doc["descartado_por_evidencia"] is True and doc["verificacion_identidad"] == "NO"
    assert "contrato_laboral_fecha" not in doc
    assert lb.enviar_siguiente_oleada_batch(cfg)["oleada"] == "completo"


def test_batch_rechaza_respuesta_que_no_cumple_el_esquema(cfg, monkeypatch):
    monkeypatch.setattr(lb, "ClienteAnthropicHaiku", _cliente_falso(evidencia_real=True, fecha="01/09/2026"))

    lb.enviar_siguiente_oleada_batch(cfg)
    lb.recoger_oleada_batch(cfg)
    lb.enviar_siguiente_oleada_batch(cfg)
    res = lb.recoger_oleada_batch(cfg)

    assert res["error_count"] == 1 and _jsons(cfg) == []
    assert lb.enviar_siguiente_oleada_batch(cfg)["oleada"] == "oleada2_reqs_y_seg"  # se vuelve a pedir el Paso 2
