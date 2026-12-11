"""El cliente de la nube valida, corrige y detecta cortes igual que el local."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from automata_v2.config import cargar_config
from automata_v2.ia.cliente_anthropic import ClienteAnthropicHaiku
from automata_v2.nucleo.reintentos import RechazoIA, RespuestaInvalidaEstructuraIA, RespuestaInvalidaIA

_SCHEMA = {
    "type": "object",
    "properties": {"valor": {"type": "string", "pattern": r"^\d{8}$"}},
    "required": ["valor"],
    "additionalProperties": False,
}


def _mensaje(texto: str, stop_reason: str = "end_turn"):
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=texto)],
        usage=SimpleNamespace(input_tokens=100, cache_creation_input_tokens=0, cache_read_input_tokens=0, output_tokens=10),
    )


class _SdkFalso:
    def __init__(self, respuestas):
        self.respuestas = list(respuestas)
        self.peticiones: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **params):
        self.peticiones.append(params)
        return self.respuestas[min(len(self.peticiones) - 1, len(self.respuestas) - 1)]


def _invocar(tmp_path: Path, respuestas, **cfg_extra):
    cfg = cargar_config(
        ruta_origen=tmp_path / "o", ruta_base_work=tmp_path / "w", proveedor_ia="anthropic",
        anthropic_api_key="test", max_reintentos=3, espera_base=0, **cfg_extra,
    )
    sdk = _SdkFalso(respuestas)
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    cliente = ClienteAnthropicHaiku(cfg, client=sdk)
    llamar = lambda: cliente.invocar_estructurado(pdf, "application/pdf", "prompt", "sistema", _SCHEMA, effort="low")
    return llamar, sdk


def test_respuesta_valida_calcula_costo_y_no_corrige(tmp_path: Path):
    llamar, sdk = _invocar(tmp_path, [_mensaje('{"valor": "20260907"}')])
    res = llamar()
    assert res["json_obj"] == {"valor": "20260907"}
    assert res["validacion"] == {"corregido": False, "mensaje_error": None}
    assert res["costo_usd"] > 0 and res["thinking_usado"] == "low"
    assert len(sdk.peticiones) == 1


def test_pattern_incumplido_se_corrige_una_vez_sin_romper_el_cache(tmp_path: Path):
    llamar, sdk = _invocar(tmp_path, [_mensaje('{"valor": "07-09-2026"}'), _mensaje('{"valor": "20260907"}')])
    res = llamar()
    assert res["json_obj"] == {"valor": "20260907"}
    assert res["validacion"]["corregido"] is True
    sistema = sdk.peticiones[1]["system"]
    assert sistema[0] == sdk.peticiones[0]["system"][0]  # el bloque cacheado no cambia
    assert "CORRECCIÓN OBLIGATORIA" in sistema[1]["text"]


def test_estructura_invalida_persistente_falla_en_dos_llamadas(tmp_path: Path):
    llamar, sdk = _invocar(tmp_path, [_mensaje('{"valor": "x", "extra": 1}')])
    with pytest.raises(RespuestaInvalidaEstructuraIA):
        llamar()
    assert len(sdk.peticiones) == 2


def test_rechazo_no_se_reintenta_y_truncado_si(tmp_path: Path):
    llamar, sdk = _invocar(tmp_path, [_mensaje("", stop_reason="refusal")])
    with pytest.raises(RechazoIA):
        llamar()
    assert len(sdk.peticiones) == 1

    llamar, sdk = _invocar(tmp_path, [_mensaje('{"valor": "2026', stop_reason="max_tokens")])
    with pytest.raises(RespuestaInvalidaIA):
        llamar()
    assert len(sdk.peticiones) == 3
