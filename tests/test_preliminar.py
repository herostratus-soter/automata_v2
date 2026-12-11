"""Pruebas de pre-evaluación determinista (0 IA): descubrimiento, magic bytes, GS y split 3-partes."""

import hashlib
from pathlib import Path

import pandas as pd
import pypdf
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, NumberObject, StreamObject
from PIL import Image

from automata_v2.config import cargar_config
from automata_v2.preparacion.preliminar import (
    calcular_rangos_division,
    descubrir_expedientes,
    detectar_magic,
    ejecutar_preliminar,
)
from automata_v2.tests.helpers import escribir_reglas, filas_reglas_minimas


def _crear_pdf(ruta: Path, paginas: int = 1, password: str | None = None, dirty_prefix: bytes = b"") -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    w = pypdf.PdfWriter()
    for i in range(paginas):
        w.add_blank_page(width=595, height=842)
    if password is not None:
        w.encrypt(password)
    with open(ruta, "wb") as f:
        w.write(f)
    if dirty_prefix:
        raw = ruta.read_bytes()
        ruta.write_bytes(dirty_prefix + raw)


def _crear_pdf_imagen_raw(ruta: Path, raw_pixels: bytes) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    w = PdfWriter()
    w.add_blank_page(width=300, height=300)
    page = w.pages[0]

    img = StreamObject()
    img.set_data(raw_pixels)
    img.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(300),
        NameObject("/Height"): NumberObject(300),
        NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
        NameObject("/BitsPerComponent"): NumberObject(8),
    })

    content = StreamObject()
    content.set_data(b"q 300 0 0 300 0 0 cm /Im0 Do Q")

    img_ref = w._add_object(img)
    content_ref = w._add_object(content)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): img_ref}),
    })
    page[NameObject("/Contents")] = content_ref

    with open(ruta, "wb") as f:
        w.write(f)


def test_descubrimiento_ppt_profundidades_y_duplicados(tmp_path: Path):
    origen = tmp_path / "origen"
    # Profundidad 2
    p2 = origen / "CLIENTE_A" / "100111222 PEDRO PEREZ"
    _crear_pdf(p2 / "doc.pdf", 1)

    # Profundidad 3 con PPT y espacio al final
    p3_ppt = origen / "ASESOR_1" / "CLIENTE_B" / "PPT 5922826 FERNANDEZ EDIXON "
    _crear_pdf(p3_ppt / "doc.pdf", 1)

    # Profundidad 4
    p4 = origen / "LOTE_X" / "ASESOR_2" / "CLIENTE_C" / "1045725257 DEYANIRA ARRIETA"
    _crear_pdf(p4 / "doc.pdf", 1)

    # Cédula duplicada en otro asesor/cliente
    p3_dup = origen / "ASESOR_3" / "CLIENTE_D" / "1045725257 DEYANIRA ARRIETA"
    _crear_pdf(p3_dup / "doc.pdf", 1)

    # Carpeta vacía
    (origen / "ASESOR_4" / "CLIENTE_E" / "99999999 VACIA").mkdir(parents=True)

    exps = descubrir_expedientes(origen)
    assert len(exps) == 5
    keys = {e["expediente_key"] for e in exps}
    assert len(keys) == 5  # Cero colisiones entre las cédulas duplicadas

    by_id = [e for e in exps if e["id_sujeto"] == "1045725257"]
    assert len(by_id) == 2
    assert all("CEDULA_DUPLICADA" in e["anomalias_carpeta"] for e in by_id)

    ppt_exp = next(e for e in exps if e["id_sujeto"] == "5922826")
    assert ppt_exp["tipo_id"] == "PPT"
    assert "ESPACIO_BORDE" in ppt_exp["anomalias_carpeta"]

    vacia = next(e for e in exps if e["id_sujeto"] == "99999999")
    assert "CARPETA_VACIA" in vacia["anomalias_carpeta"]


