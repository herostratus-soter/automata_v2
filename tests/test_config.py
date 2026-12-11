"""Pruebas de configuración de auditoría y presupuesto."""

from pathlib import Path

import pytest

from automata_v2.config import RUTA_ODS_REGLAS_DEFAULT, cargar_config


def test_config_crea_auditoria_por_origen(tmp_path: Path) -> None:
    origen = tmp_path / "ARCHIVO_2026-09"
    base_work = tmp_path / "work_automata_v2"

    cfg = cargar_config(ruta_origen=origen, ruta_base_work=base_work, max_costo_usd=5.0)
    assert cfg.ruta_auditoria == base_work / origen.name
    assert cfg.ruta_work == cfg.ruta_auditoria
    assert cfg.ruta_ods_reglas == RUTA_ODS_REGLAS_DEFAULT
    assert cfg.max_costo_usd == 5.0

    cfg.asegurar_directorios()
    assert cfg.ruta_base_work.exists()
    assert cfg.ruta_auditoria.exists()
    assert cfg.ruta_work == cfg.ruta_auditoria


def test_config_local_defaults_y_validaciones(tmp_path: Path) -> None:
    cfg = cargar_config(
        ruta_origen=tmp_path / "origen",
        ruta_base_work=tmp_path / "work",
        proveedor_ia="local",
        hilos_ia=8,
        hilos_ia_local=2,
    )
    assert cfg.hilos_ia_efectivos == 2
    assert cfg.local_modo_pdf == "auto"
    assert cfg.local_pdf_dpi == 150
    assert cfg.local_vision_tokens == 1024
    assert cfg.local_thinking == "off"
    assert cfg.ruta_temp_render == cfg.ruta_work / "temp_render"


def test_config_local_rechaza_valores_invalidos(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        cargar_config(ruta_origen=tmp_path / "o", ruta_base_work=tmp_path / "w", proveedor_ia="otro")
    with pytest.raises(ValueError):
        cargar_config(ruta_origen=tmp_path / "o", ruta_base_work=tmp_path / "w", local_modo_pdf="otro")
    with pytest.raises(ValueError):
        cargar_config(ruta_origen=tmp_path / "o", ruta_base_work=tmp_path / "w", local_pdf_dpi=10)
