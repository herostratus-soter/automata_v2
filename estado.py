"""Capa de persistencia atómica, concurrencia segura, reintentos y logs para automata_v2."""

from __future__ import annotations

import functools
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from automata_v2.config import ConfigSistema


# -------------------------- LOGGING --------------------------

ESTADOS_CARPETA_CANONICOS = ("PENDIENTE", "EN_PROCESO", "PARCIAL", "COMPLETADO")
ESTADOS_CARPETA_LEGACY = {
    "FALLIDO": "PARCIAL",
    "DEFECTUOSO": "PARCIAL",
    "APROBADO": "COMPLETADO",
    "DESCONOCIDO": "PENDIENTE",
    "OMITIDA_VACIA": "PENDIENTE",
    "SIN_ARCHIVOS_VALIDOS": "PENDIENTE",
    "CARPETA_VACIA": "PENDIENTE",
    "CON_OBSERVACIONES": "PENDIENTE",
    "REVISAR_PRELIMINAR": "PENDIENTE",
    "REVISAR_FALTANTES": "PARCIAL",
    "REVISAR_ERROR_IA": "PARCIAL",
    "REVISAR_COMPILADOS": "PARCIAL",
    "PENDIENTE_IA": "PENDIENTE",
    "PENDIENTE_PASO2": "PENDIENTE",
}
MATRIZ_METODOS_ESTADOS = {
    "pendientes": ["PENDIENTE", "PARCIAL"],
    "reintentar": ["PARCIAL"],
    "todos": list(ESTADOS_CARPETA_CANONICOS),
    "listar_pendientes": ["PENDIENTE"],
    "listar_no_completados": ["PENDIENTE", "PARCIAL"],
    "listar_reintentables": ["PARCIAL"],
    "marcar_en_proceso": ["EN_PROCESO"],
    "marcar_parcial": ["PARCIAL"],
    "marcar_completado": ["COMPLETADO"],
    "reconciliar_checklists_y_estados": list(ESTADOS_CARPETA_CANONICOS),
}


def _entrada_tiene_fallos(entrada: dict[str, Any]) -> bool:
    errores_json = entrada.get("consolidacion", {}).get("errores_json") or []
    return bool(
        bool(errores_json)
        or bool(entrada.get("error"))
        or bool(entrada.get("detalle_fallos"))
        or int(entrada.get("archivos_fallidos", 0) or 0) > 0
    )


def normalizar_estado_carpeta(estado: str | None, entrada: dict[str, Any] | None = None) -> str:
    raw = (estado or "PENDIENTE").upper()
    canon = ESTADOS_CARPETA_LEGACY.get(raw, "PENDIENTE") if raw not in ESTADOS_CARPETA_CANONICOS else raw
    if canon == "COMPLETADO" and entrada is not None and _entrada_tiene_fallos(entrada):
        return "PARCIAL"
    if canon in ESTADOS_CARPETA_CANONICOS:
        return canon
    return normalizar_estado_carpeta(canon)


def matriz_metodos_estados() -> dict[str, list[str]]:
    """Tabla canonical entre métodos/operaciones y estados de carpeta soportados."""
    return {key: list(value) for key, value in MATRIZ_METODOS_ESTADOS.items()}


class AutoFlushFileHandler(logging.FileHandler):
    """FileHandler con flush inmediato tras cada registro."""

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        self.flush()


def configurar_logs(directorio_logs: Path | str) -> logging.Logger:
    """Configura logger 'automata_v2' hacia directorio_logs/ejecucion.log, errores.log y consola."""
    directorio_logs = Path(directorio_logs)
    directorio_logs.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("automata_v2")
    # Reconfigura solo si apunta a un directorio nuevo o no tiene handlers
    target_dir = str(directorio_logs.resolve())
    if getattr(logger, "_target_dir", None) == target_dir and logger.handlers:
        return logger

    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass

    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger._target_dir = target_dir  # type: ignore[attr-defined]

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    h_todo = AutoFlushFileHandler(directorio_logs / "ejecucion.log", encoding="utf-8")
    h_todo.setLevel(logging.DEBUG)
    h_todo.setFormatter(fmt)

    h_err = AutoFlushFileHandler(directorio_logs / "errores.log", encoding="utf-8")
    h_err.setLevel(logging.WARNING)
    h_err.setFormatter(fmt)

    h_con = logging.StreamHandler()
    h_con.setLevel(logging.INFO)
    h_con.setFormatter(fmt)

    logger.addHandler(h_todo)
    logger.addHandler(h_err)
    logger.addHandler(h_con)
    return logger


