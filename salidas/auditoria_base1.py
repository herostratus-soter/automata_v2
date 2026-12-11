"""Hoja de auditoría «BASE 1» generada a partir del Excel consolidado.

Entrada: ``<ANIO>_<MES>_contratacion_automata.xlsx`` (hoja ``contratados``),
es decir, lo que produce ``consolidar``. Salida: un ``.ods`` con una hoja
``BASE 1`` de columnas idénticas a la planilla manual de auditoría:

  - datos del contratado (tipo y número de documento, nombres, centro de costo,
    ciudad y fecha de ingreso tomadas del contrato);
  - una columna SI/NO por documento exigido;
  - tres columnas de observaciones (contratación, selección y formación) con
    los nombres de los documentos que faltan, o ``OK`` si no falta ninguno.

Todo el criterio vive en las tablas de este módulo (``VERIFICACIONES``,
``CURSOS_REQUERIDOS`` y los patrones de cliente): para cambiar qué tipo del
catálogo alimenta cada columna basta con editarlas.
"""

from __future__ import annotations

import logging
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from automata_v2.config import ConfigSistema
from automata_v2.salidas.consolidar import HOJA_CONTRATADOS, ruta_excel_consolidado


log = logging.getLogger("automata_v2")

HOJA_BASE1 = "BASE 1"

CONTRATACION, SELECCION, FORMACION = "CONTRATACION", "SELECCION", "FORMACION"

# Encabezados exactos de la planilla manual (incluye espacios finales y el «CEDULA» repetido).
ENCABEZADOS = [
    "TIPO DOCUMENTO", "CEDULA", "NOMBRES ", "CENTRO DE COSTO",
    "OBSERVACIONES DE CONTRATACION (DOCUMENTO PENDIENTE)",
    "OBSERVACIONES DE SELECCIÓN",
    "OBSERVACIONES DE FORMACION (DOCUMENTO PENDIENTE)",
    "CIUDAD", "FECHA DE INGRESO", "FECHA DE ENTREGA",
    "CONTRATO", "CEDULA", "FORMATO", "HV", "REFERENCIA P", "REFERENCIA L", "ESTUDIOS", "EPS", "AFP", "AFC",
    "BANCO", "POLICIA", "CONTRALORIA", "PROCURADURIA", "MEDICO INGRESO", "CURSOS ", "ARL",
    "CAJA DE COMPENSASION", "PRUEBAS ", "REFERENCIACION", "DATA CREDITO", "VISITA DOMICILIARIA", "BASES", "MANUAL",
]

# Clientes (centro de costo) a los que se les exige cada documento condicional.
# Para el resto la celda queda vacía, salvo que el documento exista (entonces «SI»).
CLIENTES_ESTUDIO_SEGURIDAD = ("TIGO", "BANCO DE BOGOTA", "CREDIMINUTO", "MOVISTAR")
CLIENTES_MANUAL_FUNCIONES = ("BANCO DE BOGOTA",)


@dataclass(frozen=True)
class Verificacion:
    """Una columna SI/NO: existe si está cualquiera de `tipos` (tipos de documento de reglas.ods)."""

    columna: str
    tipos: tuple[str, ...]
    etiqueta: str            # nombre con el que se reporta el faltante en las observaciones
    observacion: str         # CONTRATACION, SELECCION o FORMACION
    solo_clientes: tuple[str, ...] = ()  # vacío = se exige a todos


