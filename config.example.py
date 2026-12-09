"""Plantilla versionable para GitHub — copiar/adaptar vía .env o sobrescribir rutas en config_local.py."""

from pathlib import Path
from automata_v2.config import ConfigSistema, cargar_config


def obtener_config_ejemplo() -> ConfigSistema:
    """Ejemplo de instanciación apuntando rutas auxiliares fuera del repositorio."""
    base_trabajo = Path("/ruta/externa/work_automata_v2")
    return cargar_config(
        ruta_origen=Path("/ruta/a/carpeta_contratados"),
        ruta_base_work=base_trabajo,
        anio="2026",
        mes="09",
        max_carpetas=0,
        max_costo_usd=0,
        limpiar_temp_segmentos=True,
        limpiar_staging_al_completar=False,
    )
