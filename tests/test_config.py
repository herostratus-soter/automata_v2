"""Pruebas de configuración de auditoría y presupuesto."""

from pathlib import Path

from automata_v2.config import cargar_config


def test_config_crea_auditoria_por_origen(tmp_path: Path) -> None:
    origen = tmp_path / "ARCHIVO_2026-09"
    base_work = tmp_path / "work_automata_v2"

    cfg = cargar_config(ruta_origen=origen, ruta_base_work=base_work, max_costo_usd=5.0)
    assert cfg.ruta_auditoria == base_work / origen.name
    assert cfg.ruta_work == cfg.ruta_auditoria
    assert cfg.ruta_ods_reglas == base_work / "reglas.ods"
    assert cfg.max_costo_usd == 5.0

    cfg.asegurar_directorios()
    assert cfg.ruta_base_work.exists()
    assert cfg.ruta_auditoria.exists()
    assert cfg.ruta_work == cfg.ruta_auditoria
