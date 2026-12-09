"""Document text extractor for downloaded LMS course materials."""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from src.config import Settings
from src.storage.db import Database

logger = logging.getLogger(__name__)

SUPPORTED_PARSE_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".docx", ".pptx"})


@dataclass
class DocParseSummary:
    """Structured summary of a document parsing run."""

    status: str = "SUCCESS"
    dry_run: bool = False
    parsed: int = 0
    skipped_unchanged: int = 0
    skipped_unsupported: int = 0
    skipped_missing: int = 0
    failed: int = 0
    planned_actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def get_cached_text_path(extracted_text_dir: Path, material_id: str) -> Path:
    """Return the cache file path for a material's extracted text."""
    return Path(extracted_text_dir) / f"{material_id}.txt"


def read_cached_text(extracted_text_dir: Path, material_id: str) -> str | None:
    """Read cached extracted text if available on disk."""
    cache_path = get_cached_text_path(extracted_text_dir, material_id)
    if not cache_path.exists():
        return None
    return cache_path.read_text(encoding="utf-8")


def extract_pdf_text(path: Path, max_pages: int = 15) -> str:
    """Extract text from a PDF file up to max_pages using PyMuPDF."""
    import pymupdf

    pages_text: list[str] = []
    with pymupdf.open(str(path)) as doc:
        limit = len(doc) if max_pages <= 0 else min(len(doc), max_pages)
        for idx in range(limit):
            text = doc[idx].get_text("text") or ""
            stripped = text.strip()
            if stripped:
                pages_text.append(f"[Page {idx + 1}]\n{stripped}")
    return "\n\n".join(pages_text)


def extract_docx_text(path: Path) -> str:
    """Extract paragraph and table text from a .docx document."""
    from docx import Document

    doc = Document(str(path))
    parts: list[str] = []

    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            parts.append(text)

    for table in doc.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                parts.append(" | ".join(cells))

    return "\n".join(parts)


def extract_pptx_text(path: Path) -> str:
    """Extract slide text and table text from a .pptx presentation."""
    from pptx import Presentation

    prs = Presentation(str(path))
    slides_text: list[str] = []

    for idx, slide in enumerate(prs.slides, start=1):
        items: list[str] = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                text = shape.text_frame.text.strip()
                if text:
                    items.append(text)
            elif getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if cells:
                        items.append(" | ".join(cells))
        if items:
            slides_text.append(f"[Slide {idx}]\n" + "\n".join(items))

    return "\n\n".join(slides_text)


def extract_text_for_file(path: Path, max_pdf_pages: int = 15) -> str:
    """Dispatch text extraction by file extension."""
    ext = path.suffix.lower()
    if ext == ".pdf":
        return extract_pdf_text(path, max_pages=max_pdf_pages)
    if ext == ".docx":
        return extract_docx_text(path)
    if ext == ".pptx":
        return extract_pptx_text(path)
    raise ValueError(f"Unsupported extension for document parsing: {ext}")


class DocParser:
    """Extracts and caches text from downloaded course materials idempotently."""

    def __init__(self, settings: Settings, db: Database | None) -> None:
        self.settings = settings
        self.db = db

    def parse_all(self, dry_run: bool = False) -> DocParseSummary:
        """Parse newly downloaded or uncached materials in SQLite."""
        summary = DocParseSummary(dry_run=dry_run)
        if self.db is None:
            return summary

        run_id: int | None = None
        if not dry_run:
            self.db.initialize()
            run_id = self.db.start_sync_run("parse")

        try:
            materials = self.db.get_downloaded_materials(active_courses_only=True)
            cache_dir = self.settings.paths.extracted_text_dir
            max_pdf_pages = self.settings.sync.max_pdf_pages_for_ai

            for row in materials:
                material_id = str(row["id"])
                local_path = Path(str(row["local_path"]))
                ext = local_path.suffix.lower()

                if ext not in SUPPORTED_PARSE_EXTENSIONS:
                    logger.info(
                        "Skipping unsupported material format '%s' (%s).",
                        local_path.name,
                        ext or "no extension",
                    )
                    summary.skipped_unsupported += 1
                    continue

                if not local_path.exists():
                    logger.warning("Material file missing on disk, skipping: %s", local_path)
                    summary.skipped_missing += 1
                    continue

                cache_path = get_cached_text_path(cache_dir, material_id)
                existing_hash = str(row["extracted_text_hash"] or "").strip()
                if existing_hash and cache_path.exists():
                    summary.skipped_unchanged += 1
                    continue

                if dry_run:
                    summary.parsed += 1
                    summary.planned_actions.append(
                        f"[PARSE] Extract text from '{local_path.name}' -> {cache_path}"
                    )
                    continue

                try:
                    extracted = extract_text_for_file(local_path, max_pdf_pages=max_pdf_pages)
                    text_hash = hashlib.sha256(extracted.encode("utf-8")).hexdigest()

                    cache_dir.mkdir(parents=True, exist_ok=True)
                    tmp_path = cache_path.with_name(f".{cache_path.name}.tmp")
                    tmp_path.write_text(extracted, encoding="utf-8")
                    os.replace(tmp_path, cache_path)

                    self.db.update_material_extracted_hash(material_id, text_hash)
                    summary.parsed += 1
                except Exception as exc:
                    summary.failed += 1
                    summary.errors.append(f"{local_path.name}: {exc}")
                    logger.exception("Failed to parse material '%s': %s", local_path, exc)

            if not dry_run and run_id is not None:
                msg = (
                    f"parsed={summary.parsed}, "
                    f"skipped_unchanged={summary.skipped_unchanged}, "
                    f"skipped_unsupported={summary.skipped_unsupported}, "
                    f"failed={summary.failed}"
                )
                self.db.finish_sync_run(run_id, "SUCCESS", msg)

            logger.info(
                "Document parsing completed (dry_run=%s): parsed=%d, unchanged=%d, "
                "unsupported=%d, missing=%d, failed=%d",
                dry_run,
                summary.parsed,
                summary.skipped_unchanged,
                summary.skipped_unsupported,
                summary.skipped_missing,
                summary.failed,
            )
            return summary

        except Exception as exc:
            summary.status = "FAILED"
            summary.errors.append(str(exc))
            if not dry_run and run_id is not None:
                self.db.finish_sync_run(run_id, "FAILED", str(exc))
            raise
