"""Verifica que Anthropic no recibe schemas con properties no soportadas."""

from pathlib import Path

from automata_v2.ia.cliente_anthropic import ClienteAnthropicHaiku
from automata_v2.config import cargar_config


def test_cliente_sanea_schema_claude(tmp_path: Path):
    cfg = cargar_config(anthropic_api_key="test")
    cliente = ClienteAnthropicHaiku(cfg)
    archivo = tmp_path / "test.pdf"
    archivo.write_bytes(b"%PDF-1.4\n")

    params = cliente.construir_params_mensaje(
        ruta_archivo=archivo,
        mime_type="application/pdf",
        prompt_usuario="prompt",
        sistema_cacheado="sistema",
        schema_dict={"type": "integer", "minimum": 0, "pattern": r"^\d+$"},
        effort="low",
        max_tokens=1024,
    )

    assert params["output_config"]["format"]["schema"] == {"type": "integer"}
