"""Unit tests for document parser (.pdf, .docx, .pptx, graceful .hwp skip, idempotency)."""

from __future__ import annotations

import logging
from pathlib import Path

import pymupdf
import pytest
from docx import Document
from pptx import Presentation

from src.config import (
    AISettings,
    AppSettings,
    GoogleSettings,
    LMSSettings,
    PathsSettings,
    Settings,
    SyncSettings,
)
from src.processors.doc_parser import DocParser, read_cached_text
from src.storage.db import Database


def _make_settings(tmp_path: Path, max_pdf_pages: int = 2) -> Settings:
    return Settings(
        app=AppSettings(
            timezone="Asia/Seoul",
            log_level="INFO",
            log_file=tmp_path / "logs" / "app.log",
            log_max_bytes=1024 * 1024,
            log_backup_count=2,
        ),
        paths=PathsSettings(
            obsidian_vault=tmp_path / "SecondBrain",
            obsidian_areas_dir="02-Areas",
            obsidian_dashboard_file="LMS_Dashboard.md",
            database=tmp_path / "data" / "state.db",
            extracted_text_dir=tmp_path / "data" / "extracted_text",
        ),
        lms=LMSSettings(
            base_url="https://canvas.ssu.ac.kr",
            request_timeout_seconds=10,
            per_page=100,
            announcements_lookback_days=180,
            download_materials=True,
            max_file_size_mb=50,
            allowed_extensions=(".pdf", ".docx", ".pptx", ".hwp"),
        ),
        google=GoogleSettings(),
        sync=SyncSettings(max_pdf_pages_for_ai=max_pdf_pages),
        ai=AISettings(),
    )


def test_doc_parser_extracts_pdf_docx_pptx_skips_hwp_and_is_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _make_settings(tmp_path, max_pdf_pages=2)
    materials_dir = settings.paths.obsidian_vault / "02-Areas" / "CS101" / "materials"
    materials_dir.mkdir(parents=True, exist_ok=True)

    # 1. Create 4-page PDF (should cap at 2 pages)
    pdf_path = materials_dir / "slides.pdf"
    pdf_doc = pymupdf.open()
    for i in range(1, 5):
        page = pdf_doc.new_page()
        page.insert_text((72, 72), f"Lecture Page {i}")
    pdf_doc.save(str(pdf_path))
    pdf_doc.close()

    # 2. Create .docx
    docx_path = materials_dir / "syllabus.docx"
    docx_doc = Document()
    docx_doc.add_paragraph("Course Grading Policy: 40% Midterm")
    docx_doc.save(str(docx_path))

    # 3. Create .pptx
    pptx_path = materials_dir / "week2.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Dynamic Programming"
    prs.save(str(pptx_path))

    # 4. Create unsupported .hwp binary
    hwp_path = materials_dir / "notice.hwp"
    hwp_path.write_bytes(b"HWP-BINARY-DATA")

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", materials_dir.parent)
        for mid, fpath in [
            ("m_pdf", pdf_path),
            ("m_docx", docx_path),
            ("m_pptx", pptx_path),
            ("m_hwp", hwp_path),
        ]:
            db.upsert_material(
                material_id=mid,
                course_id="101",
                file_name=fpath.name,
                remote_url=f"https://canvas.ssu.ac.kr/files/{mid}",
                local_path=fpath,
                remote_updated_at="2026-12-01T00:00:00+09:00",
                downloaded_at="2026-12-01T01:00:00+09:00",
            )

        parser = DocParser(settings=settings, db=db)
        with caplog.at_level(logging.INFO):
            run1 = parser.parse_all(dry_run=False)

        assert run1.status == "SUCCESS"
        assert run1.parsed == 3
        assert run1.skipped_unsupported == 1
        assert run1.failed == 0
        assert "Skipping unsupported material format 'notice.hwp'" in caplog.text

        pdf_text = read_cached_text(settings.paths.extracted_text_dir, "m_pdf")
        assert pdf_text is not None
        assert "Lecture Page 1" in pdf_text
        assert "Lecture Page 2" in pdf_text
        assert "Lecture Page 3" not in pdf_text  # Capped at max_pdf_pages_for_ai=2

        docx_text = read_cached_text(settings.paths.extracted_text_dir, "m_docx")
        assert docx_text is not None
        assert "Course Grading Policy" in docx_text

        pptx_text = read_cached_text(settings.paths.extracted_text_dir, "m_pptx")
        assert pptx_text is not None
        assert "Dynamic Programming" in pptx_text

        assert db.get_material("m_pdf")["extracted_text_hash"] is not None
        assert db.get_material("m_hwp")["extracted_text_hash"] is None

        # Run 2: completely idempotent — zero re-parses
        run2 = parser.parse_all(dry_run=False)
        assert run2.parsed == 0
        assert run2.skipped_unchanged == 3
        assert run2.skipped_unsupported == 1