VERIFICACIONES = [
    Verificacion("CONTRATO", ("contrato_laboral",), "CONTRATO", CONTRATACION),
    Verificacion("CEDULA", ("documento_id",), "CEDULA", CONTRATACION),
    Verificacion("FORMATO", ("formatos_para_la_contratacion",), "FORMATO", CONTRATACION),
    Verificacion("HV", ("hoja_de_vida",), "HOJA DE VIDA", CONTRATACION),
    Verificacion("REFERENCIA P", ("referencia_personal",), "REFERENCIA PERSONAL", CONTRATACION),
    Verificacion("REFERENCIA L", ("referencia_laboral",), "REFERENCIA LABORAL", CONTRATACION),
    Verificacion("ESTUDIOS", ("estudios",), "ESTUDIOS", CONTRATACION),
    Verificacion("EPS", ("eps_o_adres",), "EPS", CONTRATACION),
    Verificacion("AFP", ("prensiones", "pension_y_cesantias"), "PENSION", CONTRATACION),
    Verificacion("AFC", ("cesantias", "pension_y_cesantias"), "CESANTIAS", CONTRATACION),
    Verificacion("BANCO", ("cuenta_bancaria",), "BANCO", CONTRATACION),
    Verificacion("POLICIA", ("antecedente_policia",), "POLICIA", CONTRATACION),
    Verificacion("CONTRALORIA", ("antecedente_contraloria",), "CONTRALORIA", CONTRATACION),
    Verificacion("PROCURADURIA", ("antecedente_procuraduria",), "PROCURADURIA", CONTRATACION),
    Verificacion("MEDICO INGRESO", ("examen_medico_ingreso",), "MEDICO INGRESO", CONTRATACION),
    Verificacion("ARL", ("arl",), "ARL", CONTRATACION),
    Verificacion("CAJA DE COMPENSASION", ("ccf",), "CAJA DE COMPENSACION", CONTRATACION),
    Verificacion("MANUAL", ("manual_de_funciones",), "MANUAL", CONTRATACION, CLIENTES_MANUAL_FUNCIONES),
    Verificacion("DATA CREDITO", ("informe_datacredito",), "DATA CREDITO", SELECCION, CLIENTES_ESTUDIO_SEGURIDAD),
    Verificacion("VISITA DOMICILIARIA", ("visita_domiciliaria",), "VISITA", SELECCION, CLIENTES_ESTUDIO_SEGURIDAD),
    Verificacion("BASES", ("informe_bases",), "BASES", SELECCION, CLIENTES_ESTUDIO_SEGURIDAD),
    Verificacion("PRUEBAS ", ("pruebas_psicotecnicas", "evaluaciones_plataforma"), "PRUEBA", SELECCION),
    Verificacion("REFERENCIACION", ("verificacion_referencias",), "REFERENCIACION", SELECCION),
]

# Columna «CURSOS »: SI solo si están todos los cursos exigidos; en observaciones de formación se
# nombra cada curso faltante, o «CURSOS» si no hay ninguno. El curso de cultura suele llegar
# clasificado como `curso_otro` (p. ej. «Inducción corporativa»), por eso ambos tipos lo cubren.
COLUMNA_CURSOS = "CURSOS "
CURSOS_REQUERIDOS = {
    "ETICA": ("curso_etica",),
    "CULTURA": ("curso_cultura", "curso_otro"),
}

TIPO_DOCUMENTO = {"PPT": "PT"}  # la planilla manual abrevia el Permiso por Protección Temporal como PT
SIN_EVALUAR = "SIN EVALUAR"


def ruta_auditoria_base1(cfg: ConfigSistema) -> Path:
    return cfg.ruta_salida_excel / f"{cfg.anio}-{cfg.mes}-AUDITORIA_automata.ods"


def _texto(valor: Any) -> str:
    return "" if valor is None or pd.isna(valor) else str(valor).strip()


def _normalizar(texto: str) -> str:
    sin_tildes = "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", sin_tildes).strip().upper()


def _existe(fila: dict[str, Any], tipos: tuple[str, ...]) -> bool:
    return any(_texto(fila.get(f"{tipo}_existe")).upper() == "SI" for tipo in tipos)


def _cedula(valor: Any) -> Any:
    txt = _texto(valor)
    # Número cuando es posible (como en la planilla manual); texto si perdería ceros iniciales.
    return int(txt) if txt.isdigit() and not txt.startswith("0") else txt


def _fecha_ingreso(valor: Any) -> str:
    """aaaammdd (formato de reglas.ods) -> m/d/aaaa (formato de la planilla manual)."""
    txt = _texto(valor)
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", txt)
    return f"{int(m.group(2))}/{int(m.group(3))}/{m.group(1)}" if m else txt


