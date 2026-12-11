"""CLI unificada de automata_v2 (sin ejecución automática al importar).

Uso: ``python main.py <comando>`` desde esta carpeta. Toda la configuración
(rutas, proveedor de IA, credenciales, concurrencia) vive en config.py.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

BASE_PARENT = Path(__file__).resolve().parent.parent
if str(BASE_PARENT) not in sys.path:
    sys.path.insert(0, str(BASE_PARENT))

from automata_v2.config import cargar_config
from automata_v2.nucleo.estado import ESTADOS_CARPETA_CANONICOS, matriz_metodos_estados
from automata_v2.nucleo.registro import configurar_logs
from automata_v2.preparacion.preliminar import ejecutar_preliminar
from automata_v2.proceso.lote_batch import enviar_siguiente_oleada_batch, recoger_oleada_batch
from automata_v2.proceso.lote_sync import ejecutar_lote_sync
from automata_v2.reglas.reglas_canon import ReglasInvalidasError, construir_report_reglas
from automata_v2.salidas.auditoria_base1 import generar_auditoria_base1
from automata_v2.salidas.consolidar import consolidar_resultados


def construir_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="automata_v2",
        description="Auditoría y verificación documental con pre-evaluación determinista + IA "
                    "(Claude Haiku 5.5 o Qwen4 local). Toda la configuración vive en config.py.",
    )
    sub = parser.add_subparsers(dest="comando", required=True)

    p_pre = sub.add_parser("preliminar", help="Inspección binaria, saneo, compresión, split 3-partes e inventario (0 IA)")
    p_pre.add_argument("--solo-carpeta", type=Path, default=None, help="Limita el análisis preliminar a 1 carpeta")
    p_pre.add_argument("--no-ods", action="store_true", help="Omitir la escritura de los checklists .ods")

    p_pil = sub.add_parser("piloto", help="Preliminar + IA síncrona + consolidación + auditoría sobre 1 carpeta")
    p_pil.add_argument("--carpeta", type=Path, required=True, help="Ruta a la carpeta del expediente piloto")
    p_pil.add_argument("--sin-consolidar", action="store_true")

    p_sync = sub.add_parser("sync", help="Procesa carpetas con IA (Claude o Qwen4 local) en modo síncrono")
    p_sync.add_argument(
        "--modo",
        choices=["pendientes", "reintentar", "todos"],
        default="pendientes",
        help="'pendientes'=PENDIENTE/PARCIAL; 'reintentar'=solo PARCIAL; 'todos'=todos los estados de carpeta",
    )
    p_sync.add_argument("--solo-carpeta", type=Path, default=None)

    p_bsend = sub.add_parser("batch-enviar", help="Envía la siguiente oleada pendiente a Message Batches API (-50%%)")
    p_bsend.add_argument("--dry-run", action="store_true", help="Estima requests/costo sin enviar a la API")
    p_bsend.add_argument("--solo-carpeta", type=Path, default=None, help="Limita la oleada a una carpeta/expediente")

    p_brec = sub.add_parser("batch-recoger", help="Descarga y aplica resultados del batch activo")
    p_brec.add_argument("--esperar", action="store_true", help="Espera activamente hasta que termine el batch")
    p_brec.add_argument("--intervalo", type=int, default=30, help="Segundos entre sondeos si --esperar")

    sub.add_parser("consolidar", help="Genera el Excel consolidado y actualiza los checklists .ods")
    sub.add_parser("auditoria", help="Genera el .ods de auditoría (hoja BASE 1) a partir del Excel consolidado")
    p_valid = sub.add_parser("validar-reglas", help="Valida reglas.ods como fuente canónica, sin saneamientos silenciosos")
    p_valid.add_argument("--full", action="store_true", help="Imprime la leyenda canónica completa")
    sub.add_parser("estados", help="Imprime la tabla canónica de métodos y estados de carpeta")
    return parser


def _imprimir(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _validar_reglas(cfg, full: bool) -> dict:
    records = construir_report_reglas(cfg.ruta_ods_reglas).to_dict(orient="records")
    base = {"ruta": str(cfg.ruta_ods_reglas), "sheet": "Errores_de_Reglas", "filas": len(records)}

    if records and str(records[0].get("origen", "")) == "error_reglas":
        resumen = {"valido": False, **base, "primeros_errores": records[:20]}
        if full:
            resumen["errores"] = records
        return resumen

    def _distintos(campo: str) -> int:
        return len({str(r.get(campo, "")).strip() for r in records} - {""})

    resumen = {
        "valido": True,
        **base,
        "documentos": _distintos("id_documento"),
        "requisitos": _distintos("id_requisito"),
        "origenes": {o: sum(1 for r in records if r.get("origen") == o) for o in ("base", "sistema", "reglas")},
    }
    if full:
        resumen["leyenda_canonica"] = records
    return resumen


def _ejecutar(args: argparse.Namespace, cfg) -> int:
    comando = args.comando

    if comando == "preliminar":
        inv = ejecutar_preliminar(cfg, solo_carpeta=args.solo_carpeta, exportar_ods=not args.no_ods)
        _imprimir({
            "expedientes": len(inv["expedientes"]),
            "checklist_humano": str(inv.get("checklist_humano") or cfg.ruta_salida_json / "checklist_humano_expedientes.ods"),
        })
    elif comando == "piloto":
        ejecutar_preliminar(cfg, solo_carpeta=args.carpeta, exportar_ods=True)
        res = {"ia": ejecutar_lote_sync(cfg, modo="todos", solo_carpeta=args.carpeta), "consolidacion": None}
        if not args.sin_consolidar:
            res["consolidacion"] = consolidar_resultados(cfg)
            res["auditoria"] = generar_auditoria_base1(cfg)
        _imprimir(res)
    elif comando == "sync":
        _imprimir(ejecutar_lote_sync(cfg, modo=args.modo, solo_carpeta=args.solo_carpeta))
    elif comando == "batch-enviar":
        _imprimir(enviar_siguiente_oleada_batch(cfg, dry_run=args.dry_run, solo_carpeta=args.solo_carpeta))
    elif comando == "batch-recoger":
        _imprimir(recoger_oleada_batch(cfg, esperar=args.esperar, intervalo_s=args.intervalo))
    elif comando == "consolidar":
        _imprimir(consolidar_resultados(cfg))
    elif comando == "auditoria":
        _imprimir(generar_auditoria_base1(cfg))
    elif comando == "estados":
        _imprimir({"estados_carpeta": list(ESTADOS_CARPETA_CANONICOS), "metodos_estados": matriz_metodos_estados()})
    elif comando == "validar-reglas":
        resumen = _validar_reglas(cfg, args.full)
        _imprimir(resumen)
        return 0 if resumen["valido"] else 2
    return 0


def main(argv: list[str] | None = None) -> int:
    args = construir_parser().parse_args(argv)

    cfg = cargar_config()
    cfg.asegurar_directorios()
    configurar_logs(cfg.ruta_logs)

    if args.comando.startswith("batch") and cfg.proveedor_ia == "local":
        _imprimir({"error": "Message Batches no existe en el proveedor local. Usa 'sync' o 'piloto'."})
        return 2

    try:
        return _ejecutar(args, cfg)
    except ReglasInvalidasError as exc:
        _imprimir({"valido": False, "ruta": str(cfg.ruta_ods_reglas), "sheet": "Errores_de_Reglas", "error": str(exc)})
        return 2
    except FileNotFoundError as exc:
        _imprimir({"error": str(exc)})
        return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        os._exit(130)
