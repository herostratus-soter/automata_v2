"""Reconciliación de archivos divididos en 3 partes solapadas (mitad_1, mitad_2, puente)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from automata_v2.nucleo.persistencia import escritura_atomica_json, leer_json


def _overlap_ratio(a1: int, a2: int, b1: int, b2: int) -> float:
    inter = max(0, min(a2, b2) - max(a1, b1) + 1)
    if inter <= 0:
        return 0.0
    menor = max(1, min(a2 - a1 + 1, b2 - b1 + 1))
    return inter / menor


def reconciliar_subpartes_split(carpeta_salida: Path) -> dict[str, int]:
    """Resuelve duplicados y fragmentos cortados en el borde entre mitad_1, mitad_2 y puente.

    Reglas:
      1. Si un documento/segmento de mitad_1 termina justo en `cut` (g_fin == cut) o uno de
         mitad_2 inicia justo en `cut + 1` (g_ini == cut + 1), y un resultado proveniente del
         bloque `puente` cruza estrictamente el corte (`g_ini <= cut < g_fin`), el fragmento
         truncado del borde se marca `descartado_por_puente = True`.
      2. Si quedan duplicados interiores (solapamiento global >= 0.60 y mismo tipo_documento),
         se conserva el mejor y los redundantes se marcan `duplicado_split_de = <archivo>`.
    """
    carpeta = Path(carpeta_salida)
    if not carpeta.exists():
        return {"descartados_puente": 0, "duplicados_split": 0}

    registros: list[tuple[Path, dict[str, Any]]] = []
    for jp in sorted(carpeta.glob("*.json")):
        if jp.name.startswith(("0_", "_")):
            continue
        data = leer_json(jp)
        if data and data.get("rol_split", "completo") != "completo":
            registros.append((jp, data))

    grupos: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    for jp, data in registros:
        gid = data.get("split_grupo_id")
        if gid:
            grupos.setdefault(gid, []).append((jp, data))

    descartados_puente = 0
    duplicados_split = 0

    for gid, items in grupos.items():
        puentes = [
            (jp, d) for jp, d in items
            if str(d.get("rol_split", "")).startswith("puente") and d.get("tipo_documento") != "compilado"
        ]
        laterales = [
            (jp, d) for jp, d in items
            if not str(d.get("rol_split", "")).startswith("puente") and d.get("tipo_documento") != "compilado"
        ]

        # 1. Descartar fragmentos truncados en el corte cubiertos por el bloque puente
        for jp, d in laterales:
            if d.get("descartado_por_puente"):
                continue
            cut = d.get("punto_corte_siguiente")
            g_ini = int(d.get("rango_global_inicio", 0))
            g_fin = int(d.get("rango_global_fin", 0))
            if not cut:
                continue
            toca_borde = (g_fin == int(cut)) or (g_ini == int(cut) + 1)
            if not toca_borde:
                continue
            cubre_puente = any(
                int(pd.get("rango_global_inicio", 0)) <= int(cut) < int(pd.get("rango_global_fin", 0))
                for _, pd in puentes
            )
            if cubre_puente:
                d["descartado_por_puente"] = True
                escritura_atomica_json(jp, d)
                descartados_puente += 1

        # 2. Deduplicar detecciones equivalentes vistas en dos bloques solapados
        activos = [
            (jp, d) for jp, d in items
            if not d.get("descartado_por_puente")
            and not d.get("duplicado_split_de")
            and d.get("tipo_documento") != "compilado"
        ]
        # Ordenar de mejor a menor calidad para elegir ganador único
        def _score(pair: tuple[Path, dict[str, Any]]) -> tuple[int, float, int, int]:
            _, d = pair
            cut = d.get("punto_corte_siguiente")
            g_ini = int(d.get("rango_global_inicio", 0))
            g_fin = int(d.get("rango_global_fin", 0))
            no_borde = 0 if (cut and (g_fin == int(cut) or g_ini == int(cut) + 1)) else 1
            fiab = float(d.get("fiabilidad", 0.0) or 0.0)
            span = g_fin - g_ini + 1
            no_nulos = sum(
                1 for k, v in d.items()
                if k not in ("ruta", "ruta_original", "expediente_key", "unidad_id", "archivo_orig_id",
                             "split_grupo_id", "rol_split", "rango_global_inicio", "rango_global_fin",
                             "total_paginas_origen", "punto_corte_siguiente", "es_segmento", "segmento_id",
                             "costo_usd", "id_documento", "tipo_documento", "verificacion_identidad",
                             "verificacion_nombre", "razon_clasificacion", "fiabilidad")
                and v not in (None, "", "null")
            )
            return (no_borde, fiab, no_nulos, span)

        activos.sort(key=_score, reverse=True)
        ganadores: list[tuple[Path, dict[str, Any]]] = []
        for jp, d in activos:
            g_ini = int(d.get("rango_global_inicio", 0))
            g_fin = int(d.get("rango_global_fin", 0))
            tipo = d.get("tipo_documento")
            es_dup_de: str | None = None
            for gjp, gd in ganadores:
                if gd.get("tipo_documento") != tipo:
                    continue
                mismo_monolitico = (not d.get("es_segmento")) and (not gd.get("es_segmento"))
                ov = _overlap_ratio(
                    g_ini, g_fin,
                    int(gd.get("rango_global_inicio", 0)), int(gd.get("rango_global_fin", 0)),
                )
                if mismo_monolitico or ov >= 0.45:
                    es_dup_de = gjp.name
                    break
            if es_dup_de:
                d["duplicado_split_de"] = es_dup_de
                escritura_atomica_json(jp, d)
                duplicados_split += 1
            else:
                ganadores.append((jp, d))

    return {"descartados_puente": descartados_puente, "duplicados_split": duplicados_split}
