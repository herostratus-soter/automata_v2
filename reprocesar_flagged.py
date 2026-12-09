"""Marca como fallidos los archivos con veredicto en contra del robot (reglas.ods v2).

Solo toca el estado persistente (checklist por unidad y estado_lote.json):
  - unidad fallida -> ok=False / PENDIENTE (para que `sync --modo reintentar` la reprocese)
  - carpeta COMPLETADO -> PARCIAL

Usa como fuente los veredictos de la revisión manual vs robot:
  /tmp/opencode/rev/{base.json, crosstabs.json, final_cases.json}
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

BASE_PARENT = Path(__file__).resolve().parent.parent
if str(BASE_PARENT) not in sys.path:
    sys.path.insert(0, str(BASE_PARENT))

from automata_v2.config import cargar_config
from automata_v2.estado import EstadoCarpeta, EstadoLote

REV = Path("/tmp/opencode/rev")
FLAGGED = {"ROBOT_ERROR_CONTENIDO", "AMBIGUO_RULE_PRUEBAS"}
MAX_CARPETAS = 40


def main() -> None:
    base = json.loads((REV / "base.json").read_text(encoding="utf-8"))
    cases = json.loads((REV / "crosstabs.json").read_text(encoding="utf-8"))["cases"]
    final = json.loads((REV / "final_cases.json").read_text(encoding="utf-8"))
    asig = base["rob"]

    cfg = cargar_config()
    estado_lote = EstadoLote(cfg.ruta_salida_json)

    key_by_id = {}
    for k in estado_lote.datos:
        key_by_id.setdefault(k.split("__")[0], k)

    por_carpeta: dict[str, list[dict]] = {}
    for x in cases:
        v = final.get(f"{x['req']}|{x['id']}")
        if v not in FLAGGED:
            continue
        key = key_by_id.get(str(x["id"]))
        if not key:
            continue
        por_carpeta.setdefault(key, []).append({"req": x["req"], "id": x["id"], "veredicto": v})

    por_carpeta = dict(sorted(por_carpeta.items(), key=lambda kv: -len(kv[1]))[:MAX_CARPETAS])

    report = []
    for key, flags in por_carpeta.items():
        tipos_flag = set()
        for f in flags:
            a = asig.get(f["id"], {}).get("asig", {})
            t = "compilado" if a.get("compilado") == "SI" else ("otros" if a.get("otros") == "SI" else None)
            if t:
                tipos_flag.add(t)
        if not tipos_flag:
            tipos_flag = {"compilado", "otros"}

        carpeta = EstadoCarpeta(Path(cfg.ruta_salida_json) / key)
        marcadas = 0
        with carpeta._lock:
            for uid, info in carpeta.datos.get("unidades", {}).items():
                if info.get("tipo_documento") not in tipos_flag:
                    continue
                info["ok"] = False
                info["estado"] = "PENDIENTE"
                info["error"] = "flagged robot-fault (reglas_v2): contenido real no atribuido"
                info["segmentacion_ok"] = False
                for seg in info.get("segmentos", {}).values():
                    seg["ok"] = False
                    seg["estado"] = "PENDIENTE"
                    seg["error"] = "pendiente por reglas_v2"
                marcadas += 1
            carpeta.guardar()

        estado_lote.marcar_parcial(
            key,
            f"reglas_v2: {len(flags)} veredictos en contra del robot ({', '.join(sorted(tipos_flag))})",
            Path(cfg.ruta_salida_json) / key,
            archivos_ok=0,
            archivos_fallidos=marcadas,
            detalle_fallos=[{"archivo": "flagged", "error": f["req"] + " " + f["veredicto"]} for f in flags],
        )
        report.append({"key": key, "cases": len(flags), "unidades_marcadas": marcadas})

    print(json.dumps({"carpetas": len(report), "total_flags": sum(r["cases"] for r in report), "detalle": report}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
