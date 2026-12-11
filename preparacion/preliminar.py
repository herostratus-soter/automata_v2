"""Pre-evaluación determinista de documentos (0 llamadas a IA).

Operaciones sobre copia espejo en staging (NUNCA modifica los originales en RUTA_ORIGEN):
  1. Descubrimiento tolerante de expedientes (CC, PPT/CE/TI/PAS, profundidades 2..4+, .strip()).
  2. Detección binaria por magic bytes (ignora extensiones corruptas o faltantes).
  3. Saneamiento: reparación de headers con offset (@N), HEIC->JPG, Office->PDF.
  4. Desbloqueo de PDFs en cascada ("" -> id_sujeto -> dígitos en nombre -> Ghostscript fallback).
  5. Compresión Ghostscript dirigida por percentiles (size>=5MB o >=2MB con >=1MB/pág).
  6. División en 3 partes solapadas [1..P//2], [P//2+1..P], [P//4..P-P//4] (y N>=3 generalizado)
     sobre p98.3+ (>85K tokens o >44 págs o >28MB post-compresión).
  7. Emisión: preliminar_inventario.json + checklists humanos .ods.
"""

from __future__ import annotations

import hashlib
import logging
import math
import multiprocessing
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

import pypdf
from PIL import Image, ImageOps

from automata_v2.config import ConfigSistema
from automata_v2.nucleo.persistencia import escritura_atomica_json
from automata_v2.nucleo.registro import duracion
from automata_v2.salidas.humano_ods import generar_checklist_humano_lote


logging.getLogger("pypdf").setLevel(logging.CRITICAL)
log = logging.getLogger("automata_v2")

ARCHIVOS_SISTEMA_IGNORAR = {"thumbs.db", ".ds_store", "desktop.ini"}

progreso_preliminar: "ProgresoPreliminar | None" = None


class ProgresoPreliminar:
    """Contador thread/process-safe para progreso de la fase preliminar."""

    def __init__(self, total_carpetas: int, total_archivos: int, cada_archivo: int = 1) -> None:
        self.total_carpetas = int(total_carpetas)
        self.total_archivos = int(total_archivos)
        self.cada_archivo = max(0, int(cada_archivo))
        self.lock = multiprocessing.Lock()
        self.archivos_procesados = multiprocessing.Value("q", 0)
        self.carpetas_procesadas = multiprocessing.Value("q", 0)

    def iniciar_carpeta(self, expediente_key: str, archivos: int) -> None:
        with self.lock:
            self.carpetas_procesadas.value += 1
            carpeta_valor = self.carpetas_procesadas.value
        log.info(
            f"[PRELIMINAR] CARPETA {carpeta_valor}/{self.total_carpetas} | "
            f"{expediente_key} | iniciada | archivos={archivos}"
        )

    def terminar_carpeta(self, expediente_key: str, archivos: int, unidades_ia: int) -> None:
        with self.lock:
            carpeta_valor = self.carpetas_procesadas.value
        log.info(
            f"[PRELIMINAR] CARPETA {carpeta_valor}/{self.total_carpetas} | "
            f"{expediente_key} | terminada | archivos={archivos} | unidades_ia={unidades_ia}"
        )

    def registrar_archivo(
        self,
        expediente_key: str,
        idx: int,
        nombre_original: str,
        estado_preliminar: str,
    ) -> None:
        with self.lock:
            self.archivos_procesados.value += 1
            archivo_valor = self.archivos_procesados.value
            carpeta_valor = self.carpetas_procesadas.value
            should_log = self.cada_archivo > 0 and (
                archivo_valor == self.total_archivos or archivo_valor % self.cada_archivo == 0
            )
        if should_log:
            log.info(
                f"[PRELIMINAR] ARCHIVO {archivo_valor}/{self.total_archivos} | "
                f"CARPETA {carpeta_valor}/{self.total_carpetas} | "
                f"{expediente_key} | {idx} {nombre_original} | {estado_preliminar}"
            )


# -------------------------- UTILIDADES DE IDENTIFICACIÓN Y TEXTO --------------------------

def _slug(texto: str, max_len: int = 18) -> str:
    limpio = re.sub(r"[^A-Za-z0-9]+", "_", texto.strip()).strip("_")
    return (limpio[:max_len] or "NA")


def sha256_archivo(ruta: Path) -> str:
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parsear_identidad_carpeta(nombre_carpeta: str) -> tuple[str, str, str, list[str]]:
    """Extrae (tipo_id, id_sujeto, nombre_sujeto, anomalias) de un nombre de carpeta."""
    anomalias: list[str] = []
    limpio = nombre_carpeta.strip()
    if limpio != nombre_carpeta:
        anomalias.append("ESPACIO_BORDE")

    # Caso 1: Cédula / dígitos al inicio (>= 6 dígitos)
    m_num = re.match(r"^(\d{6,})(.*)$", limpio)
    if m_num:
        id_suj = m_num.group(1)
        nombre = m_num.group(2).strip(" -_.") or limpio
        return "CC", id_suj, nombre, anomalias

    # Caso 2: Prefijos explícitos (PPT, CE, TI, PAS)
    m_pref = re.match(r"^(PPT|CE|TI|PAS)\s*[-:.]?\s*(\d{5,})(.*)$", limpio, re.IGNORECASE)
    if m_pref:
        tipo = m_pref.group(1).upper()
        id_suj = m_pref.group(2)
        nombre = m_pref.group(3).strip(" -_.") or limpio
        anomalias.append(f"PREFIJO_{tipo}")
        return tipo, id_suj, nombre, anomalias

    # Caso 3: Sin patrón reconocible -> NO se descarta la carpeta
    anomalias.append("SIN_ID_EN_NOMBRE")
    return "SIN_PATRON", "SIN_ID", limpio or "SIN_NOMBRE", anomalias