def construir_fila_base1(fila: dict[str, Any]) -> list[Any]:
    """Convierte una fila del Excel consolidado en una fila de la hoja BASE 1."""
    salida: dict[str, Any] = {}
    cliente = _texto(fila.get("cliente"))
    cliente_norm = _normalizar(cliente)
    evaluado = any(
        _texto(valor).upper() == "SI" for col, valor in fila.items() if str(col).endswith("_existe")
    )
    faltantes: dict[str, list[str]] = {CONTRATACION: [], SELECCION: [], FORMACION: []}

    if evaluado:
        for v in VERIFICACIONES:
            existe = _existe(fila, v.tipos)
            exigido = not v.solo_clientes or any(patron in cliente_norm for patron in v.solo_clientes)
            salida[v.columna] = "SI" if existe else ("NO" if exigido else "")
            if exigido and not existe:
                faltantes[v.observacion].append(v.etiqueta)

        cursos_faltantes = [etq for etq, tipos in CURSOS_REQUERIDOS.items() if not _existe(fila, tipos)]
        salida[COLUMNA_CURSOS] = "NO" if cursos_faltantes else "SI"
        if len(cursos_faltantes) == len(CURSOS_REQUERIDOS):
            cursos_faltantes = ["CURSOS"]
        faltantes[FORMACION] = cursos_faltantes

    def _observacion(grupo: str) -> str:
        return (", ".join(faltantes[grupo]) or "OK") if evaluado else SIN_EVALUAR

    tipo_id = _texto(fila.get("tipo_id")).upper()
    datos = [
        TIPO_DOCUMENTO.get(tipo_id, tipo_id if tipo_id != "SIN_PATRON" else ""),
        _cedula(fila.get("numero de identidad del contratado")),
        _texto(fila.get("nombre del contratado")),
        cliente,
        _observacion(CONTRATACION),
        _observacion(SELECCION),
        _observacion(FORMACION),
        _texto(fila.get("contrato_laboral_ciudad")),
        _fecha_ingreso(fila.get("contrato_laboral_fecha")),
        "",  # FECHA DE ENTREGA: la registra la persona que audita
    ]
    # Las 10 primeras columnas son datos; el resto son verificaciones, en el orden de ENCABEZADOS.
    return datos + [salida.get(columna, "") for columna in ENCABEZADOS[len(datos):]]


def generar_auditoria_base1(cfg: ConfigSistema, ruta_consolidado: Path | None = None) -> dict[str, Any]:
    """Lee el Excel consolidado y escribe el .ods de auditoría con la hoja BASE 1."""
    cfg.asegurar_directorios()
    origen = Path(ruta_consolidado) if ruta_consolidado else ruta_excel_consolidado(cfg)
    if not origen.exists():
        raise FileNotFoundError(f"No existe {origen}. Ejecuta primero: python main.py consolidar")

    df = pd.read_excel(origen, sheet_name=HOJA_CONTRATADOS, dtype=str)
    filas = [construir_fila_base1(fila) for fila in df.to_dict(orient="records")]

    destino = ruta_auditoria_base1(cfg)
    tmp = destino.with_name(f".{destino.stem}.tmp.{os.getpid()}.ods")
    with pd.ExcelWriter(tmp, engine="odf") as writer:
        # Encabezado como primera fila de datos: pandas no admite dos columnas llamadas «CEDULA».
        pd.DataFrame([ENCABEZADOS, *filas]).to_excel(writer, sheet_name=HOJA_BASE1, index=False, header=False)
    os.replace(tmp, destino)

    i_contr, i_sel, i_form = 4, 5, 6
    sin_evaluar = sum(1 for f in filas if f[i_contr] == SIN_EVALUAR)
    resumen = {
        "ruta_ods": str(destino),
        "origen": str(origen),
        "hoja": HOJA_BASE1,
        "total_expedientes": len(filas),
        "sin_evaluar": sin_evaluar,
        "contratacion_ok": sum(1 for f in filas if f[i_contr] == "OK"),
        "seleccion_ok": sum(1 for f in filas if f[i_sel] == "OK"),
        "formacion_ok": sum(1 for f in filas if f[i_form] == "OK"),
    }
    log.info(
        f"[AUDITORIA] {len(filas)} expedientes -> {destino} | sin evaluar={sin_evaluar} "
        f"OK contratación={resumen['contratacion_ok']} selección={resumen['seleccion_ok']} "
        f"formación={resumen['formacion_ok']}"
    )
    return resumen