# -------------------------- UTILIDADES ATÓMICAS --------------------------

def escritura_atomica_texto(ruta: Path | str, contenido: str, encoding: str = "utf-8") -> None:
    ruta = Path(ruta)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    tmp = ruta.with_name(f".{ruta.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(contenido, encoding=encoding)
    os.replace(tmp, ruta)


def escritura_atomica_json(ruta: Path | str, data: Any) -> None:
    escritura_atomica_texto(ruta, json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# -------------------------- REINTENTOS CON BACKOFF --------------------------

class RespuestaInvalidaIA(RuntimeError):
    """Error transitorio cuando la IA devuelve JSON truncado, vacío o inválido."""


class RespuestaInvalidaEstructuraIA(RespuestaInvalidaIA):
    """JSON de la IA que no cumple el esquema (fallo determinista).

    Con temperature=0.0 repetir la misma petición produce el mismo JSON; por
    eso no se reintenta con backoff. El cliente local hace un único reintento
    con un mensaje de corrección explícito antes de rendirse.
    """


_PATRONES_REINTENTABLES = (
    "429", "500", "502", "503", "504", "529",
    "rate_limit", "overloaded", "resource_exhausted",
    "unavailable", "deadline", "timeout", "timed out",
    "connection", "reset", "broken pipe", "remotedisconnected",
    "internal", "server_error", "stream", "incomplete", "eof", "truncated",
)

# Nota: json.JSONDecodeError ya NO bloquea el retry cuando viene de la respuesta de la IA
_EXCEPCIONES_PERMANENTES = (
    ValueError,
    KeyError,
    TypeError,
    FileNotFoundError,
    PermissionError,
)


def _es_reintentable(excepcion: Exception) -> bool:
    if isinstance(excepcion, RespuestaInvalidaEstructuraIA):
        return False
    if isinstance(excepcion, json.JSONDecodeError):
        return True
    if isinstance(excepcion, (RespuestaInvalidaIA, ConnectionError, TimeoutError, OSError)):
        return True
    if isinstance(excepcion, _EXCEPCIONES_PERMANENTES):
        return False
    texto = f"{type(excepcion).__name__} {excepcion}".lower()
    return any(patron in texto for patron in _PATRONES_REINTENTABLES)


def reintentar(max_intentos: int = 5, base_espera: float = 2.0, etiqueta: str = ''):
    """Decorador con backoff exponencial thread-safe."""

    def decorador(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            logger = logging.getLogger('automata_v2')
            nombre_fn = etiqueta or fn.__name__
            for intento in range(1, max_intentos + 1):
                try:
                    return fn(*args, **kwargs)
                except Exception as e:
                    if not _es_reintentable(e) or intento == max_intentos:
                        if intento > 1:
                            logger.error(
                                f'[ERROR] {nombre_fn} falló definitivamente (intento {intento}/{max_intentos}): {e}'
                            )
                        raise
                    espera = base_espera * (2 ** (intento - 1))
                    logger.warning(
                        f'[RETRY] {nombre_fn} intento {intento}/{max_intentos} falló ({type(e).__name__}). '
                        f'Reintentando en {espera:.1f}s...'
                    )
                    time.sleep(espera)

        return wrapper

    return decorador


# -------------------------- ESTADO GLOBAL DEL LOTE --------------------------

class EstadoLote:
    """Checklist global persistente indexado únicamente por expediente_key en estado_lote.json."""

    ARCHIVO = "estado_lote.json"

    def __init__(self, directorio_salida: Path | str):
        self.ruta = Path(directorio_salida) / self.ARCHIVO
        self._lock = threading.RLock()
        self.datos: dict[str, dict[str, Any]] = self._cargar()
        self.logger = logging.getLogger("automata_v2")
        self._normalizar_datos()

    def _cargar(self) -> dict[str, dict[str, Any]]:
        if self.ruta.exists():
            try:
                return json.loads(self.ruta.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _guardar(self) -> None:
        with self._lock:
            escritura_atomica_json(self.ruta, self.datos)

    def _normalizar_datos(self) -> bool:
        changed = False
        for entrada in self.datos.values():
            estado = normalizar_estado_carpeta(entrada.get("estado", "PENDIENTE"), entrada)
            if entrada.get("estado") != estado:
                entrada["estado"] = estado
                changed = True
            if estado == "COMPLETADO":
                if bool(entrada.get("error")) or bool(entrada.get("detalle_fallos")) or int(entrada.get("archivos_fallidos", 0) or 0) > 0:
                    changed = True
                    entrada["error"] = ""
                    entrada["detalle_fallos"] = []
                    entrada["archivos_fallidos"] = 0
        if changed:
            self._guardar()
        return changed

    def inicializar_checklist(self, expediente_keys: list[str]) -> None:
        with self._lock:
            mod = False
            for key in expediente_keys:
                if key not in self.datos:
                    self.datos[key] = {"estado": "PENDIENTE", "unidades": 0, "costo_usd": 0.0}
                    mod = True
            if mod:
                self._guardar()

    @staticmethod
    def contar_jsons_reales(carpeta_salida: Path | str) -> int:
        carpeta = Path(carpeta_salida)
        if not carpeta.exists() or not carpeta.is_dir():
            return 0
        conteo = 0
        for archivo in carpeta.glob("*.json"):
            if not archivo.name.startswith(("_", "0_")):
                conteo += 1
        return conteo

    def ya_completado(self, expediente_key: str) -> bool:
        with self._lock:
            entrada = self.datos.get(expediente_key, {})
            return normalizar_estado_carpeta(entrada.get("estado"), entrada) == "COMPLETADO"

    def marcar_en_proceso(self, expediente_key: str) -> None:
        with self._lock:
            entrada = self.datos.setdefault(expediente_key, {})
            entrada["estado"] = "EN_PROCESO"
            entrada["inicio"] = datetime.now().isoformat(timespec="seconds")
            self._guardar()

    def marcar_completado(
        self,
        expediente_key: str,
        carpeta_salida: Path | str,
        unidades_ok: int = 0,
        costo_usd: float = 0.0,
    ) -> None:
        with self._lock:
            jsons_reales = self.contar_jsons_reales(carpeta_salida)
            if jsons_reales > 0:
                prev = self.datos.get(expediente_key, {})
                self.datos[expediente_key] = {
                    **prev,
                    "estado": "COMPLETADO",
                    "fecha": datetime.now().isoformat(timespec="seconds"),
                    "archivos": jsons_reales,
                    "unidades_ok": unidades_ok,
                    "archivos_ok": unidades_ok,
                    "costo_usd": round(costo_usd, 6),
                    "error": "",
                    "detalle_fallos": [],
                    "archivos_fallidos": 0,
                }
                self._guardar()
            else:
                self.marcar_parcial(
                    expediente_key,
                    "0 archivos JSON generados en la carpeta de salida",
                    carpeta_salida,
                    archivos_ok=0,
                    archivos_fallidos=1,
                )

    def marcar_parcial(
        self,
        expediente_key: str,
        motivo: str,
        carpeta_salida: Path | str | None = None,
        archivos_ok: int = 0,
        archivos_fallidos: int = 0,
        costo_usd: float = 0.0,
        detalle_fallos: list[dict[str, Any]] | None = None,
    ) -> None:
        with self._lock:
            jsons_reales = self.contar_jsons_reales(carpeta_salida) if carpeta_salida else 0
            prev = self.datos.get(expediente_key, {})
            entrada = {
                **prev,
                "estado": "PARCIAL",
                "fecha": datetime.now().isoformat(timespec="seconds"),
                "error": str(motivo)[:500],
                "archivos": jsons_reales,
                "archivos_ok": archivos_ok,
                "archivos_fallidos": archivos_fallidos,
                "costo_usd": round(costo_usd, 6),
            }
            if detalle_fallos:
                entrada["detalle_fallos"] = detalle_fallos[:10]
            self.datos[expediente_key] = entrada
            self._guardar()
            self.logger.warning(f"  [PARCIAL] {expediente_key} -> {archivos_ok} OK, {archivos_fallidos} fallidos: {motivo}")

    def registrar_consolidacion(
        self,
        expediente_key: str,
        errores_json: list[dict[str, Any]],
        docs_faltantes: list[str],
    ) -> None:
        """Registra metadatos de consolidación SIN degradar ni corromper el campo 'estado'."""
        with self._lock:
            entrada = self.datos.setdefault(expediente_key, {"estado": "DESCONOCIDO"})
            entrada["consolidacion"] = {
                "fecha": datetime.now().isoformat(timespec="seconds"),
                "errores_json": errores_json[:10],
                "docs_faltantes_obligatorios": docs_faltantes,
                "tiene_problemas": bool(errores_json or docs_faltantes),
            }
            self._guardar()

    def listar_pendientes(self) -> list[str]:
        with self._lock:
            return [
                k for k, v in self.datos.items()
                if normalizar_estado_carpeta(v.get("estado"), v) == "PENDIENTE"
            ]

    def listar_reintentables(self) -> list[str]:
        with self._lock:
            return [
                k for k, v in self.datos.items()
                if normalizar_estado_carpeta(v.get("estado"), v) == "PARCIAL"
            ]

    def listar_no_completados(self) -> list[str]:
        with self._lock:
            return [
                k for k, v in self.datos.items()
                if normalizar_estado_carpeta(v.get("estado"), v) != "COMPLETADO"
            ]

    def recuperar_huerfanos(self) -> int:
        with self._lock:
            huerfanos = [k for k, v in self.datos.items() if v.get("estado") == "EN_PROCESO"]
            if huerfanos:
                self.logger.warning(
                    f"[RECUPERAR] {len(huerfanos)} expedientes quedaron EN_PROCESO; pasan a PARCIAL."
                )
                for key in huerfanos:
                    self.datos[key]["estado"] = "PARCIAL"
                self._guardar()
            return len(huerfanos)

    def resumen(self) -> tuple[int, int, int, int, int]:
        """Retorna (completados, parciales, en_proceso, pendientes, total) usando solo estados de carpeta."""
        with self._lock:
            vals = [normalizar_estado_carpeta(v.get("estado"), v) for v in self.datos.values()]
            c = sum(1 for v in vals if v == "COMPLETADO")
            p = sum(1 for v in vals if v == "PARCIAL")
            e = sum(1 for v in vals if v == "EN_PROCESO")
            q = sum(1 for v in vals if v == "PENDIENTE")
            return c, p, e, q, len(vals)


# -------------------------- CHECKLIST INTERNO POR EXPEDIENTE --------------------------

def _detalle_fallos_carpeta(estado_carpeta: "EstadoCarpeta") -> list[dict[str, str]]:
    detalle: list[dict[str, str]] = []
    for uid, info in estado_carpeta.datos.get("unidades", {}).items():
        if not info.get("ok") and info.get("error"):
            detalle.append({"archivo": str(uid), "error": str(info.get("error", ""))[:200]})
        if not info.get("ok") and not info.get("error"):
            detalle.append({"archivo": str(uid), "error": "pendiente"})
        if not info.get("segmentacion_ok") and info.get("segmentacion_error"):
            detalle.append({"archivo": str(uid), "error": str(info.get("segmentacion_error", ""))[:200]})
        if info.get("ok") and info.get("segmentacion_aplicada") and not info.get("segmentacion_ok"):
            detalle.append({"archivo": str(uid), "error": "segmentación pendiente"})
        for seg_id, seg in info.get("segmentos", {}).items():
            if not seg.get("ok"):
                detalle.append({"archivo": f"{uid}/{seg_id}", "error": str(seg.get("error", ""))[:200] or "pendiente"})
    return detalle[:10]


def reconciliar_checklists_y_estados(
    cfg: ConfigSistema,
    inventario: dict[str, Any] | None = None,
    estado_lote: EstadoLote | None = None,
) -> dict[str, Any]:
    """Reconcilia checklist de documentos por carpeta con el estado canonical de carpeta."""
    estado_lote = estado_lote or EstadoLote(cfg.ruta_salida_json)
    if inventario is None:
        if Path(cfg.ruta_inventario_json).exists():
            inventario = json.loads(Path(cfg.ruta_inventario_json).read_text(encoding="utf-8"))
        else:
            inventario = {}

    expedientes = inventario.get("expedientes", {})
    keys = sorted(set(estado_lote.datos) | set(expedientes))
    changed = False
    stats = {"reconciliados": 0, "con_error_json": 0, "resumen": (0, 0, 0, 0, 0)}

    for key in keys:
        carpeta_salida = Path(cfg.ruta_salida_json) / key
        carpeta_salida.mkdir(parents=True, exist_ok=True)
        unidades_inv = expedientes.get(key, {}).get("unidades_ia", [])
        estado_carpeta = EstadoCarpeta(carpeta_salida)

        if unidades_inv:
            estado_carpeta.sincronizar_unidades_activas(unidades_inv)
            if not estado_carpeta.datos.get("unidades"):
                estado_carpeta.reconstruir_desde_jsons(unidades_inv)
            estado_carpeta.promover_unidades_completadas_desde_json(carpeta_salida, unidades_inv)

        estado_carpeta._normalizar_datos()
        ok, unidades_error, seg_pend, total_units = estado_carpeta.resumen()

        entrada = estado_lote.datos.get(key, {})
        consolidacion = entrada.get("consolidacion", {})
        current = normalizar_estado_carpeta(entrada.get("estado", "PENDIENTE"), entrada)

        if total_units == 0:
            estado = current
        else:
            if ok == total_units and seg_pend == 0 and not consolidacion.get("errores_json"):
                estado = "COMPLETADO"
            else:
                estado = "PARCIAL"

        if estado == "EN_PROCESO":
            estado = "PARCIAL"

        if consolidacion.get("errores_json"):
            estado = "PARCIAL"

        motivo = "Reconciliación de checklist pendiente"
        if estado == "COMPLETADO":
            motivo = ""

        detalle = _detalle_fallos_carpeta(estado_carpeta)
        costo = round(sum(float(u.get("costo_usd", 0.0) or 0.0) for u in estado_carpeta.datos.get("unidades", {}).values()), 6)

        prev = entrada.copy()
        prev.update({
            "estado": estado,
            "fecha": datetime.now().isoformat(timespec="seconds"),
            "archivos": EstadoLote.contar_jsons_reales(carpeta_salida),
            "unidades_ok": ok,
            "archivos_ok": ok,
            "archivos_fallidos": max(0, total_units - ok) + seg_pend,
            "costo_usd": costo,
            "consolidacion": consolidacion,
        })

        if estado == "COMPLETADO":
            prev["error"] = ""
            prev["detalle_fallos"] = []
        else:
            prev["error"] = str(entrada.get("error") or motivo)[:500]
            prev["detalle_fallos"] = detalle or entrada.get("detalle_fallos") or []

        if prev != entrada:
            estado_lote.datos[key] = prev
            changed = True

        stats["reconciliados"] += 1
        if consolidacion.get("errores_json"):
            stats["con_error_json"] += 1

    if changed:
        estado_lote._guardar()

    stats["resumen"] = estado_lote.resumen()
    return stats


class EstadoCarpeta:
    """Checklist interno thread-safe por unidad IA y por segmento individual de compilado."""


    ARCHIVO = "_estado_carpeta.json"

    def __init__(self, carpeta_salida: Path | str):
        self.ruta = Path(carpeta_salida) / self.ARCHIVO
        self._lock = threading.RLock()
        self.datos: dict[str, Any] = self._cargar()
        self._normalizar_datos()

    def _cargar(self) -> dict[str, Any]:
        if self.ruta.exists():
            try:
                raw = json.loads(self.ruta.read_text(encoding="utf-8"))
                raw.setdefault("iteraciones", [])
                raw.setdefault("unidades", {})
                return raw
            except Exception:
                pass
        return {"iteraciones": [], "unidades": {}}

    def guardar(self) -> None:
        with self._lock:
            escritura_atomica_json(self.ruta, self.datos)

    def _normalizar_datos(self) -> bool:
        changed = False
        for info in self.datos.get("unidades", {}).values():
            if self._normalizar_unidad(info):
                changed = True
        if changed:
            self.guardar()
        return changed

    def _normalizar_unidad(self, info: dict[str, Any]) -> bool:
        before = dict(info)
        ok = info.get("ok")
        if not isinstance(ok, bool):
            ok = info.get("estado") == "COMPLETADO"
        if info.get("estado") == "COMPLETADO" and not info.get("error") and ok is not True:
            ok = True
        if info.get("error"):
            ok = False

        seg_ok = info.get("segmentacion_ok")
        if not isinstance(seg_ok, bool):
            seg_ok = info.get("segmentacion") == "COMPLETADO"
        if info.get("segmentacion_error"):
            seg_ok = False
        seg_aplicada = info.get("segmentacion_aplicada")
        if not isinstance(seg_aplicada, bool):
            seg_aplicada = seg_ok

        info["ok"] = bool(ok)
        info["segmentacion_ok"] = bool(seg_ok)
        info["segmentacion_aplicada"] = bool(seg_aplicada)
        info["estado"] = "COMPLETADO" if info["ok"] else "PENDIENTE"
        info["error"] = str(info.get("error", ""))[:500]
        info["segmentacion_error"] = str(info.get("segmentacion_error", ""))[:500]

        for seg in info.get("segmentos", {}).values():
            seg_ok_s = seg.get("ok")
            if not isinstance(seg_ok_s, bool):
                seg_ok_s = seg.get("estado") == "COMPLETADO"
            if seg.get("error"):
                seg_ok_s = False
            seg["ok"] = bool(seg_ok_s)
            seg["estado"] = "COMPLETADO" if seg["ok"] else "PENDIENTE"
            seg["error"] = str(seg.get("error", ""))[:500]

        return info != before

    def get_unidad(self, unidad_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self.datos.get("unidades", {}).get(unidad_id)

    def promover_unidades_completadas_desde_json(
        self,
        carpeta_salida: Path | None = None,
        unidades_inv: list[dict[str, Any]] | None = None,
    ) -> bool:
        carpeta = Path(carpeta_salida) if carpeta_salida else self.ruta.parent
        mapa_inv = {u["unidad_id"]: u for u in (unidades_inv or [])}
        changed = False

        for uid, info in self.datos.get("unidades", {}).items():
            if mapa_inv and uid not in mapa_inv:
                continue
            if mapa_inv and info.get("sha256_staging") != mapa_inv[uid].get("sha256_staging"):
                continue
            segs = info.get("segmentos", {})

            for seg in segs.values():
                if seg.get("error"):
                    continue
                json_rel = str(seg.get("json_rel") or "").strip()
                if json_rel and (carpeta / json_rel).exists():
                    if seg.get("ok") is not True:
                        seg["ok"] = True
                        changed = True

            if segs and not info.get("error"):
                if all(seg.get("ok") is True for seg in segs.values()):
                    if info.get("ok") is not True:
                        info["ok"] = True
                        changed = True
                    if not info.get("segmentacion_aplicada") or not info.get("segmentacion_ok"):
                        info["segmentacion_aplicada"] = True
                        info["segmentacion_ok"] = True
                        info["segmentacion_error"] = ""
                        changed = True

            if info.get("ok") is not True and not info.get("error"):
                json_rel = str(info.get("json_rel") or "").strip()
                if json_rel and (carpeta / json_rel).exists():
                    info["ok"] = True
                    changed = True

        if changed:
            self._normalizar_datos()
            self.guardar()
        return changed

    def sincronizar_unidades_activas(self, unidades_inventario: list[dict[str, Any]]) -> None:
        """Elimina rastros obsoletos si una unidad desapareció del inventario (evita PARCIAL eterno)."""
        with self._lock:
            ids_vigentes = {u["unidad_id"] for u in unidades_inventario}
            unidades = self.datos.setdefault("unidades", {})
            obsoletas = [uid for uid in unidades if uid not in ids_vigentes]
            if obsoletas:
                for uid in obsoletas:
                    del unidades[uid]
                self.guardar()

    def unidades_pendientes(self, unidades_inventario: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        """Retorna (pendientes, ya_ok) comparando checklist booleano Y sha256_staging para detectar cambios."""
        with self._lock:
            pendientes = []
            ya_ok = 0
            for unidad in unidades_inventario:
                uid = unidad["unidad_id"]
                info = self.get_unidad(uid)
                if info and info.get("ok") is True and info.get("sha256_staging") == unidad.get("sha256_staging"):
                    ya_ok += 1
                else:
                    pendientes.append(unidad)
            return pendientes, ya_ok

    def actualizar_unidad(self, unidad_id: str, persistir: bool = True, **campos: Any) -> None:
        campos.pop("persist", None)
        with self._lock:
            unidades = self.datos.setdefault("unidades", {})
            info = unidades.setdefault(unidad_id, {})
            before = dict(info)
            info.update(campos)
            changed = info != before
            if self._normalizar_unidad(info):
                changed = True
            if persistir and changed:
                self.guardar()

    def registrar_segmentacion_compilado(
        self,
        unidad_id: str,
        segmentos_plan: list[dict[str, Any]],
        persistir: bool = True,
    ) -> None:
        """Inicializa el rastreo individual por segmento para evitar re-segmentar al reintentar fallos parciales."""
        with self._lock:
            u = self.datos.setdefault("unidades", {}).setdefault(unidad_id, {})
            self._normalizar_unidad(u)
            u["segmentacion"] = "COMPLETADO"
            u["segmentacion_error"] = ""
            u["segmentacion_ok"] = True
            u["segmentacion_aplicada"] = True
            u["total_segmentos"] = len(segmentos_plan)
            segs = u.setdefault("segmentos", {})
            for seg in segmentos_plan:
                seg_id = seg["segmento_id"]
                seg_info = segs.get(seg_id, {})
                if seg_id not in segs or not seg_info.get("ok"):
                    segs[seg_id] = {
                        "segmento_id": seg_id,
                        "pagina_inicio_local": seg["pagina_inicio"],
                        "pagina_fin_local": seg["pagina_fin"],
                        "rango_global_inicio": seg["rango_global_inicio"],
                        "rango_global_fin": seg["rango_global_fin"],
                        "id_sugerido": seg["id_documento"],
                        "tipo_sugerido": seg["tipo_documento"],
                        "estado": "PENDIENTE",
                        "ok": False,
                        "json_rel": "",
                        "error": "",
                    }
            if persistir:
                self.guardar()

    def _normalizar_segmento(self, seg: dict[str, Any]) -> bool:
        before = dict(seg)
        ok = seg.get("ok")
        if not isinstance(ok, bool):
            ok = seg.get("estado") == "COMPLETADO"
        if seg.get("estado") == "COMPLETADO" and not seg.get("error") and ok is not True:
            ok = True
        if seg.get("error"):
            ok = False
        seg["ok"] = bool(ok)
        seg["estado"] = "COMPLETADO" if seg["ok"] else "PENDIENTE"
        seg["error"] = str(seg.get("error", ""))[:500]
        return seg != before

    def actualizar_segmento(
        self,
        unidad_id: str,
        segmento_id: str,
        persistir: bool = True,
        **campos: Any,
    ) -> None:
        campos.pop("persist", None)
        with self._lock:
            segs = self.datos.setdefault("unidades", {}).setdefault(unidad_id, {}).setdefault("segmentos", {})
            seg = segs.setdefault(segmento_id, {})
            before = dict(seg)
            seg.update(campos)
            if campos.get("ok") is True or (campos.get("estado") == "COMPLETADO" and not campos.get("error")):
                seg["ok"] = True
            changed = seg != before
            if self._normalizar_segmento(seg):
                changed = True
            if persistir and changed:
                self.guardar()

    def compilados_pendientes_segmentacion(self, unidades_inventario: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Unidades clasificadas como 'compilado' cuya segmentación aún no generó el plan de segmentos."""
        with self._lock:
            mapa_inv = {u["unidad_id"]: u for u in unidades_inventario}
            resultado = []
            for uid, info in self.datos.get("unidades", {}).items():
                if (
                    info.get("ok") is True
                    and info.get("tipo_documento") == "compilado"
                    and uid in mapa_inv
                    and (not info.get("segmentacion_aplicada") or not info.get("segmentacion_ok"))
                ):
                    resultado.append(mapa_inv[uid])
            return resultado

    def segmentos_pendientes_verificacion(self, unidades_inventario: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Retorna únicamente los segmentos individuales pendientes/fallidos (sin re-segmentar los OK)."""
        with self._lock:
            mapa_inv = {u["unidad_id"]: u for u in unidades_inventario}
            pendientes = []
            for uid, info in self.datos.get("unidades", {}).items():
                if (
                    info.get("ok") is True
                    and info.get("tipo_documento") == "compilado"
                    and info.get("segmentacion_aplicada")
                    and info.get("segmentacion_ok")
                    and uid in mapa_inv
                ):
                    unidad_inv = mapa_inv[uid]
                    for seg_id, seg_info in info.get("segmentos", {}).items():
                        if seg_info.get("ok") is not True:
                            pendientes.append((unidad_inv, seg_info))
            return pendientes

    def registrar_iteracion(
        self,
        resultado: str,
        procesados: int,
        exitosos: int,
        fallidos: int,
        motivo: str = "",
    ) -> None:
        with self._lock:
            self.datos.setdefault("iteraciones", []).append({
                "numero": len(self.datos["iteraciones"]) + 1,
                "fecha": datetime.now().isoformat(timespec="seconds"),
                "resultado": resultado,
                "unidades_procesadas": procesados,
                "unidades_exitosas": exitosos,
                "unidades_fallidas": fallidos,
                "motivo": motivo[:500],
            })
            self.guardar()

    def resumen(self) -> tuple[int, int, int, int]:
        """Retorna (unidades_ok, unidades_error, segmentos_pendientes, total_unidades)."""
        with self._lock:
            unidades = self.datos.get("unidades", {})
            ok = sum(1 for v in unidades.values() if v.get("ok") is True)
            fail = sum(1 for v in unidades.values() if v.get("ok") is not True)
            seg_pend = 0
            for v in unidades.values():
                if v.get("ok") is True and v.get("tipo_documento") == "compilado":
                    if not v.get("segmentacion_aplicada") or not v.get("segmentacion_ok"):
                        seg_pend += 1
                    else:
                        seg_pend += sum(1 for s in v.get("segmentos", {}).values() if s.get("ok") is not True)
            return ok, fail, seg_pend, len(unidades)

    def reconstruir_desde_jsons(self, unidades_inventario: list[dict[str, Any]]) -> int:
        """Migración limpia desde JSONs existentes sin bug 'migradas' ni falsos compilados completos."""
        with self._lock:
            carpeta = self.ruta.parent
            if not carpeta.exists():
                return 0
            mapa_por_uid = {u["unidad_id"]: u for u in unidades_inventario}
            unidades = self.datos.setdefault("unidades", {})
            migradas = 0
            for json_path in sorted(carpeta.glob("*.json")):
                if json_path.name.startswith(("0_", "_")):
                    continue
                try:
                    data = json.loads(json_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                uid = data.get("unidad_id")
                if not uid or uid not in mapa_por_uid:
                    continue

                info = unidades.setdefault(uid, {})
                if data.get("es_segmento"):
                    seg_id = data.get("segmento_id")
                    if seg_id:
                        info["segmentacion_aplicada"] = True
                        info["segmentacion_ok"] = True
                        seg = info.setdefault("segmentos", {}).setdefault(seg_id, {})
                        seg.update({
                            "segmento_id": seg_id,
                            "estado": "COMPLETADO",
                            "ok": True,
                            "json_rel": json_path.name,
                            "error": "",
                        })
                        self._normalizar_segmento(seg)
                        migradas += 1
                elif not info.get("ok"):
                    self.actualizar_unidad(
                        uid,
                        persistir=False,
                        ok=True,
                        estado="COMPLETADO",
                        error="",
                        sha256_staging=mapa_por_uid[uid].get("sha256_staging", ""),
                        tipo_documento=data.get("tipo_documento", ""),
                        id_documento=data.get("id_documento"),
                        fiabilidad=data.get("fiabilidad", 0.0),
                        json_rel=json_path.name,
                        migrado=True,
                    )
                    migradas += 1
            if migradas:
                self.registrar_iteracion("MIGRADO", migradas, migradas, 0, "Reconstrucción desde JSONs")
            else:
                self.guardar()
            return migradas
