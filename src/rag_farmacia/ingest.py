"""Ingesta incremental de PDFs (sin LLM salvo la extracción que dispara).

- os_id = nombre del archivo sin extensión (IOMA.pdf → IOMA).
- SHA-256 igual → no hace nada (idempotente).
- SHA-256 nuevo o distinto → borra chunks y atributos, convierte con docling,
  sube la versión, reindexa y reextrae.
- PDF que desaparece → la obra social queda inactiva (no se borra historial).
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import db, extract
from .config import Settings
from .index import Embedder, VectorStore, indexar
from .llm import LLM, Usage, get_llm

log = logging.getLogger(__name__)

PdfToMarkdown = Callable[[Path], str]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for bloque in iter(lambda: f.read(1 << 20), b""):
            h.update(bloque)
    return h.hexdigest()


_CONVERTER = None


def docling_pdf_to_markdown(path: Path) -> str:
    """PDF → markdown con docling, conservando tablas y con marcas <!-- page N -->."""
    global _CONVERTER
    if _CONVERTER is None:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption

        opts = PdfPipelineOptions()
        opts.do_table_structure = True
        opts.do_ocr = False  # las normas son PDFs digitales; activar si llegan escaneadas
        _CONVERTER = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})
    doc = _CONVERTER.convert(str(path)).document
    paginas = sorted(doc.pages.keys()) if getattr(doc, "pages", None) else []
    if not paginas:
        return "<!-- page 1 -->\n" + doc.export_to_markdown()
    partes = []
    for n in paginas:
        partes.append(f"<!-- page {n} -->\n{doc.export_to_markdown(page_no=n).strip()}\n")
    return "\n".join(partes)


@dataclass
class ResultadoIngesta:
    procesados: list[str] = field(default_factory=list)
    sin_cambios: list[str] = field(default_factory=list)
    inactivados: list[str] = field(default_factory=list)
    errores: dict[str, str] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)

    @property
    def hubo_cambios(self) -> bool:
        return bool(self.procesados or self.inactivados)


def ingest(
    settings: Settings,
    force: bool = False,
    *,
    conn=None,
    store: VectorStore | None = None,
    llm: LLM | None = None,
    pdf_to_markdown: PdfToMarkdown | None = None,
    embedder: Embedder | None = None,
) -> ResultadoIngesta:
    conn = conn or db.connect(settings.db_path)
    pdf_to_markdown = pdf_to_markdown or docling_pdf_to_markdown
    settings.pdfs_dir.mkdir(parents=True, exist_ok=True)
    settings.processed_dir.mkdir(parents=True, exist_ok=True)
    res = ResultadoIngesta()

    pdfs = {p.stem: p for p in sorted(settings.pdfs_dir.glob("*.pdf"))}
    pendientes: list[tuple[str, Path, str, int]] = []
    for os_id, path in pdfs.items():
        sha = sha256_file(path)
        row = db.get_documento(conn, os_id)
        if row is not None and row["sha256"] == sha and not force:
            if not row["activo"]:
                with db.tx(conn):
                    db.set_activo(conn, os_id, True)
                res.procesados.append(os_id)  # reactivada: cambia la comparativa
            else:
                res.sin_cambios.append(os_id)
            continue
        version = (row["version"] if row is not None else 0) + 1
        pendientes.append((os_id, path, sha, version))

    if pendientes:
        store = store or VectorStore(settings.chroma_dir, embedder, settings.embedding_model)
        llm = llm or get_llm(settings)

    for os_id, path, sha, version in pendientes:
        try:
            log.info("Procesando %s (versión %d)", os_id, version)
            # 1) limpiar lo anterior de esta obra social
            store.delete_os(os_id)
            with db.tx(conn):
                db.delete_atributos(conn, os_id)
            # 2) PDF → markdown
            md = pdf_to_markdown(path)
            (settings.processed_dir / f"{os_id}.md").write_text(md, encoding="utf-8")
            # 3) índice vectorial
            n = indexar(store, md, os_id, version, sha)
            # 4) extracción estructurada
            attrs = extract.extraer_atributos(llm, os_id, md, res.usage)
            # 5) registrar documento y atributos (al final: si algo falla, se reintenta)
            with db.tx(conn):
                db.upsert_documento(conn, os_id, path.name, sha, version)
                db.delete_atributos(conn, os_id)
                db.insert_atributos(conn, extract.filas_largas(os_id, version, attrs))
                n_faq = db.invalidar_faqs(conn, os_id, sha)
            if n_faq:
                log.info("%s: %d FAQs pasaron a 'revisar'", os_id, n_faq)
            log.info("%s: %d chunks, atributos extraídos", os_id, n)
            res.procesados.append(os_id)
        except Exception as e:  # noqa: BLE001 - se reporta y se sigue con las demás
            log.exception("Error procesando %s", os_id)
            res.errores[os_id] = str(e)

    # PDFs que ya no están → inactivos
    for row in db.list_documentos(conn, solo_activos=True):
        if row["os_id"] not in pdfs:
            with db.tx(conn):
                db.set_activo(conn, row["os_id"], False)
            res.inactivados.append(row["os_id"])

    if res.hubo_cambios or not settings.xlsx_path.exists():
        try:
            extract.exportar_xlsx(conn, settings.xlsx_path)
        except PermissionError:
            log.warning("No se pudo escribir %s (¿está abierto en Excel?)", settings.xlsx_path)
    return res
