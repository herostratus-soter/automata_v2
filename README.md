# `automata_v2` — Verificador Documental Modular (`claude-haiku-5-5`)

Sistema de pre-evaluación binaria y auditoría documental con flujo **en dos pasos por documento**, **segunda pasada para compilados**, seguimiento humano en **`.ods`** y separación estricta de rutas auxiliares fuera de GitHub.

---

## Estructura e Higiene para GitHub

- **`automata_v2/`** *(código limpio versionable)*: no guarda PDFs, salidas JSON, excels ni credenciales (protegido por [`.gitignore`](.gitignore)).
- **`../work_automata_v2/`** *(ruta externa configurable desde `config.py` o `.env`)*:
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

Archivo de credenciales (`automata_v2/.env`, excluido por `.gitignore`):

```env
ANTHROPIC_API_KEY=sk-ant-...
AUTOMATA_RUTA_ORIGEN=/ruta/al/lote
AUTOMATA_RUTA_BASE_WORK=/ruta/externa/work_automata_v2
AUTOMATA_MAX_COSTO_USD=5.0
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

## Pruebas Automatizadas (`$0` costo IA)

```bash
pytest -v automata_v2/tests/
```
