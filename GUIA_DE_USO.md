# Guía de uso de `automata_v2`

Guía completa del programa: desde el entorno hasta las consolidaciones. Reemplaza a `GUIA_DE_USO.pdf`.

`automata_v2` revisa carpetas de contratación (un expediente por persona), identifica con IA qué documento es cada archivo, verifica que pertenezca a la persona y extrae los datos que piden las reglas. Con eso produce un Excel consolidado y una hoja de auditoría con los documentos que le faltan a cada expediente.

## Contenido

1. [Cómo funciona, en una página](#1-cómo-funciona-en-una-página)
2. [Entorno](#2-entorno)
3. [Configuración: `config.py`](#3-configuración-configpy)
4. [Reglas: `reglas.ods`](#4-reglas-reglasods)
5. [Paso 1 — Preliminar](#5-paso-1--preliminar)
6. [Paso 2 — Auditar con IA](#6-paso-2--auditar-con-ia)
7. [Paso 3 — Consolidar](#7-paso-3--consolidar)
8. [Paso 4 — Hoja de auditoría BASE 1](#8-paso-4--hoja-de-auditoría-base-1)
9. [Estados y reanudación](#9-estados-y-reanudación)
10. [Archivos que produce](#10-archivos-que-produce)
11. [Logs](#11-logs)
12. [Organización del código](#12-organización-del-código)
13. [Problemas frecuentes](#13-problemas-frecuentes)

---

## 1. Cómo funciona, en una página

```
carpeta origen ──► preliminar ──► sync / batch ──► consolidar ──► auditoria
 (solo lectura)     (sin IA)        (con IA)        (sin IA)       (sin IA)
                       │               │               │              │
                 inventario +     un JSON por      Excel de       .ods con la
                 copia saneada    documento        contratados    hoja BASE 1
```

| Paso | Comando | Usa IA | Qué deja |
|---|---|---|---|
| Validar reglas | `python main.py validar-reglas` | No | Reporte de errores de `reglas.ods`, si los hay |
| Preliminar | `python main.py preliminar` | No | Copia saneada de los archivos + `preliminar_inventario.json` |
| Auditar | `python main.py sync` (o `batch-*` en la nube) | Sí | `salida_json/<expediente>/<id>_<tipo>.json` |
| Consolidar | `python main.py consolidar` | No | `<ANIO>_<MES>_contratacion_automata.xlsx` |
| Auditoría | `python main.py auditoria` | No | `<ANIO>-<MES>-AUDITORIA_automata.ods` (hoja `BASE 1`) |

La carpeta origen nunca se modifica: todo se escribe en la carpeta de trabajo. Cada paso se puede repetir; lo ya terminado no se vuelve a pagar ni a procesar.

Para probar todo el recorrido sobre una sola carpeta:

```bash
python main.py piloto --carpeta "/ruta/a/ARCHIVO_2026-09/ASESOR/CLIENTE/1234567 APELLIDOS NOMBRES"
```

---

## 2. Entorno

### Python

Se usa el entorno real del proyecto y los comandos se corren dentro de la carpeta `automata_v2`:

```bash
source /mnt/terabyte/desarrollo/vm-containers-envs/envs/automata_liz/bin/activate
cd /mnt/terabyte/desarrollo/tmp_automatizacion/automata_v2
python main.py --help
```

Instalación en un entorno nuevo:

```bash
pip install -r requirements.txt
cp config.example.py config.py     # y completar rutas (y la API key si se usa la nube)
```

### Programas del sistema

| Programa | Para qué | Variable en `config.py` |
|---|---|---|
| Ghostscript (`gs`) | Reparar, desbloquear y comprimir PDFs | `bin_gs` |
| LibreOffice (`soffice`) | Convertir Word/Excel a PDF | `bin_soffice` |
| ImageMagick (`magick`) | Convertir HEIC y otras imágenes | `bin_magick` |
| Poppler (`pdftoppm`) | Renderizar páginas escaneadas (solo IA local) | — |

### Proveedor de IA

Se elige con `proveedor_ia` en `config.py`:

- **`"local"`** — servidor Strata/Qwen4 en `url_base_local`. Sin costo por token. Solo modo `sync`/`piloto`.
- **`"anthropic"`** — Claude Haiku 5.5 en la nube. Requiere `anthropic_api_key`. Admite `sync`, `piloto` y `batch-*` (mitad de precio).

Los dos proveedores comparten las mismas instrucciones, los mismos esquemas y las mismas comprobaciones (ver [6.4](#64-qué-garantiza-la-calidad-de-cada-respuesta)).

**Servidor local.** Antes de una corrida debe estar arriba con visión habilitada y tantos paralelos como `hilos_ia_local`:

```bash
strata launch --preset automata_qwen4_q6_256k --vision gpu --parallel 2 --no-tui --yes
curl -s http://127.0.0.1:21847/v1/models | head -3      # servidor vivo
curl -s http://127.0.0.1:21847/v1/status                 # vision.enabled y vision.available en true
```

Al arrancar `sync`, el programa consulta el servidor y lo confirma en el log (`[IA_LOCAL] modelo=... vision=True concurrencia=2`). Si hay documentos escaneados y la visión está apagada, se detiene antes de empezar.

---

## 3. Configuración: `config.py`

**Toda la configuración vive en `config.py`.** No hay `.env`, ni variables de entorno, ni opciones de configuración en la línea de comandos: rutas, proveedor, credenciales y concurrencia se cambian editando ese archivo. `config.py` está ignorado por Git porque contiene la API key; lo que se versiona es la plantilla `config.example.py`.

### Lo que se cambia en cada auditoría

Están al principio del archivo:

| Variable | Significado |
|---|---|
| `RUTA_ORIGEN_DEFAULT` | Carpeta padre con los expedientes a evaluar (solo lectura) |
| `RUTA_BASE_WORK_DEFAULT` | Carpeta de trabajo. Dentro se crea una subcarpeta con el nombre del origen |
| `RUTA_ODS_REGLAS_DEFAULT` | Archivo de reglas. Puede estar en cualquier ruta y tener cualquier nombre |
| `ANIO_DEFAULT`, `MES_DEFAULT` | Período; dan nombre al Excel y al `.ods` de auditoría |
| `MAX_CARPETAS_DEFAULT` | Límite de carpetas por corrida. `0` = sin límite |
| `MAX_COSTO_USD_DEFAULT` | Presupuesto por corrida (nube). `0` = sin límite |

### Proveedor de IA

| Variable | Significado |
|---|---|
| `proveedor_ia` | `"local"` o `"anthropic"` |
| `anthropic_api_key`, `modelo_principal` | Credencial y modelo de la nube |
| `modelo_local`, `url_base_local`, `timeout_local_s` | Modelo, dirección y tiempo máximo de espera del servidor local |
| `hilos_ia_local` | Peticiones simultáneas al servidor local. Debe coincidir con su `--parallel` |
| `local_modo_pdf` | Cómo se envían los PDF al servidor local (tabla siguiente) |
| `local_pdf_dpi`, `local_pdf_min_chars` | Resolución del render y mínimo de caracteres para considerar que una página tiene texto |
| `local_vision_tokens` | Tokens estimados por imagen (solo para estimar el contexto) |
| `local_thinking`, `local_escalado_thinking` | Razonamiento del modelo local (`off`, `low`, `high`, `xhigh`) y si reintenta en `high` cuando la fiabilidad es baja |
| `local_limpiar_render` | Borrar las imágenes renderizadas al terminar cada expediente |

| `local_modo_pdf` | Qué se envía |
|---|---|
| `auto` | Texto de cada página; imagen solo de las páginas sin texto (si el PDF es mixto o escaneado, imagen de todas) |
| `completo` | Texto + imagen de todas las páginas |
| `texto` | Solo texto; falla si alguna página no tiene |
| `imagen` | Solo imágenes |

### Costos y razonamiento (nube)

| Variable | Significado |
|---|---|
| `tarifa_in_base`, `tarifa_out_base` | USD por millón de tokens de entrada y salida |
| `tarifa_in_sobre_100k_mult`, `umbral_cli_tarifa_x5` | Recargo cuando una llamada supera 100 mil tokens |
| `descuento_batch_mult`, `descuento_cache_read_mult`, `cache_write_mult` | Descuento de batch y precios del caché de instrucciones |
| `max_pags_thinking_low` | Hasta cuántas páginas se clasifica con esfuerzo `low` (más páginas: `medium`) |
| `fiabilidad_escalado_high` | Bajo esta fiabilidad se repite la clasificación con esfuerzo `high` |
| `max_tokens_salida_clasif`, `max_tokens_salida_reqs`, `max_tokens_salida_segmentador` | Tope de respuesta de cada tipo de llamada |
| `max_batch_requests` | Máximo de peticiones por oleada de batch. `0` = sin límite |

### Preparación de archivos

| Variable | Significado |
|---|---|
| `gs_trigger_min_mb`, `gs_density_min_mb`, `gs_density_mb_per_page` | Cuándo comprimir: PDF ≥ 5 MB, o ≥ 2 MB con ≥ 1 MB por página |
| `gs_second_pass_mb`, `gs_third_pass_mb`, `gs_min_ahorro_ratio` | Pasadas adicionales de compresión y ahorro mínimo para aceptarlas |
| `split_tok_max`, `split_pages_max`, `split_mb_max` | Cuándo dividir un PDF: más de 85 mil tokens, 44 páginas o 28 MB |
| `tokens_sistema_est` | Tokens que se reservan para las instrucciones al estimar |

### Concurrencia y limpieza

| Variable | Significado |
|---|---|
| `hilos_preliminar` | Procesos de la fase preliminar (trabajo de CPU) |
| `hilos_ia` | Peticiones simultáneas a la nube. En local manda `hilos_ia_local` |
| `progress_cada_archivos` | Progreso de la preliminar: `0` solo por carpeta; `30` además cada 30 archivos |
| `max_reintentos`, `espera_base` | Reintentos ante fallos transitorios y espera inicial (se duplica en cada intento) |
| `limpiar_temp_segmentos` | Borrar los PDF temporales de segmentos al verificarlos |
| `limpiar_staging_al_completar` | Reservado; el staging se conserva |

Las rutas internas (`ruta_staging`, `ruta_salida_json`, `ruta_salida_excel`, `ruta_logs`, …) se calculan solas a partir de la carpeta de trabajo; solo hay que tocarlas para apuntar alguna a otro lugar.

---

## 4. Reglas: `reglas.ods`

Es el catálogo que define qué tipos de documento existen y qué se le pregunta a cada uno. Es la fuente de verdad: el programa no renumera, no renombra ni corrige nada en silencio. Si el archivo tiene un error, se detiene y lo reporta.

Se lee la hoja **`Hoja 1`** con estas columnas:

| Columna | Contenido |
|---|---|
| `id documento` | Número entero positivo del tipo. Va en el nombre de los JSON (`<id>_<tipo>.json`) |
| `tipo de documento` | Nombre corto del tipo, por ejemplo `contrato_laboral`. Da nombre a las columnas del Excel |
| `descripcion tipo de documento` | Cómo reconocerlo. Es lo que lee la IA para clasificar |
| `id_requisito` | Nombre de la columna del dato a extraer, por ejemplo `contrato_laboral_fecha`. Único en todo el archivo |
| `descripcion requisito` | Qué debe buscar la IA |
| `output` | Formato de la respuesta (tabla siguiente) |
| `obligatorio` *(opcional)* | `SI` / `NO`: si su ausencia cuenta como documento faltante |
| `grupo_exclusion` *(opcional)* | Tipos alternativos: basta con que exista uno del grupo |

Un tipo con varios requisitos ocupa varias filas con el mismo `id documento` y `tipo de documento`. Un tipo sin requisitos deja vacías las tres últimas columnas obligatorias.

| `output` | La respuesta debe ser |
|---|---|
| `SI/NO` | `SI` o `NO` |
| `SI/NO/SIN_DATOS` | Uno de los tres |
| `CC/PPT` | `CC` o `PPT` |
| `BACHILLERATO/OTRO` | `BACHILLERATO` u `OTRO` |
| `formato:aaaammdd` | Ocho dígitos, por ejemplo `20260907` |
| `formato:ddmmyyyy` | `dd-mm-aaaa` |
| `formato:dd/mm/yyyy` | `d/m/aaaa` |
| `string`, `texto` | Texto libre |
| `entero` | Número entero (con «sin espacios» o «sin puntos»: solo dígitos, como texto) |
| `booleano` | Verdadero o falso |

Tres tipos tienen un papel especial y deben existir con ese nombre: **`compilado`** (un PDF con varios documentos pegados; se segmenta y cada parte se evalúa por separado), **`otros`** (lo que no encaja en ningún tipo) y **`checklist_documentos`** (la lista de chequeo del expediente).

Validar antes de cada corrida:

```bash
python main.py validar-reglas          # resumen
python main.py validar-reglas --full   # leyenda completa columna por columna
```

Devuelve `"valido": true` con el conteo de documentos y requisitos, o la lista de errores con fila y columna.

> Cambiar las reglas no reprocesa lo ya evaluado. Para volver a evaluar con reglas nuevas se usa `sync --modo todos`.

---

## 5. Paso 1 — Preliminar

```bash
python main.py preliminar
python main.py preliminar --solo-carpeta "/ruta/al/expediente"   # una sola carpeta
python main.py preliminar --no-ods                                # sin checklists .ods
```

No usa IA. Recorre el origen y prepara una copia de trabajo (staging):

1. **Descubre los expedientes.** Una carpeta es un expediente si su nombre empieza por el número de documento: `1000034334 MERCHAN JARAMILLO JEILY` (cédula) o con prefijo `PPT`/`CE`/`TI`/`PAS`. De la ruta salen asesor, cliente y lote. A cada expediente se le asigna una clave única, `<id>__<ASESOR>__<CLIENTE>__<hash>`, que no choca aunque una cédula aparezca en dos carpetas.
2. **Identifica cada archivo por su contenido**, no por su extensión.
3. **Sanea:** repara cabeceras, convierte HEIC a JPG y Office a PDF, y desbloquea PDFs con contraseña (prueba vacía, el número de documento y los dígitos del nombre).
4. **Comprime** con Ghostscript los PDF pesados.
5. **Divide** los PDF muy grandes en tres partes solapadas —primera mitad, segunda mitad y un «puente» sobre el corte— para que ningún documento quede partido.
6. **Escribe el inventario** `preliminar_inventario.json`, con las «unidades» que se enviarán a la IA.

Estado de cada archivo en el inventario:

| Estado | Significado |
|---|---|
| `LISTO` | Preparado para la IA |
| `OMITIDO_SISTEMA` | Archivo del sistema (`Thumbs.db`, `.DS_Store`, …) |
| `ARCHIVO_VACIO` | 0 bytes |
| `FORMATO_NO_SOPORTADO` | Tipo de archivo que no se puede procesar |
| `CIFRADO_IRRECUPERABLE` | PDF con contraseña que no se pudo abrir |
| `CORRUPTO_IRRECUPERABLE` | Archivo dañado |

Los que no quedan `LISTO` aparecen en los checklists humanos para revisión manual.

El inventario es obligatorio para auditar. Si se agregan o cambian archivos en el origen, se vuelve a correr `preliminar`: los archivos que no cambiaron conservan su resultado.

---

## 6. Paso 2 — Auditar con IA

### 6.1 Qué se le pide a la IA

Cada unidad pasa por **dos pasos**:

- **Paso 1 — Clasificación.** Qué tipo de documento es, si el número de identidad coincide con el de la persona (`SI` / `NO` / `SIN_DATOS`), si el nombre coincide (`SI` / `NO`), qué tan segura está (fiabilidad de 0 a 1) y la evidencia: página y texto literal donde lo vio.
- **Paso 2 — Requisitos.** Solo si el tipo detectado tiene requisitos en las reglas: se extraen esos datos con el formato pedido.

Si el Paso 1 dice `compilado`, hay una **segunda pasada**: la IA indica los rangos de páginas de cada documento, el PDF se corta en segmentos temporales y cada segmento pasa por sus dos pasos. En la clasificación de un segmento solo se admite el tipo sugerido u `otros`.

### 6.2 Modo síncrono (local o nube)

```bash
python main.py sync                      # igual que --modo pendientes
python main.py sync --modo reintentar    # solo carpetas PARCIAL
python main.py sync --modo todos         # todas, incluso las COMPLETADO
python main.py sync --solo-carpeta "/ruta/al/expediente"
```

Procesa una carpeta tras otra y, dentro de cada una, varias unidades a la vez. Se puede interrumpir con `Ctrl+C` y relanzar: continúa donde quedó.

Corrida larga desligada de la terminal:

```bash
setsid nohup python main.py sync --modo pendientes > ../noche_local.log 2>&1 &
tail -f ../noche_local.log
```

### 6.3 Modo batch (solo nube, mitad de precio)

Las peticiones se envían en bloque y se recogen cuando Anthropic termina (minutos u horas). Va por **oleadas**:

| Oleada | Contenido |
|---|---|
| `oleada1_paso1` | Paso 1 de todas las unidades pendientes |
| `oleada2_reqs_y_seg` | Paso 2 de las unidades + segmentación de los compilados |
| `oleada3_segmentos` | Paso 1 y Paso 2 de cada segmento |

```bash
python main.py batch-enviar --dry-run     # cuántas peticiones y costo estimado, sin enviar
python main.py batch-enviar
python main.py batch-recoger --esperar    # espera, descarga y aplica los resultados
# repetir enviar + recoger hasta que batch-enviar responda "oleada": "completo"
```

`oleada3_segmentos` suele necesitar dos vueltas (Paso 1 y luego Paso 2 de los segmentos). El batch respeta `max_carpetas`, `max_batch_requests` y `max_costo_usd`.

### 6.4 Qué garantiza la calidad de cada respuesta

Estas comprobaciones son las mismas en local, nube síncrona y batch:

1. **Respuesta con forma fija.** La IA debe responder un JSON con exactamente los campos y valores del esquema construido desde las reglas.
2. **Validación contra el esquema completo.** Cada respuesta se revisa del lado del programa, incluidos los formatos (por ejemplo, que una fecha tenga ocho dígitos).
3. **Una corrección.** Si la respuesta no cumple, se repite la petición una sola vez indicándole a la IA el error exacto. Si vuelve a fallar, la unidad queda pendiente. En batch no hay segunda petición inmediata: la unidad se reenvía en la oleada siguiente.
4. **Respuestas cortadas o rechazadas.** Una respuesta truncada por longitud se reintenta; una negativa de la IA se registra como fallo sin insistir.
5. **Evidencia real.** Una clasificación solo cuenta si trae página dentro del rango, texto literal y `evidencia_real`. Se descarta si la evidencia es una lista, índice, casilla o tabla que solo *menciona* el documento. Algunos tipos están exentos de ciertas palabras porque forman parte del documento legítimo (`arl`: «cobertura» y «listado»; `pruebas_psicotecnicas`: «tabla» y «casilla»); se ajusta en `TERMINOS_EXENTOS_POR_TIPO` de `proceso/evidencia.py`. Queda guardada con `descartado_por_evidencia: true` y no llega al Excel.
6. **Escalado por fiabilidad** *(solo síncrono)*. Si la fiabilidad queda bajo `fiabilidad_escalado_high`, la clasificación se repite con más razonamiento y se conserva la mejor.
7. **Reintentos.** Los fallos transitorios (red, saturación, tiempo de espera) se reintentan con espera creciente.

---

## 7. Paso 3 — Consolidar

```bash
python main.py consolidar
```

No usa IA y se puede correr en cualquier momento, incluso con el lote a medias. Lee los JSON y produce `salida_excel/<ANIO>_<MES>_contratacion_automata.xlsx` con dos hojas.

**Hoja `contratados`** — una fila por expediente:

| Columnas | Contenido |
|---|---|
| `expediente_key`, `numero de identidad del contratado`, `tipo_id`, `nombre del contratado`, `asesor`, `cliente`, `lote_grupo`, `ruta_carpeta` | Datos del expediente |
| `<tipo>_existe` | `SI` / `NO`: hay un documento de ese tipo |
| `<tipo>_numeroid` | Verificación de identidad: `SI` / `NO` / `SIN_DATOS` |
| `<tipo>_nombre` | Verificación de nombre: `SI` / `NO` |
| `<id_requisito>` | El dato extraído, con el nombre exacto de `reglas.ods` |

**Hoja `leyenda`** — una fila por columna, con su origen (`base`, `sistema`, `reglas`), el tipo, el requisito y el formato validado.

Cuando hay varios documentos del mismo tipo se usa el mejor: identidad confirmada, luego nombre confirmado, luego mayor fiabilidad, luego más requisitos completos. No se cuentan los descartados por evidencia ni los duplicados de archivos divididos.

Además actualiza los checklists humanos y registra en `estado_lote.json` los documentos obligatorios faltantes de cada expediente.

---

## 8. Paso 4 — Hoja de auditoría BASE 1

```bash
python main.py auditoria
```

**Entrada:** el Excel consolidado. **Salida:** `salida_excel/<ANIO>-<MES>-AUDITORIA_automata.ods`, con una hoja `BASE 1` de las mismas 34 columnas que la planilla manual de auditoría. Hay que correr `consolidar` antes.

### Datos del contratado

| Columna | De dónde sale |
|---|---|
| `TIPO DOCUMENTO` | `tipo_id` (`PPT` se escribe `PT`) |
| `CEDULA` | Número de identidad |
| `NOMBRES` | Nombre del contratado |
| `CENTRO DE COSTO` | Cliente (nombre de la carpeta) |
| `CIUDAD` | `contrato_laboral_ciudad` |
| `FECHA DE INGRESO` | `contrato_laboral_fecha`, como mes/día/año |
| `FECHA DE ENTREGA` | Vacía: la llena quien audita |

### Columnas SI/NO y observaciones

Cada columna es `SI` si existe alguno de los tipos indicados. Si es `NO`, su nombre se escribe en la columna de observaciones que le corresponde; si no falta nada, la observación dice `OK`.

**Observaciones de contratación**

| Columna | Tipo(s) de `reglas.ods` | Se reporta como |
|---|---|---|
| `CONTRATO` | `contrato_laboral` | CONTRATO |
| `CEDULA` | `documento_id` | CEDULA |
| `FORMATO` | `formatos_para_la_contratacion` | FORMATO |
| `HV` | `hoja_de_vida` | HOJA DE VIDA |
| `REFERENCIA P` | `referencia_personal` | REFERENCIA PERSONAL |
| `REFERENCIA L` | `referencia_laboral` | REFERENCIA LABORAL |
| `ESTUDIOS` | `estudios` | ESTUDIOS |
| `EPS` | `eps_o_adres` | EPS |
| `AFP` | `prensiones` o `pension_y_cesantias` | PENSION |
| `AFC` | `cesantias` o `pension_y_cesantias` | CESANTIAS |
| `BANCO` | `cuenta_bancaria` | BANCO |
| `POLICIA` | `antecedente_policia` | POLICIA |
| `CONTRALORIA` | `antecedente_contraloria` | CONTRALORIA |
| `PROCURADURIA` | `antecedente_procuraduria` | PROCURADURIA |
| `MEDICO INGRESO` | `examen_medico_ingreso` | MEDICO INGRESO |
| `ARL` | `arl` | ARL |
| `CAJA DE COMPENSASION` | `ccf` | CAJA DE COMPENSACION |
| `MANUAL` * | `manual_de_funciones` | MANUAL |

**Observaciones de selección**

| Columna | Tipo(s) de `reglas.ods` | Se reporta como |
|---|---|---|
| `DATA CREDITO` * | `informe_datacredito` | DATA CREDITO |
| `VISITA DOMICILIARIA` * | `visita_domiciliaria` | VISITA |
| `BASES` * | `informe_bases` | BASES |
| `PRUEBAS` | `pruebas_psicotecnicas` | PRUEBA |
| `REFERENCIACION` | `verificacion_referencias` | REFERENCIACION |

**Observaciones de formación**

| Columna | Regla | Se reporta como |
|---|---|---|
| `CURSOS` | `SI` si están el curso de ética (`curso_etica`) y el de cultura (`curso_cultura` o `curso_otro`) | ETICA, CULTURA, o CURSOS si no hay ninguno |

\* **Documentos que solo se exigen a algunos clientes.** `DATA CREDITO`, `VISITA DOMICILIARIA` y `BASES` se exigen cuando el centro de costo contiene `TIGO`, `BANCO DE BOGOTA`, `CREDIMINUTO` o `MOVISTAR`; `MANUAL`, cuando contiene `BANCO DE BOGOTA`. Para los demás clientes la celda queda vacía y no cuenta como faltante (si el documento existe, se marca `SI`).

Un expediente sin ningún documento evaluado queda con `SIN EVALUAR` en las observaciones y las columnas SI/NO vacías, para no confundirlo con uno al que le falta todo.

### Cambiar el criterio

Todo el criterio está en tablas al principio de `salidas/auditoria_base1.py`:

- `VERIFICACIONES` — qué tipos alimentan cada columna, con qué nombre se reporta el faltante y en cuál observación.
- `CURSOS_REQUERIDOS` — qué cursos se exigen.
- `CLIENTES_ESTUDIO_SEGURIDAD` y `CLIENTES_MANUAL_FUNCIONES` — a qué clientes se les exigen los documentos condicionales.

---

## 9. Estados y reanudación

Cada carpeta tiene uno de cuatro estados, guardado en `estado_lote.json`:

| Estado | Significado |
|---|---|
| `PENDIENTE` | Aún no se procesa |
| `EN_PROCESO` | Procesándose ahora. Si la corrida se cae, pasa a `PARCIAL` al relanzar |
| `PARCIAL` | Alguna unidad o segmento falló o quedó pendiente |
| `COMPLETADO` | Todas las unidades y segmentos terminaron bien |

Qué procesa cada modo de `sync`:

| Estado | `pendientes` | `reintentar` | `todos` |
|---|:-:|:-:|:-:|
| `PENDIENTE` | ✔ | – | ✔ |
| `EN_PROCESO` | – | – | ✔ |
| `PARCIAL` | ✔ | ✔ | ✔ |
| `COMPLETADO` | – | – | ✔ |

Dentro de una carpeta solo se procesan las unidades que faltan. Una unidad se da por hecha si está marcada como correcta y el archivo no cambió desde entonces (se compara su huella). En los compilados se retoman solo los segmentos pendientes, sin volver a segmentar.

```bash
python main.py estados     # imprime esta tabla en JSON
```

Los nombres de estado de versiones anteriores se leen sin problema: `FALLIDO` equivale a `PARCIAL`, `APROBADO` a `COMPLETADO`.

---

## 10. Archivos que produce

Todo queda en `<ruta_base_work>/<nombre de la carpeta origen>/`:

```
work_automata_v2/
├── reglas.ods                               reglas (o donde apunte RUTA_ODS_REGLAS_DEFAULT)
└── ARCHIVO_2026-09/
    ├── preliminar_inventario.json           inventario de expedientes y unidades
    ├── staging_preparados/                  copias saneadas, comprimidas y divididas
    ├── temp_segmentos/                      PDF temporales de segmentos (se borran solos)
    ├── temp_render/                         imágenes de páginas para la IA local (se borran solas)
    ├── batch_state.json                     batch en curso (nube)
    ├── costos_reconciliation.json           costo estimado y real del último batch
    ├── salida_json/
    │   ├── estado_lote.json                 estado de todas las carpetas
    │   ├── checklist_humano_expedientes.ods una fila por expediente: estado y detalle
    │   └── <expediente_key>/
    │       ├── 0_ecumenico.json             ficha del expediente
    │       ├── _estado_carpeta.json         estado de cada unidad y segmento
    │       ├── <id>_<tipo>.json             un resultado por documento (_1, _2… si se repite el tipo)
    │       └── checklist_humano.ods         documentos del expediente: está / evaluado / error
    ├── salida_excel/
    │   ├── 2026_09_contratacion_automata.xlsx    consolidado
    │   └── 2026-09-AUDITORIA_automata.ods        hoja BASE 1
    └── logs/
        ├── ejecucion.log                    todo
        └── errores.log                      solo avisos y errores
```

Un JSON de resultado contiene la respuesta del Paso 1 (`id_documento`, `tipo_documento`, `verificacion_identidad`, `verificacion_nombre`, `razon_clasificacion`, `fiabilidad`, `pagina_evidencia`, `texto_identificador`, `evidencia_real`), los requisitos del Paso 2 con su `id_requisito` como clave, el resultado del control de evidencia (`descartado_por_evidencia`, `evidencia_validacion_motivo`), si hubo que corregir la respuesta (`ia_validacion`) y la trazabilidad (`ruta`, `ruta_original`, `expediente_key`, `unidad_id`, rangos de páginas, `es_segmento`, `costo_usd`).

Los JSON, Excel, `.ods` y estados de versiones anteriores se siguen leyendo tal cual.

---

## 11. Logs

La consola muestra el avance; `logs/ejecucion.log` guarda además el detalle de cada llamada y `logs/errores.log` solo avisos y errores.

```
01:00:17 | INFO    | [LOTE] proveedor=local modelo=qwen4-35b-a3b-ud-q6_k_xl modo=pendientes | carpetas=120/817 hilos_ia=2 presupuesto=sin límite
01:00:17 | INFO    | [EXPEDIENTE 1/120] OTALORA RODRIGUEZ MONICA | 1000805120__MILENA_BEJARANO__NEWELL_BRANDS__9554a3a7 | unidades=5 (ok_prev=0, pendientes=5)
01:00:19 | INFO    |   [OK] 15 PRUEBAS PSICOTECNICAS.pdf -> pruebas_psicotecnicas | fiab=0.95 thinking=off 2.2s
01:00:45 | INFO    |   [COMPILADO] 1000805120OTALORA.pdf -> 18 segmentos: checklist_documentos(p1-1), hoja_de_vida(p11-12), …
01:00:49 | INFO    |   [OK] 1000805120OTALORA.pdf [p11-12] -> hoja_de_vida | fiab=0.98 thinking=off 4.4s
01:01:22 | INFO    |   [COMPLETADO] OTALORA RODRIGUEZ MONICA | 1000805120__… -> 5/5 unidades OK, 0 fallidos, costo=0.000000 | 1m05s
01:01:22 | INFO    | [AVANCE] 1/120 carpetas (1 completadas, 0 parciales) | transcurrido 1m05s | restante ~2h09m | costo 0.0000 USD
```

| Etiqueta | Significado |
|---|---|
| `[PRELIMINAR]` | Avance de la fase preliminar por carpeta (y por archivo, según `progress_cada_archivos`) |
| `[IA_LOCAL]` | Estado del servidor local al iniciar |
| `[LOTE]` | Encabezado de la corrida: proveedor, modelo, modo, carpetas, hilos y presupuesto |
| `[EXPEDIENTE n/N]` | Inicio de una carpeta y cuántas unidades le faltan |
| `[OK]` | Documento evaluado: archivo → tipo, fiabilidad, razonamiento y tiempo |
| `[DESCARTADO]` | Clasificación sin evidencia válida, con el motivo |
| `[COMPILADO]` | Segmentos encontrados en un compilado |
| `[ESCALADO->HIGH]`, `[ESCALADO_RESUMEN]` | Clasificaciones repetidas con más razonamiento |
| `[CORRECCION]` | Respuesta que no cumplía el esquema y se pidió corregir |
| `[RETRY]` | Reintento por fallo transitorio, con el motivo y la espera |
| `[FALLO]` | Unidad o segmento que quedó pendiente, con el error |
| `[COMPLETADO]` / `[PARCIAL]` | Cierre de la carpeta |
| `[AVANCE]` | Carpetas hechas, tiempo transcurrido, tiempo restante estimado y costo |
| `[RESUMEN]` | Cierre de la preliminar o de la corrida |
| `[BATCH …]` | Envío y recogida de oleadas |
| `[ALERTA_COSTO_5X]` | Una llamada superó 100 mil tokens (tarifa ×5 en la nube) |
| `[CONSOLIDAR]`, `[AUDITORIA]` | Archivo generado y totales |

Consultas útiles:

```bash
grep -c "\[COMPLETADO\]" ../noche_local.log     # carpetas terminadas
grep "\[AVANCE\]" ../noche_local.log | tail -1   # avance y tiempo restante
grep "\[FALLO\]" logs/errores.log | tail         # últimos fallos
```

---

## 12. Organización del código

```
automata_v2/
├── main.py                    comandos (CLI)
├── config.py                  configuración real (ignorada por Git)
├── config.example.py          plantilla de configuración
├── nucleo/
│   ├── estado.py              estados de carpeta, estado_lote.json y _estado_carpeta.json
│   ├── persistencia.py        lectura tolerante y escritura atómica de JSON
│   ├── reintentos.py          errores de la IA y reintentos con espera creciente
│   └── registro.py            logs
├── reglas/
│   ├── reglas_canon.py        lectura y validación de reglas.ods; columnas y leyenda del Excel
│   ├── catalogo.py            catálogo en memoria y esquemas JSON de cada paso
│   └── prompts.py             instrucciones que recibe la IA
├── preparacion/
│   └── preliminar.py          descubrimiento, saneo, compresión, división e inventario
├── ia/
│   ├── base.py                flujo común: validación, corrección, reintentos y escalado
│   ├── cliente_anthropic.py   nube (Claude Haiku 5.5): llamadas, costos y batch
│   ├── cliente_local.py       servidor local (Strata/Qwen4)
│   ├── documento_local.py     PDF/imagen → texto e imágenes para el servidor local
│   └── fabrica.py             elige el cliente según proveedor_ia
├── proceso/
│   ├── pasos.py               los dos pasos por documento (compartidos por sync y batch)
│   ├── evidencia.py           control de evidencia y guardado de los JSON
│   ├── segmentos.py           PDF temporales de los segmentos de un compilado
│   ├── split.py               reconciliación de archivos divididos en 3 partes
│   ├── lote_sync.py           modo síncrono
│   └── lote_batch.py          modo batch por oleadas
├── salidas/
│   ├── consolidar.py          Excel consolidado
│   ├── auditoria_base1.py     hoja BASE 1
│   └── humano_ods.py          checklists humanos .ods
└── tests/                     pruebas (no llaman a la IA)
```

Pruebas, desde la carpeta que contiene a `automata_v2`:

```bash
python -m pytest -q automata_v2/tests
```

---

## 13. Problemas frecuentes

| Síntoma | Causa y solución |
|---|---|
| `No existe .../preliminar_inventario.json` | Falta correr `python main.py preliminar` |
| `No existe ..._contratacion_automata.xlsx` al correr `auditoria` | Falta correr `python main.py consolidar` |
| `"valido": false` en `validar-reglas` o al consolidar | Error en `reglas.ods`; el mensaje indica fila y columna |
| `El servidor local no tiene visión habilitada` | Relanzar Strata con `--vision gpu` y verificar `/v1/status` |
| Muchos `[RETRY] ... ConnectionError` | El servidor local está caído o saturado. Verificar que `hilos_ia_local` coincida con su `--parallel` y que nada más lo esté usando |
| `Message Batches no existe en el proveedor local` | Los comandos `batch-*` son solo de la nube; usar `sync` |
| `Falta anthropic_api_key` | Completar la clave en `config.py` o usar `proveedor_ia = "local"` |
| Carpetas que siguen en `PARCIAL` | Ver el motivo en `checklist_humano_expedientes.ods` o `errores.log` y correr `sync --modo reintentar` |
| Un documento existe pero sale `NO` en el Excel | Revisar su JSON: `descartado_por_evidencia` (evidencia inválida) o se clasificó como otro tipo |
| El Excel o la hoja BASE 1 no reflejan lo último procesado | Volver a correr `consolidar` y luego `auditoria` |
| Detener una corrida | `Ctrl+C`, o `pkill -f "main.py sync"` si está desligada. Es seguro: se retoma con el mismo comando |
