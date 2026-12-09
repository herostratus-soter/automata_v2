'''Checklists humanos simples en .ods para automata_v2.'''

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pandas as pd

from automata_v2.catalogo import leer_catalogo_estructurado
from automata_v2.config import ConfigSistema
from automata_v2.estado import EstadoCarpeta, EstadoLote, normalizar_estado_carpeta


_HUMAN_ODS_LOCK = threading.RLock()

DOC_COLS = ['documento', 'archivo', 'está', 'evaluado_correctamente', 'error']
FOLDER_COLS = ['expediente_key', 'persona', 'estado', 'detalle']


def _join(vals: list[str]) -> str:
    return ', '.join(str(v) for v in vals if v)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _write_ods(
    rows: list[dict[str, str]],
    dest: Path,
    columns: list[str],
    sheet_name: str = 'Checklist',
) -> Path:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    df = pd.DataFrame(rows, columns=columns).astype(str)
    tmp = dest.with_name(f'.{dest.stem}.tmp.{os.getpid()}.{threading.get_ident()}.ods')

    with _HUMAN_ODS_LOCK:
        with pd.ExcelWriter(tmp, engine='odf') as writer:
            df.to_excel(writer, sheet_name=sheet_name, index=False)
        os.replace(tmp, dest)

    return dest


def _map_originales(exp: dict[str, Any]) -> dict[str, str]:
    return {
        str(a.get('archivo_orig_id', '')): str(a.get('nombre_original', ''))
        for a in exp.get('archivos_originales', [])
        if a.get('archivo_orig_id')
    }


