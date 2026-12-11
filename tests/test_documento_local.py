"""Pruebas del empaquetado local de PDFs e imágenes."""

from pathlib import Path

import pypdf
import pytest

from automata_v2.config import cargar_config
from automata_v2.ia.documento_local import (
    DocumentoLocalError,
    DocumentoPreparado,
    PaginaPreparada,
    clave_render,
    construir_partes,
    estimar_tokens,
    limpiar_render,
    preparar_documento,
)


def _cfg(tmp_path: Path, **overrides):
    return cargar_config(
        ruta_base_work=tmp_path / "work",
        ruta_origen=tmp_path / "origen",
        local_pdf_dpi=72,
        local_pdf_min_chars=40,
        **overrides,
    )


def _pdf_vacio(ruta: Path) -> Path:
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with ruta.open("wb") as fh:
        writer.write(fh)
    return ruta


def test_clave_render_estable(tmp_path: Path) -> None:
    archivo = tmp_path / "a.pdf"
    archivo.write_bytes(b"%PDF-1.4\n")
    assert clave_render(archivo, "u1") == clave_render(archivo, "u1")
    assert clave_render(archivo, "u1") != clave_render(archivo, "u2")


def test_construir_partes_mixto_con_texto_e_imagen(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, local_modo_pdf="auto")
    imagen = tmp_path / "p1.png"
    imagen.write_bytes(b"png")
    documento = DocumentoPreparado(
        ruta=tmp_path / "doc.pdf",
        mime_type="application/pdf",
        tipo="pdf_mixto",
        paginas=[
            PaginaPreparada(1, 2, "texto de la página uno", True, imagen),
            PaginaPreparada(2, 2, "", False, imagen),
        ],
        clave_cache="k",
    )
    partes = construir_partes(documento, cfg)
    assert not any(parte.get("type") == "document" for parte in partes)
    textos = [parte.get("text", "") for parte in partes if parte.get("type") == "text"]
    assert "[PÁGINA 1/2]" in textos
    assert "[PÁGINA 2/2]" in textos
    assert any("TEXTO EMBEBIDO" in texto for texto in textos)
    assert sum(1 for parte in partes if parte.get("type") == "image_url") == 2


def test_construir_partes_modo_imagen_omite_texto(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, local_modo_pdf="imagen")
    imagen = tmp_path / "p1.png"
    imagen.write_bytes(b"png")
    documento = DocumentoPreparado(
        ruta=tmp_path / "doc.pdf",
        mime_type="application/pdf",
        tipo="pdf_texto",
        paginas=[PaginaPreparada(1, 1, "texto que no debe enviarse", True, imagen)],
        clave_cache="k",
    )
    partes = construir_partes(documento, cfg)
    assert not any(parte.get("text", "").startswith("TEXTO EMBEBIDO:") for parte in partes)
    assert any(parte.get("type") == "image_url" for parte in partes)


def test_estimar_tokens_considera_imagenes(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, local_vision_tokens=500)
    documento = DocumentoPreparado(
        ruta=tmp_path / "doc.pdf",
        mime_type="application/pdf",
        tipo="pdf_sin_texto",
        paginas=[
            PaginaPreparada(1, 2, "", False, tmp_path / "1.png"),
            PaginaPreparada(2, 2, "", False, tmp_path / "2.png"),
        ],
        clave_cache="k",
    )
    assert estimar_tokens(documento, cfg) >= cfg.tokens_sistema_est + 1000


@pytest.mark.skipif(not Path("/usr/bin/pdftoppm").exists(), reason="pdftoppm no disponible")
def test_preparar_pdf_sin_texto_renderiza_y_limpia(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    pdf = _pdf_vacio(tmp_path / "vacio.pdf")
    documento = preparar_documento(pdf, "application/pdf", cfg, unidad={"unidad_id": "u1"})
    assert documento.tipo == "pdf_sin_texto"
    assert documento.imagenes == 1
    assert documento.paginas[0].ruta_imagen is not None
    assert documento.paginas[0].ruta_imagen.exists()
    assert documento.paginas[0].ruta_imagen.stat().st_size > 0
    limpiar_render(cfg, documento.clave_cache)
    assert not documento.render_dir.exists()


@pytest.mark.skipif(not Path("/usr/bin/pdftoppm").exists(), reason="pdftoppm no disponible")
def test_modo_texto_falla_si_no_hay_texto(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, local_modo_pdf="texto")
    pdf = _pdf_vacio(tmp_path / "vacio.pdf")
    with pytest.raises(DocumentoLocalError):
        preparar_documento(pdf, "application/pdf", cfg)
