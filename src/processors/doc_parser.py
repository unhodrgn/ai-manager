"""Document text extractor for downloaded LMS course materials."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import posixpath
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from src.config import Settings
from src.storage.db import Database

logger = logging.getLogger(__name__)

_PLAIN_TEXT_EXTENSIONS: frozenset[str] = frozenset({".txt", ".md", ".py"})

SUPPORTED_PARSE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pdf",
        ".docx",
        ".pptx",
        ".xlsx",
        ".hwpx",
        ".txt",
        ".md",
        ".csv",
        ".py",
        ".ipynb",
    }
)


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


def _xml_localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def extract_xlsx_text(path: Path, max_rows_per_sheet: int = 500) -> str:
    """Extract worksheet text from an .xlsx workbook using Python stdlib zipfile + XML."""
    sheets_out: list[str] = []
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root:
                if _xml_localname(si.tag) != "si":
                    continue
                parts = [
                    elem.text or ""
                    for elem in si.iter()
                    if _xml_localname(elem.tag) == "t" and elem.text
                ]
                shared_strings.append("".join(parts))

        sheet_targets: list[tuple[str, str]] = []
        if "xl/workbook.xml" in names:
            rel_map: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                for rel in rels_root:
                    if _xml_localname(rel.tag) != "Relationship":
                        continue
                    rid = rel.attrib.get("Id", "")
                    target = rel.attrib.get("Target", "")
                    if rid and target:
                        norm = target.lstrip("/")
                        if not norm.startswith("xl/"):
                            norm = posixpath.normpath(posixpath.join("xl", norm))
                        rel_map[rid] = norm

            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            for elem in wb_root.iter():
                if _xml_localname(elem.tag) != "sheet":
                    continue
                sheet_name = elem.attrib.get("name") or "Sheet"
                rid = next(
                    (v for k, v in elem.attrib.items() if _xml_localname(k) == "id"),
                    "",
                )
                target_path = rel_map.get(rid)
                if target_path and target_path in names:
                    sheet_targets.append((sheet_name, target_path))

        if not sheet_targets:
            for idx, entry in enumerate(
                sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
                start=1,
            ):
                sheet_targets.append((f"Sheet{idx}", entry))

        for sheet_name, target_path in sheet_targets:
            sheet_root = ET.fromstring(zf.read(target_path))
            row_lines: list[str] = []
            for row_elem in sheet_root.iter():
                if _xml_localname(row_elem.tag) != "row":
                    continue
                if len(row_lines) >= max_rows_per_sheet:
                    break
                cells: list[str] = []
                for cell in row_elem:
                    if _xml_localname(cell.tag) != "c":
                        continue
                    cell_type = cell.attrib.get("t", "")
                    value = ""
                    if cell_type == "inlineStr":
                        value = "".join(
                            t.text or ""
                            for t in cell.iter()
                            if _xml_localname(t.tag) == "t" and t.text
                        )
                    else:
                        v_elem = next(
                            (child for child in cell if _xml_localname(child.tag) == "v"),
                            None,
                        )
                        raw_v = (v_elem.text or "").strip() if v_elem is not None else ""
                        if cell_type == "s" and raw_v.isdigit():
                            idx = int(raw_v)
                            value = shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
                        elif cell_type == "b":
                            value = "TRUE" if raw_v == "1" else "FALSE" if raw_v == "0" else raw_v
                        else:
                            value = raw_v
                    cleaned = value.strip()
                    if cleaned:
                        cells.append(cleaned)
                if cells:
                    row_lines.append(" | ".join(cells))
            if row_lines:
                sheets_out.append(f"[Sheet: {sheet_name}]\n" + "\n".join(row_lines))

    return "\n\n".join(sheets_out)


def extract_hwpx_text(path: Path) -> str:
    """Extract paragraph text from a Korean .hwpx (OWPML ZIP/XML) document."""
    sections_out: list[str] = []
    with zipfile.ZipFile(path, "r") as zf:
        section_entries = sorted(
            n for n in zf.namelist() if n.startswith("Contents/section") and n.endswith(".xml")
        )
        for entry in section_entries:
            root = ET.fromstring(zf.read(entry))
            paragraphs: list[str] = []
            for p_elem in root.iter():
                if _xml_localname(p_elem.tag) != "p":
                    continue
                chunks = [
                    t.text or ""
                    for t in p_elem.iter()
                    if _xml_localname(t.tag) == "t" and t.text
                ]
                line = "".join(chunks).strip()
                if line:
                    paragraphs.append(line)
            if paragraphs:
                sections_out.append("\n".join(paragraphs))
    return "\n\n".join(sections_out)


def extract_plain_text(path: Path, max_chars: int = 200_000) -> str:
    """Read UTF-8 plain text / Markdown / Python source files."""
    text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if len(text) > max_chars:
        return text[:max_chars]
    return text


def extract_csv_text(path: Path, max_rows: int = 500) -> str:
    """Extract readable rows from a .csv file."""
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(raw))
    lines: list[str] = []
    for row in reader:
        if len(lines) >= max_rows:
            break
        cells = [cell.strip() for cell in row if cell.strip()]
        if cells:
            lines.append(" | ".join(cells))
    return "\n".join(lines)


def extract_ipynb_text(path: Path) -> str:
    """Extract markdown and code cell sources from a Jupyter Notebook (.ipynb)."""
    data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    cells = data.get("cells") or []
    parts: list[str] = []
    for idx, cell in enumerate(cells, start=1):
        if not isinstance(cell, dict):
            continue
        cell_type = str(cell.get("cell_type") or "cell").capitalize()
        source = cell.get("source")
        if isinstance(source, list):
            text = "".join(str(line) for line in source).strip()
        elif isinstance(source, str):
            text = source.strip()
        else:
            text = ""
        if text:
            parts.append(f"[{cell_type} {idx}]\n{text}")
    return "\n\n".join(parts)


def extract_text_for_file(path: Path, max_pdf_pages: int = 15) -> str:
    """Dispatch text extraction by file extension."""
    ext = path.suffix.lower()
    if ext == ".pdf":
        return extract_pdf_text(path, max_pages=max_pdf_pages)
    if ext == ".docx":
        return extract_docx_text(path)
    if ext == ".pptx":
        return extract_pptx_text(path)
    if ext == ".xlsx":
        return extract_xlsx_text(path)
    if ext == ".hwpx":
        return extract_hwpx_text(path)
    if ext == ".csv":
        return extract_csv_text(path)
    if ext == ".ipynb":
        return extract_ipynb_text(path)
    if ext in _PLAIN_TEXT_EXTENSIONS:
        return extract_plain_text(path)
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