def extraer_jerarquia_ruta(rel_path: Path) -> dict[str, Any]:
    """Determina asesor, cliente, lote_grupo y clave única desde la profundidad real."""
    parts = rel_path.parts
    profundidad = len(parts)

    if profundidad == 1:
        lote_grupo, asesor, cliente, carp = "", "SIN_ASESOR", "SIN_CLIENTE", parts[0]
    elif profundidad == 2:
        lote_grupo, asesor, cliente, carp = "", "SIN_ASESOR", parts[0], parts[1]
    elif profundidad == 3:
        lote_grupo, asesor, cliente, carp = "", parts[0], parts[1], parts[2]
    else:
        lote_grupo = "/".join(parts[:-3])
        asesor, cliente, carp = parts[-3], parts[-2], parts[-1]

    tipo_id, id_sujeto, nombre_sujeto, anomalias = parsear_identidad_carpeta(carp)
    if profundidad != 3:
        anomalias.append(f"PROFUNDIDAD_{profundidad}")

    hash8 = hashlib.sha1(rel_path.as_posix().encode("utf-8")).hexdigest()[:8]
    expediente_key = f"{id_sujeto}__{_slug(asesor)}__{_slug(cliente)}__{hash8}"

    return {
        "expediente_key": expediente_key,
        "id_sujeto": id_sujeto,
        "tipo_id": tipo_id,
        "nombre_sujeto": nombre_sujeto,
        "lote_grupo": lote_grupo,
        "asesor": asesor.strip(),
        "cliente": cliente.strip(),
        "carpeta_nombre_original": carp,
        "profundidad": profundidad,
        "ruta_relativa": rel_path.as_posix(),
        "anomalias_carpeta": anomalias,
    }


def _es_archivo_sistema(nombre: str) -> bool:
    low = nombre.lower()
    return low in ARCHIVOS_SISTEMA_IGNORAR or low.startswith(("~$", "._"))


# -------------------------- DESCUBRIMIENTO ROBUSTO --------------------------

def descubrir_expedientes(
    ruta_origen: Path,
    solo_carpeta: Path | None = None,
) -> list[dict[str, Any]]:
    """Recorre ruta_origen sin asumir profundidad fija=3 ni prefijo numérico obligatorio."""
    ruta_origen = Path(ruta_origen).resolve()
    base_scan = Path(solo_carpeta).resolve() if solo_carpeta else ruta_origen

    expedientes: list[dict[str, Any]] = []
    carpetas_vacias: list[dict[str, Any]] = []

    if base_scan != ruta_origen:
        # Escaneo focalizado en una sola carpeta de expediente
        rel = base_scan.relative_to(ruta_origen)
        archivos = sorted(
            p.resolve() for p in base_scan.rglob("*") if p.is_file()
        )
        meta = extraer_jerarquia_ruta(rel)
        meta["ruta_original"] = str(base_scan)
        meta["archivos_paths"] = archivos
        if not archivos:
            meta["anomalias_carpeta"].append("CARPETA_VACIA")
        expedientes.append(meta)
        return expedientes

    # Recorrido jerárquico evitando doble procesamiento cuando un padre agrupa subcarpetas persona
    candidatas_dir: list[Path] = []
    for root, dirs, files in os.walk(ruta_origen, topdown=True):
        dirs.sort()
        files.sort()
        root_p = Path(root)
        if root_p == ruta_origen:
            continue

        rel = root_p.relative_to(ruta_origen)
        files_reales = [root_p / f for f in files if not _es_archivo_sistema(f)]

        if not dirs and not files_reales:
            if len(rel.parts) >= 2:
                meta = extraer_jerarquia_ruta(rel)
                meta["ruta_original"] = str(root_p)
                meta["archivos_paths"] = []
                meta["anomalias_carpeta"].append("CARPETA_VACIA")
                carpetas_vacias.append(meta)
            continue

        if not dirs and files_reales:
            candidatas_dir.append(root_p)
            continue

        # Tiene archivos y también subcarpetas: decidir si root_p es un expediente con subcarpetas auxiliares
        # o si las subcarpetas son a su vez expedientes distintos.
        tipo_id_padre, _, _, _ = parsear_identidad_carpeta(root_p.name)
        if tipo_id_padre in ("CC", "PPT", "CE", "TI", "PAS"):
            candidatas_dir.append(root_p)
            dirs[:] = []  # Absorbe los subdirectorios dentro del mismo expediente
        elif files_reales:
            candidatas_dir.append(root_p)

    for carpeta_p in sorted(set(candidatas_dir)):
        rel = carpeta_p.relative_to(ruta_origen)
        archivos = sorted(
            p.resolve()
            for p in carpeta_p.rglob("*")
            if p.is_file()
        )
        meta = extraer_jerarquia_ruta(rel)
        meta["ruta_original"] = str(carpeta_p)
        meta["archivos_paths"] = archivos
        expedientes.append(meta)

    expedientes.extend(carpetas_vacias)

    # Marcar colisiones de cédula entre carpetas distintas
    conteo_ids: dict[str, int] = {}
    for exp in expedientes:
        uid = exp["id_sujeto"]
        if uid != "SIN_ID":
            conteo_ids[uid] = conteo_ids.get(uid, 0) + 1
    for exp in expedientes:
        if conteo_ids.get(exp["id_sujeto"], 0) > 1:
            if "CEDULA_DUPLICADA" not in exp["anomalias_carpeta"]:
                exp["anomalias_carpeta"].append("CEDULA_DUPLICADA")

    return expedientes


# -------------------------- INSPECCIÓN BINARIA (MAGIC BYTES) --------------------------

