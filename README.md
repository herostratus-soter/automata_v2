# `automata_v2` — auditoría documental de expedientes de contratación

Revisa carpetas de contratación (un expediente por persona), identifica con IA qué documento es cada archivo, verifica que pertenezca a la persona y extrae los datos que piden las reglas. Produce un Excel consolidado y una hoja de auditoría con los documentos que le faltan a cada expediente.

La IA puede ser **local** (Qwen4 servido por Strata, sin costo por token) o **en la nube** (Claude Haiku 5.5). Los dos proveedores usan las mismas instrucciones, los mismos esquemas y las mismas comprobaciones de calidad.

**Documentación completa: [GUIA_DE_USO.md](GUIA_DE_USO.md).**

## Inicio rápido

```bash
source /mnt/terabyte/desarrollo/vm-containers-envs/envs/automata_liz/bin/activate
cd automata_v2
pip install -r requirements.txt        # solo la primera vez
cp config.example.py config.py         # solo la primera vez; luego completar rutas y proveedor
```

Toda la configuración vive en **`config.py`**: rutas, proveedor de IA, credenciales y concurrencia. No hay `.env`, variables de entorno ni opciones de configuración en la línea de comandos. `config.py` está ignorado por Git porque contiene la API key.

```bash
python main.py validar-reglas     # revisa reglas.ods
python main.py preliminar         # prepara archivos e inventario (sin IA)
python main.py sync               # audita con IA; se puede interrumpir y relanzar
python main.py consolidar         # Excel consolidado
python main.py auditoria          # .ods con la hoja BASE 1
```

Probar todo el recorrido sobre una sola carpeta:

```bash
python main.py piloto --carpeta "/ruta/al/expediente"
```

## Comandos

| Comando | Qué hace | Usa IA |
|---|---|:-:|
| `validar-reglas [--full]` | Valida `reglas.ods` sin corregir nada en silencio | – |
| `preliminar [--solo-carpeta RUTA] [--no-ods]` | Descubre expedientes, sanea, comprime y divide archivos; genera el inventario | – |
| `sync [--modo pendientes\|reintentar\|todos] [--solo-carpeta RUTA]` | Audita en modo síncrono (local o nube) | ✔ |
| `batch-enviar [--dry-run] [--solo-carpeta RUTA]` | Envía la siguiente oleada a Message Batches (nube, −50 %) | ✔ |
| `batch-recoger [--esperar] [--intervalo N]` | Descarga y aplica los resultados del batch | ✔ |
| `consolidar` | Genera `<ANIO>_<MES>_contratacion_automata.xlsx` | – |
| `auditoria` | Genera `<ANIO>-<MES>-AUDITORIA_automata.ods` (hoja `BASE 1`) desde el consolidado | – |
| `piloto --carpeta RUTA [--sin-consolidar]` | Preliminar + IA + consolidar + auditoría sobre una carpeta | ✔ |
| `estados` | Tabla de estados de carpeta y qué procesa cada modo | – |

## Dónde queda cada cosa

El código no guarda documentos, salidas ni credenciales. Todo se escribe en la carpeta de trabajo definida en `config.py`, dentro de una subcarpeta con el nombre del origen; la carpeta origen nunca se modifica.

```
<ruta_base_work>/<nombre del origen>/
├── preliminar_inventario.json
├── staging_preparados/        copias saneadas de los archivos
├── salida_json/               un JSON por documento + estados + checklists humanos
├── salida_excel/              consolidado .xlsx y auditoría .ods
└── logs/                      ejecucion.log y errores.log
```

## Código

```
main.py          comandos
config.py        configuración (plantilla: config.example.py)
nucleo/          estados, persistencia, reintentos y logs
reglas/          lectura de reglas.ods, esquemas e instrucciones para la IA
preparacion/     fase preliminar
ia/              clientes de IA (base común, nube y local)
proceso/         dos pasos por documento, compilados, modo sync y modo batch
salidas/         consolidado, hoja BASE 1 y checklists humanos
tests/           pruebas (no llaman a la IA)
```

Pruebas, desde la carpeta que contiene a `automata_v2`:

```bash
python -m pytest -q automata_v2/tests
```
