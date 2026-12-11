"""Empaquetado de PDFs e imágenes para el proveedor de IA local.

El servidor local solo acepta texto e imágenes. Este módulo convierte cada
unidad documental en partes OpenAI-compatible, preservando el orden de
páginas y los marcadores [PÁGINA i/N] que usa la validación de evidencia.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pypdf

from automata_v2.config import ConfigSistema


log = logging.getLogger("automata_v2")

MIMES_IMAGEN = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "image/tiff",
    "image/bmp",
    "image/heic",
    "image/heif",
}
SUFFIX_IMAGEN = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif"}
TIPOS_PDF = {"pdf_texto", "pdf_sin_texto", "pdf_mixto"}
MODOS_PDF = {"auto", "completo", "texto", "imagen"}


class DocumentoLocalError(RuntimeError):
    """Error recuperable o definitivo al preparar un documento local."""


@dataclass(frozen=True)
class PaginaPreparada:
    numero: int
    total: int
    texto: str
    tiene_texto: bool
    ruta_imagen: Path | None = None


@dataclass
class DocumentoPreparado:
    ruta: Path
    mime_type: str
    tipo: str
    paginas: list[PaginaPreparada]
    clave_cache: str
    render_dir: Path | None = None

    @property
    def imagenes(self) -> int:
        return sum(1 for pagina in self.paginas if pagina.ruta_imagen is not None)


def clave_render(ruta: Path, unidad_id: str | None = None) -> str:
    """Clave estable por archivo/unidad para reutilizar renders entre pasos."""
    base = f"{Path(ruta).resolve()}|{unidad_id or ''}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:20]


def _limpiar_texto(texto: str) -> str:
    texto = str(texto or "").replace("\x00", " ")
    texto = texto.replace("\r\n", "\n").replace("\r", "\n")
    lineas = [re.sub(r"[ \t]+$", "", linea) for linea in texto.split("\n")]
    limpio = "\n".join(lineas)
    limpio = re.sub(r"\n{3,}", "\n\n", limpio)
    return limpio.strip()


def _es_imagen(mime_type: str, ruta: Path) -> bool:
    return str(mime_type or "").lower() in MIMES_IMAGEN or ruta.suffix.lower() in SUFFIX_IMAGEN


def _abrir_pdf(ruta: Path) -> list[Any]:
    try:
        reader = pypdf.PdfReader(str(ruta), strict=False)
    except Exception as exc:
        raise DocumentoLocalError(f"No se pudo abrir el PDF {ruta.name}: {exc}") from exc

    if getattr(reader, "is_encrypted", False):
        try:
            reader.decrypt("")
        except Exception:
            pass
    if getattr(reader, "is_encrypted", False):
        raise DocumentoLocalError(f"El PDF {ruta.name} sigue cifrado; no se puede leer en local")

    paginas = list(reader.pages)
    if not paginas:
        raise DocumentoLocalError(f"El PDF {ruta.name} no contiene páginas legibles")
    return paginas


def _leer_texto_pagina(pagina: Any, ruta: Path, numero: int) -> str:
    try:
        return _limpiar_texto(pagina.extract_text() or "")
    except Exception as exc:
        log.warning("No se pudo extraer texto de %s página %s: %s", ruta.name, numero, exc)
        return ""


def _tipo_pdf(
    textos: list[str],
    unidad: dict[str, Any] | None,
    cfg: ConfigSistema,
) -> str:
    total = len(textos)
    con_texto = sum(1 for texto in textos if len(texto) >= cfg.local_pdf_min_chars)

    if unidad:
        paginas_unidad = int(unidad.get("paginas") or total)
        texto_unidad = int(unidad.get("paginas_con_texto") or 0)
        if paginas_unidad == total and 0 <= texto_unidad <= total:
            con_texto = texto_unidad

    if con_texto <= 0:
        return "pdf_sin_texto"
    if con_texto >= total:
        return "pdf_texto"
    return "pdf_mixto"


def _paginas_con_imagen(tipo: str, textos: list[str], cfg: ConfigSistema) -> list[int]:
    total = len(textos)
    modo = cfg.local_modo_pdf
    if modo == "texto":
        faltantes = [
            i + 1
            for i, texto in enumerate(textos)
            if len(texto) < cfg.local_pdf_min_chars
        ]
        if faltantes:
            raise DocumentoLocalError(
                "local_modo_pdf=texto pero hay páginas sin texto suficiente: "
                + ", ".join(str(n) for n in faltantes[:10])
            )
        return []
    if modo in ("completo", "imagen"):
        return list(range(1, total + 1))
    if tipo in ("pdf_sin_texto", "pdf_mixto"):
        return list(range(1, total + 1))
    return [
        i + 1
        for i, texto in enumerate(textos)
        if len(texto) < cfg.local_pdf_min_chars
    ]


def _grupos_contiguos(numeros: list[int]) -> list[tuple[int, int]]:
    if not numeros:
        return []
    ordenados = sorted(set(numeros))
    grupos: list[tuple[int, int]] = []
    inicio = anterior = ordenados[0]
    for numero in ordenados[1:]:
        if numero == anterior + 1:
            anterior = numero
            continue
        grupos.append((inicio, anterior))
        inicio = anterior = numero
    grupos.append((inicio, anterior))
    return grupos


def _leer_manifest(ruta_manifest: Path, ruta_pdf: Path, dpi: int) -> dict[str, Any] | None:
    if not ruta_manifest.exists():
        return None
    try:
        data = json.loads(ruta_manifest.read_text(encoding="utf-8"))
        stat = ruta_pdf.stat()
        if (
            data.get("source") == str(ruta_pdf.resolve())
            and int(data.get("size", -1)) == stat.st_size
            and int(data.get("mtime_ns", -1)) == stat.st_mtime_ns
            and int(data.get("dpi", -1)) == dpi
        ):
            return data
    except Exception:
        return None
    return None


def _renderizar(
    ruta_pdf: Path,
    paginas: list[int],
    cfg: ConfigSistema,
    clave: str,
) -> tuple[Path, dict[int, Path]]:
    render_dir = Path(cfg.ruta_temp_render) / clave
    render_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = render_dir / "manifest.json"
    manifest = _leer_manifest(manifest_path, ruta_pdf, cfg.local_pdf_dpi)

    if manifest:
        rutas: dict[int, Path] = {}
        for numero in paginas:
            rel = (manifest.get("files") or {}).get(str(numero))
            ruta = render_dir / str(rel) if rel else None
            if ruta is None or not ruta.exists() or ruta.stat().st_size <= 0:
                manifest = None
                break
            rutas[numero] = ruta
        if manifest:
            return render_dir, rutas

    shutil.rmtree(render_dir, ignore_errors=True)
    render_dir.mkdir(parents=True, exist_ok=True)
    archivos: dict[int, Path] = {}

    try:
        for inicio, fin in _grupos_contiguos(paginas):
            prefijo = render_dir / f"_rango_{inicio}_{fin}"
            comando = [
                "pdftoppm",
                "-r",
                str(int(cfg.local_pdf_dpi)),
                "-png",
                "-f",
                str(inicio),
                "-l",
                str(fin),
                str(ruta_pdf),
                str(prefijo),
            ]
            resultado = subprocess.run(
                comando,
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
            if resultado.returncode != 0:
                detalle = (resultado.stderr or resultado.stdout or "").strip()[:500]
                raise DocumentoLocalError(
                    f"pdftoppm falló en {ruta_pdf.name} páginas {inicio}-{fin}: {detalle}"
                )

            generados: dict[int, Path] = {}
            for archivo in render_dir.glob(f"{prefijo.name}-*.png"):
                coincidencia = re.search(r"-(\d+)\.png$", archivo.name)
                if not coincidencia:
                    continue
                generados[int(coincidencia.group(1))] = archivo

            for numero in range(inicio, fin + 1):
                origen = generados.get(numero)
                if origen is None or not origen.exists() or origen.stat().st_size <= 0:
                    raise DocumentoLocalError(
                        f"pdftoppm no generó la página {numero} de {ruta_pdf.name}"
                    )
                destino = render_dir / f"p{numero:04d}.png"
                if destino.exists():
                    destino.unlink()
                origen.replace(destino)
                archivos[numero] = destino

        manifest_data = {
            "source": str(ruta_pdf.resolve()),
            "size": ruta_pdf.stat().st_size,
            "mtime_ns": ruta_pdf.stat().st_mtime_ns,
            "dpi": int(cfg.local_pdf_dpi),
            "files": {str(numero): ruta.name for numero, ruta in sorted(archivos.items())},
        }
        manifest_path.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2), encoding="utf-8")
        return render_dir, archivos
    except Exception:
        shutil.rmtree(render_dir, ignore_errors=True)
        raise


def preparar_documento(
    ruta_archivo: Path,
    mime_type: str,
    cfg: ConfigSistema,
    unidad: dict[str, Any] | None = None,
) -> DocumentoPreparado:
    """Lee un PDF/imagen y devuelve sus páginas con texto y renders necesarios."""
    ruta = Path(ruta_archivo).resolve()
    if not ruta.exists():
        raise DocumentoLocalError(f"No existe el archivo local: {ruta}")

    unidad_id = str(unidad.get("unidad_id") or "") if unidad else ""
    clave = clave_render(ruta, unidad_id or None)

    if _es_imagen(mime_type, ruta):
        pagina = PaginaPreparada(
            numero=1,
            total=1,
            texto="",
            tiene_texto=False,
            ruta_imagen=ruta,
        )
        return DocumentoPreparado(
            ruta=ruta,
            mime_type=mime_type or "image/jpeg",
            tipo="imagen",
            paginas=[pagina],
            clave_cache=clave,
            render_dir=None,
        )

    if str(mime_type or "").lower() != "application/pdf" and ruta.suffix.lower() != ".pdf":
        raise DocumentoLocalError(
            f"Formato no soportado por el proveedor local: {mime_type or ruta.suffix}"
        )

    paginas_pdf = _abrir_pdf(ruta)
    textos = [_leer_texto_pagina(pagina, ruta, i + 1) for i, pagina in enumerate(paginas_pdf)]
    tipo = _tipo_pdf(textos, unidad, cfg)
    numeros_imagen = _paginas_con_imagen(tipo, textos, cfg)

    render_dir: Path | None = None
    rutas_imagen: dict[int, Path] = {}
    if numeros_imagen:
        render_dir, rutas_imagen = _renderizar(ruta, numeros_imagen, cfg, clave)

    paginas: list[PaginaPreparada] = []
    total = len(textos)
    for indice, texto in enumerate(textos, start=1):
        tiene_texto = len(texto) >= cfg.local_pdf_min_chars
        ruta_imagen = rutas_imagen.get(indice)
        if cfg.local_modo_pdf == "imagen":
            ruta_imagen = rutas_imagen.get(indice)
        paginas.append(
            PaginaPreparada(
                numero=indice,
                total=total,
                texto=texto,
                tiene_texto=tiene_texto,
                ruta_imagen=ruta_imagen,
            )
        )

    return DocumentoPreparado(
        ruta=ruta,
        mime_type="application/pdf",
        tipo=tipo,
        paginas=paginas,
        clave_cache=clave,
        render_dir=render_dir,
    )


def construir_partes(documento: DocumentoPreparado, cfg: ConfigSistema) -> list[dict[str, Any]]:
    """Convierte el documento en partes OpenAI-compatible para el servidor local."""
    partes: list[dict[str, Any]] = []
    incluir_texto = cfg.local_modo_pdf != "imagen"
    prefacio = (
        f"DOCUMENTO ADJUNTO LOCAL\n"
        f"Archivo: {documento.ruta.name}\n"
        f"Páginas: {len(documento.paginas)}\n"
        f"Tipo detectado: {documento.tipo}\n"
        "Cada página empieza con el marcador [PÁGINA i/N]. "
        "Usa ese marcador para pagina_evidencia; no uses el número impreso en la página. "
        "El TEXTO EMBEBIDO puede venir de un OCR previo y contener errores; "
        "si la página también tiene imagen, contrasta los datos críticos."
    )
    partes.append({"type": "text", "text": prefacio})

    for pagina in documento.paginas:
        partes.append({"type": "text", "text": f"[PÁGINA {pagina.numero}/{pagina.total}]"})
        if incluir_texto and pagina.texto:
            partes.append(
                {
                    "type": "text",
                    "text": f"TEXTO EMBEBIDO:\n{pagina.texto}",
                }
            )
        if pagina.ruta_imagen is not None:
            partes.append({"type": "text", "text": "IMAGEN DE LA PÁGINA:"})
            partes.append(
                {
                    "type": "image_url",
                    "image_url": {"url": str(pagina.ruta_imagen.resolve())},
                }
            )
        elif not pagina.texto:
            partes.append({"type": "text", "text": "[PÁGINA VACÍA O SIN TEXTO]"})

    return partes


def estimar_tokens(documento: DocumentoPreparado, cfg: ConfigSistema) -> int:
    caracteres = sum(len(pagina.texto) for pagina in documento.paginas)
    imagenes = documento.imagenes
    return int(cfg.tokens_sistema_est + caracteres / 2.5 + imagenes * cfg.local_vision_tokens) + 1


def limpiar_render(cfg: ConfigSistema, clave: str) -> None:
    """Borra únicamente un directorio de render bajo ruta_temp_render."""
    if not clave:
        return
    raiz = Path(cfg.ruta_temp_render).resolve()
    destino = (raiz / clave).resolve()
    if raiz not in destino.parents:
        return
    shutil.rmtree(destino, ignore_errors=True)