def test_calculo_division_tres_partes_y_general():
    cfg = cargar_config(split_pages_max=44, split_tok_max=85_000, split_mb_max=28.0)

    # Debajo del umbral -> completo
    r_ok = calcular_rangos_division(total_paginas=20, text_chars=1000, size_mb=1.0, cfg=cfg)
    assert len(r_ok) == 1 and r_ok[0]["rol_split"] == "completo"

    # Caso 46 páginas -> 3 partes exactas: 1..23, 24..46, puente 11..35
    r_3 = calcular_rangos_division(total_paginas=46, text_chars=90_000, size_mb=2.5, cfg=cfg)
    assert len(r_3) == 3
    assert (r_3[0]["inicio"], r_3[0]["fin"]) == (1, 23)
    assert (r_3[1]["inicio"], r_3[1]["fin"]) == (24, 46)
    assert (r_3[2]["inicio"], r_3[2]["fin"]) == (11, 35)
    assert r_3[2]["inicio"] <= 23 < r_3[2]["fin"]  # puente cubre el corte medio

    # Caso extremo futuro 100 páginas -> n_bloques >= 3 + puentes
    r_n = calcular_rangos_division(total_paginas=100, text_chars=10_000, size_mb=5.0, cfg=cfg)
    assert len(r_n) >= 5  # >=3 bloques + >=2 puentes


def test_preliminar_no_muta_originales_y_genera_ods(tmp_path: Path):
    origen = tmp_path / "origen"
    work = tmp_path / "work"
    exp_dir = origen / "ASESOR" / "CLIENTE" / "84450600 DE LEON"

    # 1. PDF con extensión corrupta .arl + contraseña vacía ""
    arch_arl = exp_dir / "16.ARL"
    _crear_pdf(arch_arl, paginas=2, password="")

    # 2. PDF con contraseña igual a la cédula + cabecera sucia @6
    arch_id = exp_dir / "9.CESANTIAS.pdf"
    _crear_pdf(arch_id, paginas=1, password="84450600", dirty_prefix=b"\r\n\r\n\r\n")

    # 3. Imagen JPEG disfrazada como .png
    img_falsa = exp_dir / "foto.png"
    img_falsa.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 64), color="red").save(img_falsa, format="JPEG")

    # 4. Archivo HTML falso con extensión .pdf (no debe enviarse a IA)
    html_falso = exp_dir / "Diploma_roto.pdf"
    html_falso.write_bytes(b"<!DOCTYPE html><html>error portal</html>")

    # 5. Archivo vacío 0 bytes
    vacio = exp_dir / "vacio.pdf"
    vacio.write_bytes(b"")

    # 6. PDF grande de 12 páginas disparando división (umbral ajustado en cfg test)
    pdf_largo = exp_dir / "compilado_largo.pdf"
    _crear_pdf(pdf_largo, paginas=12)

    hashes_antes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in exp_dir.iterdir()}

    reglas = escribir_reglas(work / origen.name / "reglas.ods", filas_reglas_minimas())
    cfg = cargar_config(
        ruta_origen=origen,
        ruta_base_work=work,
        ruta_ods_reglas=reglas,
        split_pages_max=10,
        gs_trigger_min_mb=999.0,  # evitar gs innecesario en PDFs en blanco; se prueba abajo directo
    )
    assert cfg.ruta_work == cfg.ruta_auditoria
    assert cfg.ruta_auditoria == work / origen.name

    inv = ejecutar_preliminar(cfg, exportar_ods=True)

    # Verificar que los originales NO fueron alterados (ni siquiera in-place unlock!)
    hashes_despues = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in exp_dir.iterdir()}
    assert hashes_antes == hashes_despues
    assert detectar_magic(arch_id).startswith("PDF_DIRTY_HEADER@6")

    exp_res = next(iter(inv["expedientes"].values()))
    origs = {a["nombre_original"]: a for a in exp_res["archivos_originales"]}
    assert origs["16.ARL"]["estado_preliminar"] == "LISTO"
    assert "RENOMBRADO_POR_MAGIC" in origs["16.ARL"]["acciones"]
    assert "DESBLOQUEADO_EMPTY" in origs["16.ARL"]["acciones"]

    assert origs["9.CESANTIAS.pdf"]["estado_preliminar"] == "LISTO"
    assert "HEADER_REPARADO@6" in origs["9.CESANTIAS.pdf"]["acciones"]
    assert "DESBLOQUEADO_ID" in origs["9.CESANTIAS.pdf"]["acciones"]

    assert origs["foto.png"]["estado_preliminar"] == "LISTO"
    assert "RENOMBRADO_POR_MAGIC" in origs["foto.png"]["acciones"]

    assert origs["Diploma_roto.pdf"]["estado_preliminar"] == "FORMATO_NO_SOPORTADO"
    assert origs["vacio.pdf"]["estado_preliminar"] == "ARCHIVO_VACIO"
    assert origs["compilado_largo.pdf"]["es_dividido"] is True
    assert len(origs["compilado_largo.pdf"]["unidades_ia"]) == 3  # 1..6, 7..12, 3..9

    # Validar los checklists humanos generados.
    checklist_lote = cfg.ruta_salida_json / "checklist_humano_expedientes.ods"
    checklist_carpeta = cfg.ruta_salida_json / exp_res["expediente_key"] / "checklist_humano.ods"
    assert checklist_lote.exists()
    assert checklist_carpeta.exists()

    xls_lote = pd.ExcelFile(checklist_lote, engine="odf")
    assert set(xls_lote.sheet_names) == {"Checklist"}
    df_lote = pd.read_excel(checklist_lote, sheet_name="Checklist", engine="odf")
    assert set(df_lote.columns) == {"expediente_key", "persona", "estado", "detalle"}

    persona = exp_res.get("nombre_sujeto") or exp_res.get("nombre_del_contratado") or exp_res.get("carpeta_nombre_original")
    assert persona
    assert any(str(x) == str(persona) for x in df_lote["persona"])

    xls_carpeta = pd.ExcelFile(checklist_carpeta, engine="odf")
    assert set(xls_carpeta.sheet_names) == {"Checklist"}
    df_carpeta = pd.read_excel(checklist_carpeta, sheet_name="Checklist", engine="odf")
    assert set(df_carpeta.columns) == {"documento", "archivo", "está", "evaluado_correctamente", "error"}

    assert any("Diploma_roto.pdf" in str(x) for x in df_carpeta["archivo"])
    assert any("FORMATO_NO_SOPORTADO" in str(x) for x in df_carpeta["documento"])
    assert any(str(x) == "NO" for x in df_carpeta["evaluado_correctamente"])


