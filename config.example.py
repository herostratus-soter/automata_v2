"""Plantilla de configuración de automata_v2.

Copiar a `config.py` (cp config.example.py config.py) y completar rutas y,
si se usa la nube, `anthropic_api_key`. `config.py` es LA configuración: credenciales, rutas, proveedor de IA y
concurrencia se cambian aquí y en ningún otro lado. Está ignorado por Git
(.gitignore) por contener la API key. No hay archivo .env ni variables de
entorno ni flags de configuración en la CLI.

Controla además:
  - Modelo único (claude-haiku-5-5) y tarifas reales Anthropic
  - Umbrales de compresión Ghostscript y división solapada derivados de percentiles
  - Rutas auxiliares externas fuera del repositorio GitHub + política de limpieza
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
RAIZ_WORKSPACE = BASE_DIR.parent

# Variables de ejecución para la auditoría de septiembre 2026.
# Si max_carpetas o max_costo_usd se dejan en 0, no limitan.
RUTA_ORIGEN_DEFAULT = Path("/ruta/a/ARCHIVO_2026-09")
# Carpeta de trabajo (fuera del repositorio): staging, JSON, Excel, .ods y logs.
RUTA_BASE_WORK_DEFAULT = Path("/ruta/externa/work_automata_v2")
# Archivo de reglas (catálogo de tipos de documento y requisitos).
RUTA_ODS_REGLAS_DEFAULT = Path("/ruta/externa/work_automata_v2/reglas.ods")
MAX_CARPETAS_DEFAULT = 0
MAX_COSTO_USD_DEFAULT = 0.0
ANIO_DEFAULT = "2026"
MES_DEFAULT = "09"

CPU_THREADS = os.cpu_count() or 16
DEFAULT_HILOS_PRELIMINAR = min(16, CPU_THREADS)
DEFAULT_HILOS_IA = min(16, CPU_THREADS)
DEFAULT_PROGRESO_CADA_ARCHIVOS = 0


@dataclass
class ConfigSistema:
    """Parámetros completos del sistema."""

    # ── Credenciales y proveedor ──
    anthropic_api_key: str = ""
    modelo_principal: str = "claude-haiku-5-5"

    # ── Proveedor de IA: nube (Anthropic) o servidor local compatible OpenAI ──
    proveedor_ia: str = "local"
    modelo_local: str = "qwen4-35b-a3b-ud-q6_k_xl"
    url_base_local: str = "http://127.0.0.1:21847/v1"
    timeout_local_s: float = 900.0
    hilos_ia_local: int = 2
    local_modo_pdf: str = "auto"
    local_pdf_dpi: int = 150
    local_pdf_min_chars: int = 40
    local_vision_tokens: int = 1024
    local_thinking: str = "off"
    local_escalado_thinking: bool = False
    local_limpiar_render: bool = True

    # ── Tarifas USD / 1M tokens (Claude Haiku 5.5, Dic 2026) ──
    tarifa_in_base: float = 0.10
    tarifa_out_base: float = 0.50
    tarifa_in_sobre_100k_mult: float = 5.0
    umbral_cli_tarifa_x5: int = 100_000
    descuento_batch_mult: float = 0.50
    descuento_cache_read_mult: float = 0.10
    cache_write_mult: float = 1.25

    # ── Política de razonamiento adaptativo (no degradar todo a low) ──
    max_pags_thinking_low: int = 5
    fiabilidad_escalado_high: float = 0.80
    max_tokens_salida_clasif: int = 1024
    max_tokens_salida_reqs: int = 2048
    max_tokens_salida_segmentador: int = 8192

    # ── Período de contratación ──
    anio: str = ANIO_DEFAULT
    mes: str = MES_DEFAULT

    # ── Rutas versionadas / fuente (origen siempre read-only) ──
    ruta_origen: Path = RUTA_ORIGEN_DEFAULT
    ruta_ods_reglas: Path | None = None

    # ── Rutas auxiliares y salidas ──
    # ruta_base_work: carpeta general de trabajo de automata_v2.
    # ruta_auditoria: subcarpeta por mes/auditoría, con el mismo nombre que la carpeta origen.
    # ruta_work: alias operativo de ruta_auditoria para conservar compatibilidad.
    ruta_base_work: Path = RUTA_BASE_WORK_DEFAULT
    ruta_auditoria: Path | None = None
    ruta_work: Path | None = None
    max_costo_usd: float = MAX_COSTO_USD_DEFAULT
    max_batch_requests: int = 0
    ruta_staging: Path | None = None
    ruta_temp_segmentos: Path | None = None
    ruta_temp_render: Path | None = None
    ruta_salida_json: Path | None = None
    ruta_salida_excel: Path | None = None
    ruta_seguimiento_ods: Path | None = None
    ruta_logs: Path | None = None
    ruta_inventario_json: Path | None = None
    ruta_batch_state: Path | None = None
    ruta_cost_ledger: Path | None = None

    # ── Ciclo de vida de archivos temporales vs persistentes ──
    # Los PDFs temporales de segmentos se borran al verificarse; JSONs, .ods, Excel y logs se conservan.
    limpiar_temp_segmentos: bool = True
    limpiar_staging_al_completar: bool = False

    # ── Umbrales empíricos derivados de percentiles (10,581 PDFs) ──
    gs_trigger_min_mb: float = 5.0          # ~p94 de peso total
    gs_density_min_mb: float = 2.0          # combinado con ~p96.5 densidad
    gs_density_mb_per_page: float = 1.0
    gs_second_pass_mb: float = 20.0
    gs_third_pass_mb: float = 28.0
    gs_min_ahorro_ratio: float = 0.90       # requiere >= 10% reducción real

    split_tok_max: int = 85_000             # ~p98.3: ~15% margen debajo de 100K (x5)
    split_pages_max: int = 44               # ~p98.3: mitades <= 22-31 págs
    split_mb_max: float = 28.0              # margen debajo de 32 MB inline Anthropic
    tokens_sistema_est: int = 6_400

    # ── Binarios del sistema ──
    bin_gs: str = "gs"
    bin_soffice: str = "soffice"
    bin_magick: str = "magick"
    bin_ffmpeg: str = "ffmpeg"

    # ── Concurrencia y resiliencia ──
    hilos_preliminar: int = DEFAULT_HILOS_PRELIMINAR
    hilos_ia: int = DEFAULT_HILOS_IA
    progress_cada_archivos: int = DEFAULT_PROGRESO_CADA_ARCHIVOS
    max_reintentos: int = 5
    espera_base: float = 2.0
    max_carpetas: int = MAX_CARPETAS_DEFAULT

    def __post_init__(self) -> None:
        self.proveedor_ia = str(self.proveedor_ia or "local").strip().lower()
        if self.proveedor_ia not in ("anthropic", "local"):
            raise ValueError(f"proveedor_ia inválido: {self.proveedor_ia!r} (use 'anthropic' o 'local')")
        if self.proveedor_ia == "anthropic" and not str(self.anthropic_api_key or "").strip():
            raise ValueError(
                "Falta anthropic_api_key: complétala en config.py "
                "(este archivo está ignorado por Git) o use proveedor_ia='local'"
            )

        self.local_modo_pdf = str(self.local_modo_pdf or "auto").strip().lower()
        if self.local_modo_pdf not in ("auto", "completo", "texto", "imagen"):
            raise ValueError(
                f"local_modo_pdf inválido: {self.local_modo_pdf!r} (use auto, completo, texto o imagen)"
            )

        self.local_thinking = str(self.local_thinking or "off").strip().lower()
        if self.local_thinking not in ("off", "low", "high", "xhigh"):
            raise ValueError(
                f"local_thinking inválido: {self.local_thinking!r} (use off, low, high o xhigh)"
            )
        if int(self.local_pdf_dpi or 0) < 72:
            raise ValueError("local_pdf_dpi debe ser >= 72")
        if int(self.local_pdf_min_chars or 0) < 0:
            raise ValueError("local_pdf_min_chars no puede ser negativo")
        if int(self.local_vision_tokens or 0) < 1:
            raise ValueError("local_vision_tokens debe ser >= 1")
        if int(self.hilos_ia_local or 0) < 1:
            raise ValueError("hilos_ia_local debe ser >= 1")

        self.ruta_origen = Path(self.ruta_origen).resolve()
        self.ruta_base_work = Path(self.ruta_base_work).resolve()

        if self.ruta_auditoria is not None:
            self.ruta_auditoria = Path(self.ruta_auditoria).resolve()
        elif self.ruta_work is not None:
            self.ruta_auditoria = Path(self.ruta_work).resolve()
        else:
            self.ruta_auditoria = self.ruta_base_work / Path(self.ruta_origen).name

        self.ruta_work = self.ruta_auditoria

        if self.ruta_ods_reglas is None:
            self.ruta_ods_reglas = Path(RUTA_ODS_REGLAS_DEFAULT)
        self.ruta_ods_reglas = Path(self.ruta_ods_reglas).resolve()

        if self.ruta_staging is None:
            self.ruta_staging = self.ruta_work / "staging_preparados"
        if self.ruta_temp_segmentos is None:
            self.ruta_temp_segmentos = self.ruta_work / "temp_segmentos"
        if self.ruta_temp_render is None:
            self.ruta_temp_render = self.ruta_work / "temp_render"
        else:
            self.ruta_temp_render = Path(self.ruta_temp_render).expanduser().resolve()
        if self.ruta_salida_json is None:
            self.ruta_salida_json = self.ruta_work / "salida_json"
        if self.ruta_salida_excel is None:
            self.ruta_salida_excel = self.ruta_work / "salida_excel"
        if self.ruta_seguimiento_ods is None:
            self.ruta_seguimiento_ods = self.ruta_salida_excel / "seguimiento_pre_y_lote.ods"
        if self.ruta_logs is None:
            self.ruta_logs = self.ruta_work / "logs"
        if self.ruta_inventario_json is None:
            self.ruta_inventario_json = self.ruta_work / "preliminar_inventario.json"
        if self.ruta_batch_state is None:
            self.ruta_batch_state = self.ruta_work / "batch_state.json"
        if self.ruta_cost_ledger is None:
            self.ruta_cost_ledger = self.ruta_work / "costos_reconciliation.json"

    def asegurar_directorios(self) -> None:
        """Crea todos los directorios auxiliares externos necesarios."""
        for p in (
            self.ruta_base_work,
            self.ruta_auditoria,
            self.ruta_work,
            self.ruta_staging,
            self.ruta_temp_segmentos,
            self.ruta_temp_render,
            self.ruta_salida_json,
            self.ruta_salida_excel,
            self.ruta_logs,
            self.ruta_seguimiento_ods.parent,
            self.ruta_inventario_json.parent,
            self.ruta_cost_ledger.parent,
        ):
            p.mkdir(parents=True, exist_ok=True)

    @property
    def hilos_ia_efectivos(self) -> int:
        """Anthropic conserva hilos_ia; el servidor local se limita a hilos_ia_local."""
        hilos = max(1, int(self.hilos_ia or 1))
        if self.proveedor_ia == "local":
            return max(1, min(hilos, int(self.hilos_ia_local or 1)))
        return hilos


def cargar_config(**overrides) -> ConfigSistema:
    """Construye una configuración lista, permitiendo overrides en tests."""
    return ConfigSistema(**overrides)