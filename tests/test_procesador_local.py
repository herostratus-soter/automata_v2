"""Pruebas de las guardas del proveedor local en el procesador."""

from pathlib import Path

import pytest

from automata_v2.config import cargar_config
from automata_v2.proceso.lote_batch import enviar_siguiente_oleada_batch, recoger_oleada_batch
from automata_v2.proceso.lote_sync import _unidad_requiere_vision_local


def _cfg(tmp_path: Path, **overrides):
    return cargar_config(
        ruta_origen=tmp_path / "origen",
        ruta_base_work=tmp_path / "work",
        proveedor_ia="local",
        **overrides,
    )


def _unidad(mime: str = "application/pdf", paginas: int = 2, con_texto: int = 2) -> dict:
    return {
        "tipo_mime_envio": mime,
        "paginas": paginas,
        "paginas_con_texto": con_texto,
    }


def test_unidad_texto_no_requiere_vision(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert not _unidad_requiere_vision_local(_unidad(), cfg)


def test_unidad_escaneada_requiere_vision(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert _unidad_requiere_vision_local(_unidad(con_texto=0), cfg)
    assert _unidad_requiere_vision_local(_unidad(con_texto=1), cfg)


def test_imagen_y_modos_forzados_requieren_vision(tmp_path: Path) -> None:
    assert _unidad_requiere_vision_local(_unidad("image/png", 1, 0), _cfg(tmp_path))
    assert _unidad_requiere_vision_local(_unidad(), _cfg(tmp_path, local_modo_pdf="completo"))
    assert _unidad_requiere_vision_local(_unidad(), _cfg(tmp_path, local_modo_pdf="imagen"))
    assert not _unidad_requiere_vision_local(_unidad(con_texto=0), _cfg(tmp_path, local_modo_pdf="texto"))


def test_batch_local_falla_antes_de_tocar_api(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    with pytest.raises(RuntimeError, match="Batch"):
        enviar_siguiente_oleada_batch(cfg, dry_run=True)
    with pytest.raises(RuntimeError, match="Batch"):
        recoger_oleada_batch(cfg)