def _human_rows_for_folder(
    exp: dict[str, Any],
    estado_carpeta: EstadoCarpeta,
    catalogo: dict[int, dict[str, Any]],
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    seen_docs: set[str] = set()
    orig_map = _map_originales(exp)

    unidad_names = {
        str(u.get('unidad_id', '')): str(u.get('nombre_original', ''))
        for u in exp.get('unidades_ia', [])
        if u.get('unidad_id')
    }

    def add(doc: str, archivo: str, presente: bool, correcto: bool, error: str) -> None:
        doc = str(doc or '').strip() or 'archivo_no_clasificado'
        archivo = str(archivo or '').strip()
        rows.append(
            {
                'documento': doc,
                'archivo': archivo,
                'está': 'SI' if presente else 'NO',
                'evaluado_correctamente': 'SI' if correcto else 'NO',
                'error': str(error or ''),
            }
        )
        seen_docs.add(doc)

    for arch in exp.get('archivos_originales', []):
        estado = str(arch.get('estado_preliminar') or '')
        if estado in ('LISTO', 'OMITIDO_SISTEMA'):
            continue
        add(
            estado or 'ARCHIVO',
            str(arch.get('nombre_original') or ''),
            True,
            False,
            str(arch.get('error_preliminar') or ''),
        )

    for uid, uinfo in estado_carpeta.datos.get('unidades', {}).items():
        doc = str(uinfo.get('tipo_documento') or '')
        archivo = str(
            orig_map.get(str(uinfo.get('archivo_orig_id', '')), '')
            or unidad_names.get(str(uid), '')
        )
        segs = uinfo.get('segmentos', {})

        parent_correct = bool(uinfo.get('ok'))
        parent_error = str(uinfo.get('error') or '')

        if doc == 'compilado' and not uinfo.get('segmentacion_ok'):
            parent_correct = False
            parent_error = str(uinfo.get('segmentacion_error') or 'segmentación pendiente')

        if doc == 'compilado' and segs:
            seg_errors: list[str] = []
            seg_correct_all = bool(uinfo.get('segmentacion_ok'))

            for sid, seg in sorted(segs.items()):
                seg_doc = str(seg.get('tipo_efectivo') or seg.get('tipo_sugerido') or doc)
                seg_arch = f'{archivo} [{sid}]'
                seg_correct = bool(seg.get('ok'))
                seg_error = str(seg.get('error') or ('Pendiente' if not seg_correct else ''))

                add(
                    seg_doc,
                    seg_arch,
                    bool(seg.get('json_rel')),
                    seg_correct,
                    seg_error,
                )

                if not seg_correct:
                    seg_correct_all = False
                    if seg_error:
                        seg_errors.append(f'{sid}: {seg_error}')

            parent_correct = parent_correct and seg_correct_all
            if seg_errors:
                parent_error = '; '.join(seg_errors)

        if not parent_error and not parent_correct:
            parent_error = 'Pendiente'

        add(
            doc,
            archivo,
            bool(uinfo.get('json_rel')),
            parent_correct,
            parent_error,
        )

    for info in catalogo.values():
        doc = str(info.get('documento', '')).strip()
        if doc and doc not in seen_docs:
            add(doc, '', False, False, '')

    rows.sort(key=lambda r: (r['documento'], r['archivo'], r['está']))
    return rows


def _folder_status(
    key: str,
    estado_carpeta: EstadoCarpeta,
    estado_lote: EstadoLote,
    catalogo: dict[int, dict[str, Any]],
) -> tuple[str, str]:
    ok, fail, seg_pend, total = estado_carpeta.resumen()
    lote = estado_lote.datos.get(key, {})
    consolid = lote.get('consolidacion', {})
    faltantes = [str(x) for x in (consolid.get('docs_faltantes_obligatorios') or []) if x]
    estado_canon = normalizar_estado_carpeta(lote.get('estado', 'PENDIENTE'), lote)

    bits: list[str] = [f'estado={estado_canon}']

    if lote.get('error'):
        bits.append(str(lote.get('error')))
    if fail:
        bits.append(f'unidades_no_ok={fail}')
    if seg_pend:
        bits.append(f'segmentos_pendientes={seg_pend}')
    if lote.get('archivos_fallidos'):
        bits.append('archivos_fallidos=' + str(lote.get('archivos_fallidos')))

    for f in lote.get('detalle_fallos') or []:
        bits.append(str(f.get('archivo', '')) + ': ' + str(f.get('error', '')))

    if faltantes:
        bits.append('docs_faltantes_obligatorios=' + _join(faltantes))

    for err in consolid.get('errores_json') or []:
        bits.append(str(err.get('archivo', '')) + ': ' + str(err.get('error', '')))

    return (estado_canon, _join(bits))


def generar_checklist_humano_carpeta(
    cfg: ConfigSistema,
    expediente_key: str,
    catalogo: dict[int, dict[str, Any]] | None = None,
    exp: dict[str, Any] | None = None,
) -> Path:
    cfg.asegurar_directorios()

    carpeta = cfg.ruta_salida_json / expediente_key
    carpeta.mkdir(parents=True, exist_ok=True)

    catalogo = catalogo or leer_catalogo_estructurado(cfg.ruta_ods_reglas)
    exp = exp or _read_json(carpeta / '0_ecumenico.json')

    estado_carpeta = EstadoCarpeta(carpeta)
    rows = _human_rows_for_folder(exp, estado_carpeta, catalogo)

    dest = carpeta / 'checklist_humano.ods'
    return _write_ods(rows, dest, DOC_COLS)


def generar_checklist_humano_lote(
    cfg: ConfigSistema,
    inventario: dict[str, Any] | None = None,
    estado_lote: EstadoLote | None = None,
    escribir_carpeta: bool = True,
) -> Path:
    cfg.asegurar_directorios()

    inventario = inventario or _read_json(cfg.ruta_inventario_json)
    estado_lote = estado_lote or EstadoLote(cfg.ruta_salida_json)
    catalogo = leer_catalogo_estructurado(cfg.ruta_ods_reglas)

    expedientes = inventario.get('expedientes', {}) if isinstance(inventario, dict) else {}
    keys = set(expedientes)

    if cfg.ruta_salida_json and cfg.ruta_salida_json.exists():
        keys.update(p.name for p in cfg.ruta_salida_json.iterdir() if p.is_dir())

    rows: list[dict[str, str]] = []

    for key in sorted(keys):
        exp = expedientes.get(key, {})
        exp_from_json = _read_json(cfg.ruta_salida_json / key / '0_ecumenico.json')
        exp_combined = exp or exp_from_json

        if escribir_carpeta:
            generar_checklist_humano_carpeta(cfg, key, catalogo, exp_combined)

        carpeta = cfg.ruta_salida_json / key
        estado_carpeta = EstadoCarpeta(carpeta)
        persona = str(
            exp_combined.get('nombre_sujeto')
            or exp_combined.get('nombre_del_contratado')
            or exp_combined.get('carpeta_nombre_original')
            or key
        )

        estado, detalle = _folder_status(
            key,
            estado_carpeta,
            estado_lote,
            catalogo,
        )

        rows.append(
            {
                'expediente_key': str(key),
                'persona': persona,
                'estado': estado,
                'detalle': detalle,
            }
        )

    dest = cfg.ruta_salida_json / 'checklist_humano_expedientes.ods'
    return _write_ods(rows, dest, FOLDER_COLS)
