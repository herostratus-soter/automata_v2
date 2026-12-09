"""CLI unificada de automata_v2 (sin ejecución automática al importar)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
BASE_PARENT = BASE_DIR.parent
if str(BASE_PARENT) not in sys.path:
    sys.path.insert(0, str(BASE_PARENT))

from automata_v2.config import cargar_config
from automata_v2.consolidar import consolidar_resultados
from automata_v2.estado import configurar_logs, matriz_metodos_estados
from automata_v2.preliminar import ejecutar_preliminar
from automata_v2.procesador import (
    ejecutar_lote_sync,
    enviar_siguiente_oleada_batch,
    recoger_oleada_batch,
)
from automata_v2.reglas_canon import ReglasInvalidasError, construir_report_reglas


def construir_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="automata_v2",
        description="Auditoría y verificación documental con pre-evaluación determinista + Claude Haiku 5.5",
    )
    parser.add_argument("--origen", type=Path, default=None, help="Sobrescribe RUTA_ORIGEN")
    parser.add_argument("--work", type=Path, default=None, help="Sobrescribe RUTA_BASE_WORK; crea auditoría con el nombre de la carpeta origen")
    parser.add_argument("--max-carpetas", type=int, default=0, help="Límite máximo de carpetas (0 = sin límite)")
    parser.add_argument("--max-costo-usd", type=float, default=None, help="Presupuesto máximo USD por corrida")
    parser.add_argument("--reglas", type=Path, default=None, help="Sobrescribe la ruta del archivo de reglas")

    sub = parser.add_subparsers(dest="comando", required=True)

    p_pre = sub.add_parser("preliminar", help="Ejecuta inspección binaria, saneo, GS, split 3-partes y .ods (0 IA)")
    p_pre.add_argument("--solo-carpeta", type=Path, default=None, help="Limita el análisis preliminar a 1 carpeta")
    p_pre.add_argument("--no-ods", action="store_true", help="Omitir escritura del tablero .ods")
    p_pre.add_argument("--hilos", dest="hilos_preliminar_cli", type=int, default=None, help="Override de workers para preliminar")
    p_pre.add_argument("--workers", dest="workers_preliminar_cli", type=int, default=None, help="Override de workers CPU para preliminar")
    p_pre.add_argument("--progreso-cada-archivo", dest="progreso_cada_archivo_cli", type=int, default=None, help="Progress por archivo: 0 desactiva, 1 exacto")

    p_pil = sub.add_parser("piloto", help="Corre preliminar + IA síncrona + consolidación sobre 1 carpeta")
    p_pil.add_argument("--carpeta", type=Path, required=True, help="Ruta a la carpeta del expediente piloto")
    p_pil.add_argument("--sin-consolidar", action="store_true")
    p_pil.add_argument("--workers", dest="workers_preliminar_cli", type=int, default=None, help="Override de workers CPU para preliminar")
    p_pil.add_argument("--progreso-cada-archivo", dest="progreso_cada_archivo_cli", type=int, default=None, help="Progress por archivo: 0 desactiva, 1 exacto")
    p_pil.add_argument("--hilos-ia", dest="hilos_ia_cli", type=int, default=None, help="Override de threads para auditoría con IA")

    p_sync = sub.add_parser("sync", help="Procesa carpetas con Claude Haiku 5.5 en modo síncrono concurrente")
    p_sync.add_argument(
        "--modo",
        choices=["pendientes", "reintentar", "todos"],
        default="pendientes",
        help="'pendientes'=PENDIENTE/PARCIAL; 'reintentar'=solo PARCIAL; 'todos'=todos los estados de carpeta",
    )
    p_sync.add_argument("--solo-carpeta", type=Path, default=None)
    p_sync.add_argument("--hilos-ia", dest="hilos_ia_cli", type=int, default=None, help="Override de threads para auditoría con IA")

    p_bsend = sub.add_parser("batch-enviar", help="Envía la siguiente oleada pendiente a Message Batches API (-50%%)")
    p_bsend.add_argument("--dry-run", action="store_true", help="Estima requests/costo sin enviar a la API")
    p_bsend.add_argument("--solo-carpeta", type=Path, default=None, help="Limita la oleada a una carpeta/expediente")
    p_bsend.add_argument("--max-batch-requests", type=int, default=0, help="Límite de requests para la prueba batch (0 = sin límite)")

    p_brec = sub.add_parser("batch-recoger", help="Descarga y aplica resultados del batch activo")
    p_brec.add_argument("--esperar", action="store_true", help="Espera activamente hasta que termine el batch")
    p_brec.add_argument("--intervalo", type=int, default=30, help="Segundos entre sondeos si --esperar")

    sub.add_parser("consolidar", help="Genera Excel final de contratados y actualiza .ods")
    p_valid = sub.add_parser("validar-reglas", help="Valida reglas.ods como fuente canónica, sin saneamientos silenciosos")
    p_valid.add_argument("--full", action="store_true", help="Imprime la leyenda canónica completa")
    sub.add_parser("estados", help="Imprime la tabla canónica de métodos y estados de carpeta")

    return parser


def _apply_thread_overrides(args: argparse.Namespace, overrides: dict[str, Any]) -> None:
    workers_preliminar = getattr(args, "workers_preliminar_cli", None)
    if workers_preliminar is not None:
        overrides["hilos_preliminar"] = workers_preliminar

    hilos_ia = getattr(args, "hilos_ia_cli", None)
    if hilos_ia is not None:
        overrides["hilos_ia"] = hilos_ia

    progreso_archivos = getattr(args, "progreso_cada_archivo_cli", None)
    if progreso_archivos is not None:
        overrides["progress_cada_archivos"] = progreso_archivos


def main(argv: list[str] | None = None) -> int:
    parser = construir_parser()
    args = parser.parse_args(argv)

    overrides = {}
    if args.origen is not None:
        overrides["ruta_origen"] = args.origen
    if args.work is not None:
        overrides["ruta_base_work"] = args.work
    if args.max_carpetas:
        overrides["max_carpetas"] = args.max_carpetas
    if args.max_costo_usd is not None:
        overrides["max_costo_usd"] = args.max_costo_usd
    if args.reglas is not None:
        overrides["ruta_ods_reglas"] = args.reglas

    _apply_thread_overrides(args, overrides)

    cfg = cargar_config(**overrides)
    cfg.asegurar_directorios()
    configurar_logs(cfg.ruta_logs)

    if args.comando == "preliminar":
        inv = ejecutar_preliminar(cfg, solo_carpeta=args.solo_carpeta, exportar_ods=not args.no_ods)
        print(json.dumps({"expedientes": len(inv["expedientes"]), "checklist_humano": str(inv.get("checklist_humano") or cfg.ruta_salida_json / "checklist_humano_expedientes.ods")}, indent=2))
        return 0

    if args.comando == "piloto":
        ejecutar_preliminar(cfg, solo_carpeta=args.carpeta, exportar_ods=True)
        res_ia = ejecutar_lote_sync(cfg, modo="todos", solo_carpeta=args.carpeta)
        res_cons = None if args.sin_consolidar else consolidar_resultados(cfg)
        print(json.dumps({"ia": res_ia, "consolidacion": res_cons}, ensure_ascii=False, indent=2))
        return 0

    if args.comando == "sync":
        res = ejecutar_lote_sync(cfg, modo=args.modo, solo_carpeta=args.solo_carpeta)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.comando == "batch-enviar":
        if getattr(args, "max_batch_requests", 0):
            overrides["max_batch_requests"] = args.max_batch_requests
            cfg = cargar_config(**overrides)
            cfg.asegurar_directorios()
        res = enviar_siguiente_oleada_batch(
            cfg,
            dry_run=getattr(args, "dry_run", False),
            solo_carpeta=getattr(args, "solo_carpeta", None),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.comando == "batch-recoger":
        res = recoger_oleada_batch(cfg, esperar=args.esperar, intervalo_s=args.intervalo)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.comando == "consolidar":
        try:
            res = consolidar_resultados(cfg)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        except ReglasInvalidasError as exc:
            print(json.dumps({
                "valido": False,
                "ruta": str(cfg.ruta_ods_reglas),
                "sheet": "Errores_de_Reglas",
                "error": str(exc),
            }, ensure_ascii=False, indent=2))
            return 2

    if args.comando == "estados":
        print(json.dumps({"estados_carpeta": ["PENDIENTE", "EN_PROCESO", "PARCIAL", "COMPLETADO"],
                          "metodos_estados": matriz_metodos_estados()}, ensure_ascii=False, indent=2))
        return 0

    if args.comando == "validar-reglas":
        try:
            report = construir_report_reglas(cfg.ruta_ods_reglas)
            records = report.to_dict(orient="records")

            if records and str(records[0].get("origen", "")) == "error_reglas":
                resumen = {
                    "valido": False,
                    "ruta": str(cfg.ruta_ods_reglas),
                    "sheet": "Errores_de_Reglas",
                    "filas": len(records),
                    "primeros_errores": records[:20],
                }
                if args.full:
                    resumen["errores"] = records
                print(json.dumps(resumen, ensure_ascii=False, indent=2))
                return 2

            resumen = {
                "valido": True,
                "ruta": str(cfg.ruta_ods_reglas),
                "sheet": "Errores_de_Reglas",
                "filas": len(records),
                "documentos": len({
                    str(row.get("id_documento", "")).strip()
                    for row in records
                    if str(row.get("id_documento", "")).strip()
                }),
                "requisitos": len({
                    str(row.get("id_requisito", "")).strip()
                    for row in records
                    if str(row.get("id_requisito", "")).strip()
                }),
                "origenes": {
                    "base": sum(1 for row in records if row.get("origen") == "base"),
                    "sistema": sum(1 for row in records if row.get("origen") == "sistema"),
                    "reglas": sum(1 for row in records if row.get("origen") == "reglas"),
                },
            }
            if args.full:
                resumen["leyenda_canonica"] = records

            print(json.dumps(resumen, ensure_ascii=False, indent=2))
            return 0
        except ReglasInvalidasError as exc:
            print(json.dumps({
                "valido": False,
                "ruta": str(cfg.ruta_ods_reglas),
                "sheet": "Errores_de_Reglas",
                "error": str(exc),
            }, ensure_ascii=False, indent=2))
            return 2

    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        os._exit(130)
