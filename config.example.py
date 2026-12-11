"""Plantilla versionable para GitHub — referencia de campos configurables.

La configuración real vive en `config.py` (única fuente, ignorada por Git por
contener la API key). No existe `.env` ni variables de entorno ni flags de
configuración en la CLI: todo se cambia editando `config.py`.
"""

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
        # Para el proveedor local (Qwen4 servido por Strata):
        # proveedor_ia="local",
        # modelo_local="qwen4-35b-a3b-ud-q6_k_xl",
        # url_base_local="http://127.0.0.1:21847/v1",
        # local_modo_pdf="auto",
        # local_pdf_dpi=150,
        # local_vision_tokens=1024,
        # local_thinking="off",
        # hilos_ia=1,
    )
