"""PDFs temporales de los segmentos de un compilado (segunda pasada)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pypdf

from automata_v2.config import ConfigSistema
from automata_v2.reglas.catalogo import id_por_tipo


def crear_plan_y_pdfs_segmentos(
    ruta_pdf_staging: Path,
    segmentos_ia: list[dict[str, Any]],
    unidad: dict[str, Any],
    dir_temp_seg_exp: Path,
    catalogo_path: Path,
) -> list[dict[str, Any]]:
    """Valida rangos del segmentador (1-indexados <= N) y genera trozos PDF temporales."""
    if not segmentos_ia:
        raise ValueError("El segmentador devolvió 0 segmentos para un documento marcado como compilado")

    reader = pypdf.PdfReader(str(ruta_pdf_staging), strict=False)
    total_local = len(reader.pages)
    if total_local <= 0:
        raise ValueError("El compilado no contiene páginas legibles")

    dir_temp_seg_exp.mkdir(parents=True, exist_ok=True)
    g_base = int(unidad.get("rango_global_inicio", 1))
    plan: list[dict[str, Any]] = []

    for idx, seg in enumerate(segmentos_ia, start=1):
        p_ini = int(seg["pagina_inicio"])
        p_fin = int(seg["pagina_fin"])
        if p_ini < 1 or p_fin < p_ini or p_fin > total_local:
            raise ValueError(
                f"Segmento fuera de rango ({p_ini}-{p_fin}) en PDF de {total_local} páginas"
            )
        tipo_seg = str(seg["tipo_documento"]).strip()
        id_seg = id_por_tipo(catalogo_path, tipo_seg)
        g_ini = g_base + p_ini - 1
        g_fin = g_base + p_fin - 1

        writer = pypdf.PdfWriter()
        for p in range(p_ini - 1, p_fin):
            writer.add_page(reader.pages[p])

        seg_id = f"{unidad['unidad_id']}__seg{idx:03d}_p{g_ini}-{g_fin}"
        ruta_seg = dir_temp_seg_exp / f"{seg_id}.pdf"
        with open(ruta_seg, "wb") as f:
            writer.write(f)

        plan.append({
            "segmento_id": seg_id,
            "pagina_inicio": p_ini,
            "pagina_fin": p_fin,
            "rango_global_inicio": g_ini,
            "rango_global_fin": g_fin,
            "id_documento": id_seg,
            "tipo_documento": tipo_seg,
            "ruta_temp": str(ruta_seg),
        })
    return plan


def asegurar_pdf_segmento(
    unidad: dict[str, Any],
    seg_info: dict[str, Any],
    cfg: ConfigSistema,
) -> Path:
    """Reconstruye el trozo PDF temporal bajo RUTA_TEMP_SEGMENTOS si un reintento no lo encuentra en disco."""
    ruta_staging = cfg.ruta_staging / unidad["ruta_staging_rel"]
    dir_temp = cfg.ruta_temp_segmentos / unidad["unidad_id"]
    dir_temp.mkdir(parents=True, exist_ok=True)
    ruta_seg = dir_temp / f"{seg_info['segmento_id']}.pdf"
    if ruta_seg.exists() and ruta_seg.stat().st_size > 0:
        return ruta_seg

    reader = pypdf.PdfReader(str(ruta_staging), strict=False)
    p_ini = int(seg_info["pagina_inicio_local"])
    p_fin = int(seg_info["pagina_fin_local"])
    writer = pypdf.PdfWriter()
    for p in range(p_ini - 1, p_fin):
        writer.add_page(reader.pages[p])
    with open(ruta_seg, "wb") as f:
        writer.write(f)
    return ruta_seg
