# `automata_v2` — Verificador Documental Modular (`claude-haiku-5-5` / Qwen4 local)

Sistema de pre-evaluación binaria y auditoría documental con flujo **en dos pasos por documento**, **segunda pasada para compilados**, seguimiento humano en **`.ods`** y separación estricta de rutas auxiliares fuera de GitHub.

---

## Estructura e Higiene para GitHub

- **`automata_v2/`** *(código limpio versionable)*: no guarda PDFs, salidas JSON, excels ni credenciales (protegido por [`.gitignore`](.gitignore)).
- **`../work_automata_v2/`** *(ruta externa configurable desde `config.py`)*:
  - `reglas.ods`: fuente canónica, ubicada en la raíz de `work_automata_v2/`.
  - `<nombre_del_origen>/`: subcarpeta de auditoría creada con el mismo nombre de la carpeta origen.
    - `staging_preparados/`: copias duplicadas, reparadas, desbloqueadas, comprimidas y divididas. El origen jamás se modifica.
    - `temp_segmentos/`: trozos PDF **temporales** de compilados (**se borran automáticamente** en `finally` al verificar cada segmento).
    - `salida_json/`: resultados **persistentes** (`{id}_{tipo}.json`, `0_ecumenico.json`, `_estado_carpeta.json`, `estado_lote.json`).
    - `salida_excel/`: `<ANIO>_<MES>_contratacion_automata.xlsx` y `seguimiento_pre_y_lote.ods`.
    - `logs/`: `ejecucion.log` y `errores.log`.

---

## Instalación y Configuración Rápida

Entorno Python verificado (`automata_liz`) y requisitos:

```bash
pip install -r automata_v2/requirements.txt
```

Toda la configuración vive en un único archivo: **`automata_v2/config.py`** (excluido por `.gitignore` porque contiene la API key). No hay `.env`, ni variables de entorno, ni flags de configuración en la CLI: rutas, proveedor, credenciales y concurrencia se cambian editando `config.py`.

```python
# Dentro de config.py:
anthropic_api_key = "sk-ant-..."
ruta_origen = Path("/ruta/al/lote")            # carpeta origen (read-only)
ruta_base_work = Path("/ruta/externa/work_automata_v2")
proveedor_ia = "local"                          # o "anthropic"
max_costo_usd = 0.0                             # 0 = sin límite
```

Validar `reglas.ods` como fuente canónica sin saneamientos silenciosos:

```bash
python -m automata_v2.main validar-reglas
```

---

## Uso CLI

Desde la raíz del proyecto (`/mnt/terabyte/desarrollo/tmp_automatizacion`):

### 1. Ejecutar solo pre-evaluación + tablero `.ods` (`$0` de IA)
Descubre expedientes (`CC`, `PPT`, profundidades `2..4+`), detecta por *magic bytes*, repara cabeceras, desbloquea PDFs en staging, convierte `HEIC`/`Office`, comprime con Ghostscript (`>= 5 MB` o `>= 2 MB` con `>= 1 MB/pág`), divide en 3 partes solapadas (`1..P//2`, `P//2+1..P`, `P//4..P-P//4` sobre `>85K` tok / `>44p` / `>28MB`) y genera `seguimiento_pre_y_lote.ods`:

```bash
python -m automata_v2.main preliminar
```

Solo sobre una carpeta puntual:

```bash
python -m automata_v2.main preliminar --solo-carpeta "ARCHIVO_2026-09/DANIELA LOPEZ/PAYJOY COLOMBIA S.A.S/84450600 DE LEON ROMERO JAVIER ENRIQUE"
```

### 2. Piloto controlado en 1 carpeta defectuosa (ideal para presupuesto de `$5`)
Corre `preliminar` + IA en dos pasos (`sync`) + `consolidar` únicamente sobre una carpeta (~`$0.03–$0.06 USD`):

```bash
python -m automata_v2.main piloto --carpeta "ARCHIVO_2026-09/DANIELA LOPEZ/PAYJOY COLOMBIA S.A.S/84450600 DE LEON ROMERO JAVIER ENRIQUE"
```

### 3. Ejecución masiva recomendada (Batch API `-50%` + Prompt Cache `-90%`)
Ejecuta por oleadas (`paso1` -> `paso2 / segmentar` -> `segmentos`) con seguimiento resumible:

```bash
python -m automata_v2.main batch-enviar
python -m automata_v2.main batch-recoger --esperar
# Repetir hasta que batch-enviar informe {"oleada": "completo"}
python -m automata_v2.main consolidar
```

### 4. Ejecución síncrona y reintentos

```bash
python -m automata_v2.main sync --modo pendientes
python -m automata_v2.main sync --modo reintentar
python -m automata_v2.main consolidar
```

---

## Proveedor Local Qwen4 (opt-in)

El flujo también puede usar el servidor local **Strata/Qwen4** (`http://127.0.0.1:21847/v1`) en lugar de Anthropic. En local no hay Batch API ni costo por token. Se activa en `config.py`:

```python
# Dentro de config.py:
proveedor_ia = "local"
url_base_local = "http://127.0.0.1:21847/v1"
modelo_local = "qwen4-35b-a3b-ud-q6_k_xl"
local_modo_pdf = "auto"
local_pdf_dpi = 150
local_vision_tokens = 1024
local_thinking = "off"
hilos_ia_local = 2   # debe coincidir con el --parallel con que se lanzó el servidor
```

Ejecución simple (sin flags de configuración):

```bash
python -m automata_v2.main sync --modo pendientes
python -m automata_v2.main piloto --carpeta "RUTA/CARPETA"
```

Estrategia de PDFs: `auto` envía texto y solo renderiza páginas sin texto; `completo` envía texto + imagen de todas las páginas; `texto` exige texto en todas; `imagen` omite el texto embebido. El proveedor local **no acepta** `document`: solo texto e imágenes (`image_url`). Antes de usar escaneos hay que habilitar visión en Strata (`--vision gpu`, recomendado si queda VRAM libre para la torre visual BF16 de ~900 MB; o `--vision cpu`) y verificar que `/v1/status` reporte `vision.enabled=true` y `vision.available=true`. El límite por imagen del servidor (`vision.max_tokens` en el config de Strata, default 300 en CPU y 1024 en GPU) conviene estar en 1024 para escaneos legibles: editarlo en `~/.local/share/strata/install/strata-<modelo>.json` y relanzar (el setup lo conserva al ser distinto del default); `local_vision_tokens` (config.py) solo afecta la estimación de contexto del lado cliente. Los comandos `batch-*` se rechazan en local; usar `sync`/`piloto`.

---

## Pruebas Automatizadas (`$0` costo IA)

```bash
pytest -v automata_v2/tests/
```