def test_compresion_ghostscript_real_conserva_paginas(tmp_path: Path):
    """Ejecuta Ghostscript real sobre un PDF generado y valida integridad de páginas."""
    origen = tmp_path / "origen"
    work = tmp_path / "work"
    exp_dir = origen / "A" / "B" / "123456 SUJETO GS"
    pdf_path = exp_dir / "pesado.pdf"
    # Insertar una imagen sin compresión dentro de un PDF para que GS pueda encoger >10%
    raw_pixels = bytes(i % 256 for i in range(300 * 300 * 3))
    _crear_pdf_imagen_raw(pdf_path, raw_pixels)

    cfg = cargar_config(ruta_origen=origen, ruta_work=work, gs_trigger_min_mb=0.05)
    inv = ejecutar_preliminar(cfg, exportar_ods=False)
    exp = next(iter(inv["expedientes"].values()))
    arch = exp["archivos_originales"][0]
    assert arch["estado_preliminar"] == "LISTO"
    assert "COMPRIMIDO_GS_EBOOK" in arch["acciones"]
    u = exp["unidades_ia"][0]
    assert u["paginas"] == 1
    assert u["bytes_staging"] < arch["bytes_original"]


def test_preliminar_progreso_archivo(tmp_path: Path, monkeypatch) -> None:
    import automata_v2.preparacion.preliminar as preliminar_mod

    origen = tmp_path / "origen"
    base_work = tmp_path / "work"
    exp_dir = origen / "1045725257 PEDRO"
    exp_dir.mkdir(parents=True)
    _crear_pdf(exp_dir / "a.pdf", 1)
    _crear_pdf(exp_dir / "b.pdf", 1)

    cfg = cargar_config(
        ruta_origen=origen,
        ruta_base_work=base_work,
        progress_cada_archivos=1,
        hilos_preliminar=1,
    )

    mensajes: list[str] = []

    class FakeLog:
        def info(self, msg: str) -> None:
            mensajes.append(msg)

    monkeypatch.setattr(preliminar_mod, "log", FakeLog())
    monkeypatch.setattr(preliminar_mod, "progreso_preliminar", None)

    inv = ejecutar_preliminar(cfg, exportar_ods=False)
    exp = next(iter(inv["expedientes"].values()))
    key = exp["expediente_key"]

    assert any("[PRELIMINAR] ARCHIVO 1/2" in msg for msg in mensajes)
    assert any("[PRELIMINAR] ARCHIVO 2/2" in msg for msg in mensajes)
    assert any(f"[PRELIMINAR] CARPETA 1/1 | {key}" in msg for msg in mensajes)
    assert len(exp["archivos_originales"]) == 2