def detectar_magic(ruta_archivo: Path) -> str:
    """Identifica el tipo binario real leyendo los primeros 4KB (nunca confía en la extensión)."""
    size = ruta_archivo.stat().st_size
    if size == 0:
        return "ARCHIVO_VACIO"

    with open(ruta_archivo, "rb") as f:
        head = f.read(4096)

    if head.startswith(b"%PDF-"):
        return "PDF_CLEAN"

    idx_pdf = head.find(b"%PDF-")
    if 1 <= idx_pdf <= 4096:
        return f"PDF_DIRTY_HEADER@{idx_pdf}"

    if head.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WEBP"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "TIFF"
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in (
        b"heic", b"heix", b"mif1", b"msf1", b"hevc", b"hevx"
    ):
        return "HEIC"

    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(ruta_archivo, "r") as zf:
                names = set(zf.namelist())
                if any(n.startswith("word/") for n in names):
                    return "DOCX"
                if any(n.startswith("xl/") for n in names):
                    return "XLSX"
                if any(n.startswith("ppt/") for n in names):
                    return "PPTX"
                return "ZIP_NO_SOPORTADO"
        except Exception:
            return "ZIP_CORRUPTO"

    if head.startswith(b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"):
        ext = ruta_archivo.suffix.lower()
        return "OLE2_XLS" if ext == ".xls" else "OLE2_DOC"

    trimmed = head.lstrip()[:16].lower()
    if trimmed.startswith((b"<!doc", b"<html", b"<script", b"<?xml")):
        return "HTML_FALSO"

    return "DESCONOCIDO"


# -------------------------- TRANSFORMACIONES SEGURAS EN STAGING --------------------------

def _limpiar_nombre_archivo(nombre: str, max_len: int = 80) -> str:
    limpio = re.sub(r"[^\w\s.\-áéíóúÁÉÍÓÚñÑ]", "_", nombre).strip()
    limpio = re.sub(r"\s+", " ", limpio)
    return limpio[:max_len].strip(" .") or "archivo"


def _ext_real_para_magic(magic: str, ext_orig: str) -> str:
    if magic.startswith("PDF_"):
        return ".pdf"
    return {
        "JPEG": ".jpg",
        "PNG": ".png",
        "WEBP": ".webp",
        "TIFF": ".tif",
        "HEIC": ".heic",
        "DOCX": ".docx",
        "XLSX": ".xlsx",
        "OLE2_DOC": ".doc",
        "OLE2_XLS": ".xls",
    }.get(magic, ext_orig.lower())


def _ejecutar_gs_rescate_o_compresion(
    bin_gs: str,
    src: Path,
    dst: Path,
    pdf_settings: str | None = None,
    dpi: int | None = None,
    password: str | None = None,
) -> bool:
    cmd = [
        bin_gs,
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.4",
        "-dNOPAUSE",
        "-dQUIET",
        "-dBATCH",
        "-dSAFER",
    ]
    if pdf_settings:
        cmd.append(f"-dPDFSETTINGS={pdf_settings}")
    if pdf_settings == "/ebook":
        cmd.extend([
            "-dDownsampleColorImages=true",
            "-dColorImageResolution=150",
            "-dDownsampleGrayImages=true",
            "-dGrayImageResolution=150",
            "-dDownsampleMonoImages=true",
            "-dMonoImageResolution=150",
        ])
    if dpi is not None:
        cmd.extend([
            "-dDownsampleColorImages=true",
            f"-dColorImageResolution={dpi}",
            "-dDownsampleGrayImages=true",
            f"-dGrayImageResolution={dpi}",
            "-dDownsampleMonoImages=true",
            f"-dMonoImageResolution={max(dpi, 150)}",
        ])
    if password is not None:
        cmd.append(f"-sPDFPassword={password}")
    cmd.extend([f"-sOutputFile={dst}", str(src)])

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return res.returncode == 0 and dst.exists() and dst.stat().st_size > 0
    except Exception:
        return False


def _contar_pdf_paginas_y_texto(ruta_pdf: Path) -> tuple[int, int, int]:
    """Retorna (paginas, paginas_con_texto, text_chars). Lanza excepción si el PDF es ilegible."""
    reader = pypdf.PdfReader(str(ruta_pdf), strict=False)
    if reader.is_encrypted:
        raise RuntimeError("PDF sigue cifrado al medir páginas")
    total_p = len(reader.pages)
    if total_p <= 0:
        raise RuntimeError("PDF tiene 0 páginas")
    p_texto = 0
    chars = 0
    for page in reader.pages:
        try:
            txt = (page.extract_text() or "").strip()
        except Exception:
            txt = ""
        if txt:
            p_texto += 1
            chars += len(txt)
    return total_p, p_texto, chars


def _convertir_imagen_a_compatible(ruta_img: Path, magic: str, cfg: ConfigSistema) -> tuple[Path, str, list[str]]:
    """Normaliza HEIC/WEBP/TIFF a JPEG/PNG verificados por Pillow. Devuelve (nueva_ruta, mime, acciones)."""
    acciones: list[str] = []
    if magic == "HEIC":
        dst_jpg = ruta_img.with_suffix(".jpg")
        ok = False
        try:
            r = subprocess.run(
                [cfg.bin_magick, str(ruta_img), "-auto-orient", "-quality", "92", str(dst_jpg)],
                capture_output=True, text=True, timeout=45,
            )
            ok = r.returncode == 0 and dst_jpg.exists() and dst_jpg.stat().st_size > 0
        except Exception:
            ok = False
        if not ok:
            try:
                r2 = subprocess.run(
                    [cfg.bin_ffmpeg, "-y", "-i", str(ruta_img), str(dst_jpg)],
                    capture_output=True, text=True, timeout=45,
                )
                ok = r2.returncode == 0 and dst_jpg.exists() and dst_jpg.stat().st_size > 0
            except Exception:
                ok = False
        if not ok:
            raise RuntimeError("Falló conversión HEIC->JPG (magick/ffmpeg)")
        ruta_img.unlink(missing_ok=True)
        ruta_img = dst_jpg
        magic = "JPEG"
        acciones.append("HEIC_A_JPG")

    elif magic in ("WEBP", "TIFF"):
        orig_magic = magic
        dst_jpg = ruta_img.with_suffix(".jpg")
        with Image.open(ruta_img) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            im.save(dst_jpg, format="JPEG", quality=92)
        ruta_img.unlink(missing_ok=True)
        ruta_img = dst_jpg
        magic = "JPEG"
        acciones.append(f"{orig_magic}_A_JPG")

    # Verificación estricta con Pillow + auto-orientación si procede
    with Image.open(ruta_img) as im:
        im.load()
    mime = "image/png" if magic == "PNG" else "image/jpeg"
    return ruta_img, mime, acciones


def _convertir_office_a_pdf(ruta_doc: Path, cfg: ConfigSistema) -> Path:
    """Convierte DOCX/DOC/XLSX/XLS a PDF usando soffice con perfil aislado thread-safe."""
    with tempfile.TemporaryDirectory(prefix="soffice_iso_") as tmp_dir:
        tmp_p = Path(tmp_dir)
        profile_dir = tmp_p / "profile"
        out_dir = tmp_p / "out"
        profile_dir.mkdir()
        out_dir.mkdir()
        cmd = [
            cfg.bin_soffice,
            "--headless",
            f"-env:UserInstallation=file://{profile_dir}",
            "--convert-to",
            "pdf",
            "--outdir",
            str(out_dir),
            str(ruta_doc),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        pdfs = list(out_dir.glob("*.pdf"))
        if r.returncode != 0 or not pdfs:
            raise RuntimeError(f"soffice falló convirtiendo {ruta_doc.name}: {r.stderr[:200]}")
        dst_pdf = ruta_doc.with_suffix(".pdf")
        shutil.move(str(pdfs[0]), str(dst_pdf))
    ruta_doc.unlink(missing_ok=True)
    return dst_pdf


def _desbloquear_pdf_staging(
    ruta_pdf: Path,
    id_sujeto: str,
    nombre_original: str,
    cfg: ConfigSistema,
) -> list[str]:
    """Desbloquea in-place SOBRE STAGING (jamás sobre original). Retorna acciones aplicadas."""
    reader = pypdf.PdfReader(str(ruta_pdf), strict=False)
    if not reader.is_encrypted:
        return []

    candidatos = [""]
    if id_sujeto and id_sujeto != "SIN_ID":
        candidatos.append(id_sujeto)
        sin_ceros = id_sujeto.lstrip("0")
        if sin_ceros and sin_ceros != id_sujeto:
            candidatos.append(sin_ceros)
    for m in re.findall(r"\d{6,12}", nombre_original):
        if m not in candidatos:
            candidatos.append(m)

    clave_usada: str | None = None
    for pwd in candidatos:
        try:
            res = reader.decrypt(pwd)
            if res and res > 0:
                clave_usada = pwd
                break
        except Exception:
            continue

    if clave_usada is None:
        raise RuntimeError("PDF cifrado: ninguna contraseña candidata funcionó")

    # Intentar reescribir copia limpia con pypdf; fallback a Ghostscript si falla stream interno
    tmp_out = ruta_pdf.with_name(f".{ruta_pdf.stem}.unlocked.pdf")
    rewritten = False
    try:
        if len(reader.pages) > 0:
            writer = pypdf.PdfWriter()
            for page in reader.pages:
                writer.add_page(page)
            with open(tmp_out, "wb") as f:
                writer.write(f)
            _contar_pdf_paginas_y_texto(tmp_out)
            rewritten = True
    except Exception:
        tmp_out.unlink(missing_ok=True)

    if not rewritten:
        ok_gs = _ejecutar_gs_rescate_o_compresion(
            cfg.bin_gs, ruta_pdf, tmp_out, password=clave_usada
        )
        if not ok_gs:
            tmp_out.unlink(missing_ok=True)
            raise RuntimeError("PDF descifrado pero no reescribible")
        _contar_pdf_paginas_y_texto(tmp_out)

    os.replace(tmp_out, ruta_pdf)
    tag = "DESBLOQUEADO_EMPTY" if clave_usada == "" else "DESBLOQUEADO_ID"
    return [tag]


def _comprimir_pdf_ghostscript(
    ruta_pdf: Path,
    paginas_orig: int,
    cfg: ConfigSistema,
) -> tuple[int, list[str]]:
    """Aplica Ghostscript sobre p94+ (>5MB) o p96.5+ (>=2MB & >=1MB/pág) verificando páginas intactas."""
    bytes_antes = ruta_pdf.stat().st_size
    size_mb = bytes_antes / (1024 * 1024)
    densidad = size_mb / max(1, paginas_orig)

    necesita_gs = (size_mb >= cfg.gs_trigger_min_mb) or (
        size_mb >= cfg.gs_density_min_mb and densidad >= cfg.gs_density_mb_per_page
    )
    if not necesita_gs:
        return bytes_antes, []

    acciones: list[str] = []
    tmp_gs = ruta_pdf.with_name(f".{ruta_pdf.stem}.gs1.pdf")
    if _ejecutar_gs_rescate_o_compresion(cfg.bin_gs, ruta_pdf, tmp_gs, pdf_settings="/ebook"):
        try:
            p_post, _, _ = _contar_pdf_paginas_y_texto(tmp_gs)
            b_post = tmp_gs.stat().st_size
            if p_post == paginas_orig and b_post <= bytes_antes * cfg.gs_min_ahorro_ratio:
                os.replace(tmp_gs, ruta_pdf)
                acciones.append("COMPRIMIDO_GS_EBOOK")
                bytes_antes = b_post
            else:
                tmp_gs.unlink(missing_ok=True)
        except Exception:
            tmp_gs.unlink(missing_ok=True)

    # Segundo pase controlado (120 DPI) si aún supera gs_second_pass_mb
    if (bytes_antes / (1024 * 1024)) > cfg.gs_second_pass_mb:
        tmp_gs2 = ruta_pdf.with_name(f".{ruta_pdf.stem}.gs2.pdf")
        if _ejecutar_gs_rescate_o_compresion(cfg.bin_gs, ruta_pdf, tmp_gs2, dpi=120):
            try:
                p_post2, _, _ = _contar_pdf_paginas_y_texto(tmp_gs2)
                b_post2 = tmp_gs2.stat().st_size
                if p_post2 == paginas_orig and b_post2 < bytes_antes:
                    os.replace(tmp_gs2, ruta_pdf)
                    acciones.append("COMPRIMIDO_GS_120DPI")
                    bytes_antes = b_post2
                else:
                    tmp_gs2.unlink(missing_ok=True)
            except Exception:
                tmp_gs2.unlink(missing_ok=True)

    # Tercer pase de emergencia (100 DPI) si sigue sobre el límite inline Anthropic (gs_third_pass_mb)
    if (bytes_antes / (1024 * 1024)) > cfg.gs_third_pass_mb:
        tmp_gs3 = ruta_pdf.with_name(f".{ruta_pdf.stem}.gs3.pdf")
        if _ejecutar_gs_rescate_o_compresion(cfg.bin_gs, ruta_pdf, tmp_gs3, dpi=100):
            try:
                p_post3, _, _ = _contar_pdf_paginas_y_texto(tmp_gs3)
                b_post3 = tmp_gs3.stat().st_size
                if p_post3 == paginas_orig and b_post3 < bytes_antes:
                    os.replace(tmp_gs3, ruta_pdf)
                    acciones.append("COMPRIMIDO_GS_100DPI")
                    bytes_antes = b_post3
                else:
                    tmp_gs3.unlink(missing_ok=True)
            except Exception:
                tmp_gs3.unlink(missing_ok=True)

    return ruta_pdf.stat().st_size, acciones


# -------------------------- DIVISIÓN EN 3 PARTES SOLAPADAS --------------------------

def calcular_tokens_claude_pdf(paginas: int, text_chars: int, tokens_sistema: int) -> int:
    return tokens_sistema + (paginas * 1568) + math.ceil(text_chars / 2.5)


def calcular_rangos_division(
    total_paginas: int,
    text_chars: int,
    size_mb: float,
    cfg: ConfigSistema,
) -> list[dict[str, Any]]:
    """Calcula los rangos 1-indexados inclusivos para división por percentiles.

    Caso estándar (n_bloques == 2):
      - mitad_1: 1 .. P // 2
      - mitad_2: (P // 2) + 1 .. P
      - puente : max(1, P // 4) .. min(P, P - (P // 4))  (1/4 hasta total - 1/4)

    Caso general (n_bloques >= 3):
      - N bloques contiguos + N-1 bloques puente centrados sobre cada corte.
    """
    tok_est = calcular_tokens_claude_pdf(total_paginas, text_chars, cfg.tokens_sistema_est)
    if (
        total_paginas <= 1
        or (tok_est <= cfg.split_tok_max and total_paginas <= cfg.split_pages_max and size_mb <= cfg.split_mb_max)
    ):
        return [{
            "rol_split": "completo",
            "inicio": 1,
            "fin": total_paginas,
            "punto_corte_siguiente": None,
        }]

    tok_doc = tok_est - cfg.tokens_sistema_est
    n_bloques = max(
        2,
        math.ceil(total_paginas / cfg.split_pages_max),
        math.ceil(tok_doc / max(1, cfg.split_tok_max - cfg.tokens_sistema_est - 4_000)),
        math.ceil(size_mb / max(1.0, cfg.split_mb_max - 4.0)),
    )
    if n_bloques > total_paginas:
        n_bloques = total_paginas

    if n_bloques == 2:
        mid = total_paginas // 2
        q = max(1, total_paginas // 4)
        p3_ini = max(1, q)
        p3_fin = min(total_paginas, total_paginas - q)
        if p3_fin < p3_ini:
            p3_ini, p3_fin = 1, total_paginas
        return [
            {"rol_split": "mitad_1", "inicio": 1, "fin": mid, "punto_corte_siguiente": mid},
            {"rol_split": "mitad_2", "inicio": mid + 1, "fin": total_paginas, "punto_corte_siguiente": mid},
            {"rol_split": "puente", "inicio": p3_ini, "fin": p3_fin, "punto_corte_siguiente": mid},
        ]

    # Caso general n_bloques >= 3
    bloques: list[dict[str, Any]] = []
    cortes: list[tuple[int, int]] = []
    inicio = 1
    base_len = total_paginas // n_bloques
    resto = total_paginas % n_bloques
    for i in range(n_bloques):
        largo = base_len + (1 if i < resto else 0)
        fin = inicio + largo - 1
        bloques.append({
            "rol_split": f"bloque_{i + 1}",
            "inicio": inicio,
            "fin": fin,
            "punto_corte_siguiente": fin if i < n_bloques - 1 else None,
        })
        if i < n_bloques - 1:
            cortes.append((fin, largo))
        inicio = fin + 1

    radio = max(1, base_len // 2)
    for idx_corte, (corte, _) in enumerate(cortes, start=1):
        b_ini = max(1, corte - radio + 1)
        b_fin = min(total_paginas, corte + radio)
        bloques.append({
            "rol_split": f"puente_{idx_corte}",
            "inicio": b_ini,
            "fin": b_fin,
            "punto_corte_siguiente": corte,
        })
    return bloques


def partir_pdf_por_rangos(
    ruta_pdf: Path,
    rangos: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], Path]]:
    """Escribe archivos PDF por cada rango 1-indexado sin borrar el archivo base recibido."""
    reader = pypdf.PdfReader(str(ruta_pdf), strict=False)
    resultados: list[tuple[dict[str, Any], Path]] = []
    for r in rangos:
        writer = pypdf.PdfWriter()
        for p_idx in range(r["inicio"] - 1, r["fin"]):
            writer.add_page(reader.pages[p_idx])
        nombre_sub = f"{ruta_pdf.stem}__{r['rol_split']}_p{r['inicio']}-{r['fin']}.pdf"
        dst = ruta_pdf.with_name(nombre_sub)
        with open(dst, "wb") as f:
            writer.write(f)
        resultados.append((r, dst))
    return resultados


def _procesar_archivo_individual_inner(
    idx: int,
    ruta_orig: Path,
    exp: dict[str, Any],
    dir_staging_exp: Path,
    cfg: ConfigSistema,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Ejecuta espejado + magic + saneo + desbloqueo + GS + división sobre UN archivo."""
    rel_orig = str(ruta_orig.relative_to(cfg.ruta_origen))
    archivo_orig_id = hashlib.sha1(rel_orig.encode("utf-8")).hexdigest()[:12]
    nombre_orig = ruta_orig.name
    ext_orig = ruta_orig.suffix.lower()

    registro_orig: dict[str, Any] = {
        "archivo_orig_id": archivo_orig_id,
        "nombre_original": nombre_orig,
        "ruta_original_rel": rel_orig,
        "ext_original": ext_orig,
        "magic_real": "",
        "bytes_original": 0,
        "sha256_original": "",
        "acciones": [],
        "estado_preliminar": "PENDIENTE",
        "error_preliminar": "",
        "es_dividido": False,
        "unidades_ia": [],
    }

    if _es_archivo_sistema(nombre_orig):
        registro_orig["estado_preliminar"] = "OMITIDO_SISTEMA"
        registro_orig["magic_real"] = "SISTEMA"
        return registro_orig, []

    bytes_orig = ruta_orig.stat().st_size
    registro_orig["bytes_original"] = bytes_orig
    registro_orig["sha256_original"] = sha256_archivo(ruta_orig)

    magic = detectar_magic(ruta_orig)
    registro_orig["magic_real"] = magic

    if magic == "ARCHIVO_VACIO":
        registro_orig["estado_preliminar"] = "ARCHIVO_VACIO"
        registro_orig["error_preliminar"] = "Archivo de 0 bytes"
        return registro_orig, []

    if magic in ("HTML_FALSO", "DESCONOCIDO", "PPTX", "ZIP_NO_SOPORTADO", "ZIP_CORRUPTO"):
        registro_orig["estado_preliminar"] = "FORMATO_NO_SOPORTADO"
        registro_orig["error_preliminar"] = f"Tipo binario no procesable: {magic}"
        return registro_orig, []

    # Duplicar al staging espejo con extensión real corregida por magic bytes
    dir_staging_exp.mkdir(parents=True, exist_ok=True)
    ext_real = _ext_real_para_magic(magic, ext_orig)
    stem_limpio = _limpiar_nombre_archivo(ruta_orig.stem)
    ruta_staging = dir_staging_exp / f"{idx:03d}_{stem_limpio}{ext_real}"
    shutil.copy2(ruta_orig, ruta_staging)
    registro_orig["acciones"].append("COPIADO_STAGING")
    if ext_real != ext_orig:
        registro_orig["acciones"].append("RENOMBRADO_POR_MAGIC")

    try:
        # 1. Reparación de encabezado PDF con desplazamiento (@N)
        if magic.startswith("PDF_DIRTY_HEADER@"):
            offset = int(magic.split("@", 1)[1])
            data_cruda = ruta_staging.read_bytes()[offset:]
            ruta_staging.write_bytes(data_cruda)

            try:
                acc_unlock = _desbloquear_pdf_staging(
                    ruta_staging,
                    exp["id_sujeto"],
                    nombre_orig,
                    cfg,
                )
                _contar_pdf_paginas_y_texto(ruta_staging)
                registro_orig["acciones"].extend(acc_unlock)
                registro_orig["acciones"].append(f"HEADER_REPARADO@{offset}")
            except Exception:
                rescatado = ruta_staging.with_name(f".{ruta_staging.stem}.rescued.pdf")
                if _ejecutar_gs_rescate_o_compresion(cfg.bin_gs, ruta_staging, rescatado):
                    try:
                        _contar_pdf_paginas_y_texto(rescatado)
                        os.replace(rescatado, ruta_staging)
                        registro_orig["acciones"].append(f"HEADER_RESCATADO_GS@{offset}")
                    except Exception as e_res:
                        rescatado.unlink(missing_ok=True)
                        raise RuntimeError(f"PDF corrupto tras rescate GS: {e_res}") from e_res
                else:
                    rescatado.unlink(missing_ok=True)
                    raise RuntimeError("PDF corrupto irrecuperable tras limpiar cabecera")

        # 2. Conversión Office -> PDF
        if magic in ("DOCX", "OLE2_DOC", "XLSX", "OLE2_XLS"):
            ruta_staging = _convertir_office_a_pdf(ruta_staging, cfg)
            registro_orig["acciones"].append("OFFICE_A_PDF")
            magic = "PDF_CLEAN"

        # 3. Normalización de imágenes
        if magic in ("JPEG", "PNG", "WEBP", "TIFF", "HEIC"):
            ruta_staging, mime_img, acc_img = _convertir_imagen_a_compatible(ruta_staging, magic, cfg)
            registro_orig["acciones"].extend(acc_img)
            with Image.open(ruta_staging) as im:
                w, h = im.size
            # Estimación Anthropic imagen (<= ~1568-1600 tok aprox)
            tok_img = cfg.tokens_sistema_est + max(500, min(2000, math.ceil((w * h) / 750)))
            uid = f"u_{archivo_orig_id}_img"
            unidad = {
                "unidad_id": uid,
                "archivo_orig_id": archivo_orig_id,
                "split_grupo_id": archivo_orig_id,
                "rol_split": "completo",
                "rango_global_inicio": 1,
                "rango_global_fin": 1,
                "total_paginas_origen": 1,
                "punto_corte_siguiente": None,
                "nombre_original": nombre_orig,
                "ruta_staging_rel": str(ruta_staging.relative_to(cfg.ruta_staging)),
                "tipo_mime_envio": mime_img,
                "sha256_staging": sha256_archivo(ruta_staging),
                "paginas": 1,
                "paginas_con_texto": 0,
                "text_chars": 0,
                "bytes_staging": ruta_staging.stat().st_size,
                "tok_est_claude": tok_img,
                "alerta_tokens": "OK",
            }
            registro_orig["estado_preliminar"] = "LISTO"
            registro_orig["unidades_ia"] = [uid]
            return registro_orig, [unidad]

        # 4. Flujo PDF: Desbloquear -> Medir -> Comprimir GS -> Dividir si rebasa percentil
        acc_unlock = _desbloquear_pdf_staging(ruta_staging, exp["id_sujeto"], nombre_orig, cfg)
        registro_orig["acciones"].extend(acc_unlock)

        paginas, p_texto, text_chars = _contar_pdf_paginas_y_texto(ruta_staging)
        bytes_post_gs, acc_gs = _comprimir_pdf_ghostscript(ruta_staging, paginas, cfg)
        registro_orig["acciones"].extend(acc_gs)
        size_mb_post = bytes_post_gs / (1024 * 1024)

        rangos = calcular_rangos_division(paginas, text_chars, size_mb_post, cfg)
        unidades: list[dict[str, Any]] = []

        if len(rangos) == 1:
            tok_est = calcular_tokens_claude_pdf(paginas, text_chars, cfg.tokens_sistema_est)
            uid = f"u_{archivo_orig_id}_p1_{paginas}"
            unidades.append({
                "unidad_id": uid,
                "archivo_orig_id": archivo_orig_id,
                "split_grupo_id": archivo_orig_id,
                "rol_split": "completo",
                "rango_global_inicio": 1,
                "rango_global_fin": paginas,
                "total_paginas_origen": paginas,
                "punto_corte_siguiente": None,
                "nombre_original": nombre_orig,
                "ruta_staging_rel": str(ruta_staging.relative_to(cfg.ruta_staging)),
                "tipo_mime_envio": "application/pdf",
                "sha256_staging": sha256_archivo(ruta_staging),
                "paginas": paginas,
                "paginas_con_texto": p_texto,
                "text_chars": text_chars,
                "bytes_staging": bytes_post_gs,
                "tok_est_claude": tok_est,
                "alerta_tokens": "OK" if tok_est <= 50_000 else "MEDIO_50_85K",
            })
        else:
            registro_orig["es_dividido"] = True
            registro_orig["acciones"].append(f"DIVIDIDO_{len(rangos)}PARTES")
            partes = partir_pdf_por_rangos(ruta_staging, rangos)
            # Se conserva solo las subpartes para la IA y se elimina la copia entera sin partir de staging
            ruta_staging.unlink(missing_ok=True)
            for r, ruta_parte in partes:
                p_sub, pt_sub, tc_sub = _contar_pdf_paginas_y_texto(ruta_parte)
                tok_sub = calcular_tokens_claude_pdf(p_sub, tc_sub, cfg.tokens_sistema_est)
                b_sub = ruta_parte.stat().st_size
                uid = f"u_{archivo_orig_id}_{r['rol_split']}_p{r['inicio']}_{r['fin']}"
                alerta = (
                    "RECARGO_RIESGO_>85K"
                    if tok_sub > cfg.split_tok_max
                    else ("MEDIO_50_85K" if tok_sub > 50_000 else "OK")
                )
                unidades.append({
                    "unidad_id": uid,
                    "archivo_orig_id": archivo_orig_id,
                    "split_grupo_id": archivo_orig_id,
                    "rol_split": r["rol_split"],
                    "rango_global_inicio": r["inicio"],
                    "rango_global_fin": r["fin"],
                    "total_paginas_origen": paginas,
                    "punto_corte_siguiente": r["punto_corte_siguiente"],
                    "nombre_original": nombre_orig,
                    "ruta_staging_rel": str(ruta_parte.relative_to(cfg.ruta_staging)),
                    "tipo_mime_envio": "application/pdf",
                    "sha256_staging": sha256_archivo(ruta_parte),
                    "paginas": p_sub,
                    "paginas_con_texto": pt_sub,
                    "text_chars": tc_sub,
                    "bytes_staging": b_sub,
                    "tok_est_claude": tok_sub,
                    "alerta_tokens": alerta,
                })

        registro_orig["estado_preliminar"] = "LISTO"
        registro_orig["unidades_ia"] = [u["unidad_id"] for u in unidades]
        return registro_orig, unidades

    except Exception as e:
        err_str = str(e)
        if "cifrad" in err_str.lower() or "contraseña" in err_str.lower():
            registro_orig["estado_preliminar"] = "CIFRADO_IRRECUPERABLE"
        else:
            registro_orig["estado_preliminar"] = "CORRUPTO_IRRECUPERABLE"
        registro_orig["error_preliminar"] = err_str[:300]
        if ruta_staging.exists():
            ruta_staging.unlink(missing_ok=True)
        return registro_orig, []


def _procesar_archivo_individual(
    idx: int,
    ruta_orig: Path,
    exp: dict[str, Any],
    dir_staging_exp: Path,
    cfg: ConfigSistema,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Procesa un archivo y registra el progreso cuando hay progreso activo."""
    reg, unis = _procesar_archivo_individual_inner(idx, ruta_orig, exp, dir_staging_exp, cfg)
    if progreso_preliminar is not None:
        progreso_preliminar.registrar_archivo(
            exp["expediente_key"],
            idx,
            ruta_orig.name,
            reg.get("estado_preliminar", ""),
        )
    return reg, unis


def _procesar_expediente(exp: dict[str, Any], cfg: ConfigSistema) -> dict[str, Any]:
    key = exp["expediente_key"]
    dir_staging_exp = cfg.ruta_staging / key
    archivos_orig_meta: list[dict[str, Any]] = []
    unidades_exp: list[dict[str, Any]] = []

    if progreso_preliminar is not None:
        progreso_preliminar.iniciar_carpeta(key, len(exp.get("archivos_paths", [])))

    for idx, p_orig in enumerate(exp.get("archivos_paths", []), start=1):
        reg, unis = _procesar_archivo_individual(idx, p_orig, exp, dir_staging_exp, cfg)
        archivos_orig_meta.append(reg)
        unidades_exp.extend(unis)

    if progreso_preliminar is not None:
        progreso_preliminar.terminar_carpeta(key, len(archivos_orig_meta), len(unidades_exp))

    return {
        "expediente_key": key,
        "id_sujeto": exp["id_sujeto"],
        "tipo_id": exp["tipo_id"],
        "nombre_sujeto": exp["nombre_sujeto"],
        "lote_grupo": exp["lote_grupo"],
        "asesor": exp["asesor"],
        "cliente": exp["cliente"],
        "carpeta_nombre_original": exp["carpeta_nombre_original"],
        "profundidad": exp["profundidad"],
        "ruta_original": exp["ruta_original"],
        "ruta_relativa": exp["ruta_relativa"],
        "ruta_staging": key,
        "anomalias_carpeta": exp["anomalias_carpeta"],
        "archivos_originales": archivos_orig_meta,
        "unidades_ia": unidades_exp,
    }


def ejecutar_preliminar(
    cfg: ConfigSistema,
    solo_carpeta: Path | None = None,
    exportar_ods: bool = True,
) -> dict[str, Any]:
    """Ejecuta toda la fase preliminar (0 llamadas IA) y genera inventario JSON + checklists .ods."""
    global progreso_preliminar
    inicio = time.perf_counter()
    cfg.asegurar_directorios()
    log.info(f"[PRELIMINAR] Escaneando origen: {solo_carpeta or cfg.ruta_origen}")
    lista_exp = descubrir_expedientes(cfg.ruta_origen, solo_carpeta=solo_carpeta)
    if cfg.max_carpetas and cfg.max_carpetas > 0 and not solo_carpeta:
        lista_exp = lista_exp[: cfg.max_carpetas]

    total_carpetas = len(lista_exp)
    total_archivos = sum(len(exp.get("archivos_paths", [])) for exp in lista_exp)
    progreso_preliminar = ProgresoPreliminar(
        total_carpetas=total_carpetas,
        total_archivos=total_archivos,
        cada_archivo=cfg.progress_cada_archivos,
    )

    if total_carpetas <= 1 or cfg.hilos_preliminar <= 1:
        modo_ejecucion = "single"
        ctx = None
    else:
        try:
            ctx = multiprocessing.get_context("fork")
            modo_ejecucion = "process-pool"
        except ValueError:
            ctx = None
            modo_ejecucion = "thread-pool"

    log.info(
        f"[PRELIMINAR] Expedientes encontrados: {total_carpetas} | "
        f"Archivos: {total_archivos} | workers={cfg.hilos_preliminar} | modo={modo_ejecucion}"
    )
    expedientes_dict: dict[str, Any] = {}

    if total_carpetas <= 1 or cfg.hilos_preliminar <= 1:
        for exp in lista_exp:
            res = _procesar_expediente(exp, cfg)
            expedientes_dict[res["expediente_key"]] = res
    else:
        if ctx is not None:
            ex = ProcessPoolExecutor(max_workers=cfg.hilos_preliminar, mp_context=ctx)
        else:
            ex = ThreadPoolExecutor(max_workers=cfg.hilos_preliminar)

        futs: dict[Any, str] = {}
        try:
            for exp in lista_exp:
                futs[ex.submit(_procesar_expediente, exp, cfg)] = exp["expediente_key"]
            for fut in as_completed(futs):
                res = fut.result()
                expedientes_dict[res["expediente_key"]] = res
        except KeyboardInterrupt:
            log.warning("[PRELIMINAR] Interrumpido. Cancelando futuros pendientes.")
            raise
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    inventario = {
        "version": "2.0",
        "generado_en": datetime.now().isoformat(timespec="seconds"),
        "ruta_origen": str(cfg.ruta_origen),
        "ruta_staging": str(cfg.ruta_staging),
        "expedientes": dict(sorted(expedientes_dict.items())),
    }

    if exportar_ods:
        ruta_ods = generar_checklist_humano_lote(cfg, inventario)
        inventario["checklist_humano"] = str(ruta_ods)

    escritura_atomica_json(cfg.ruta_inventario_json, inventario)
    log.info(f"[PRELIMINAR] Inventario guardado: {cfg.ruta_inventario_json}")

    estados = Counter(
        a.get("estado_preliminar", "")
        for exp in expedientes_dict.values()
        for a in exp.get("archivos_originales", [])
    )
    unidades = sum(len(exp.get("unidades_ia", [])) for exp in expedientes_dict.values())
    log.info(
        f"[RESUMEN] preliminar: {total_carpetas} carpetas, {sum(estados.values())} archivos -> "
        f"{unidades} unidades para IA en {duracion(time.perf_counter() - inicio)} | "
        + ", ".join(f"{estado}={n}" for estado, n in estados.most_common())
    )

    if exportar_ods:
        log.info(f"[PRELIMINAR] Checklist humano .ods generado: {inventario['checklist_humano']}")

    return inventario
