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


def test_doc_parser_extracts_xlsx_hwpx_csv_ipynb_and_plain_text(tmp_path: Path) -> None:
    import json
    import zipfile

    settings = _make_settings(tmp_path)
    materials_dir = settings.paths.obsidian_vault / "02-Areas" / "CS101" / "materials"
    materials_dir.mkdir(parents=True, exist_ok=True)

    # 1. Minimal valid .xlsx workbook with sharedStrings + inlineStr
    xlsx_path = materials_dir / "grades.xlsx"
    with zipfile.ZipFile(xlsx_path, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Schedule" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/sharedStrings.xml",
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>Week 1</t></si><si><t>Linear Regression</t></si></sst>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1">'
            '<c r="A1" t="s"><v>0</v></c>'
            '<c r="B1" t="s"><v>1</v></c>'
            '<c r="C1" t="inlineStr"><is><t>Quiz 10%</t></is></c>'
            "</row></sheetData></worksheet>",
        )

    # 2. Minimal valid .hwpx document
    hwpx_path = materials_dir / "report_guide.hwpx"
    with zipfile.ZipFile(hwpx_path, "w") as zf:
        zf.writestr(
            "Contents/section0.xml",
            '<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" '
            'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">'
            "<hp:p><hp:run><hp:t>중간고사 과제 제출 안내</hp:t></hp:run></hp:p>"
            "</hs:sec>",
        )

    # 3. CSV, Markdown, Python, Jupyter Notebook
    csv_path = materials_dir / "teams.csv"
    csv_path.write_text("Team,Topic\nA,Transformer\n", encoding="utf-8")

    md_path = materials_dir / "README_lab.md"
    md_path.write_text("# Lab 3\nRun pytest before submitting.", encoding="utf-8")

    ipynb_path = materials_dir / "lab4.ipynb"
    ipynb_path.write_text(
        json.dumps(
            {
                "cells": [
                    {"cell_type": "markdown", "source": ["## Gradient Descent\n"]},
                    {"cell_type": "code", "source": ["lr = 0.01\n", "print(lr)"]},
                ]
            }
        ),
        encoding="utf-8",
    )

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "ML", "2026-2", materials_dir.parent)
        files = [
            ("m_xlsx", xlsx_path),
            ("m_hwpx", hwpx_path),
            ("m_csv", csv_path),
            ("m_md", md_path),
            ("m_ipynb", ipynb_path),
        ]
        for mid, fpath in files:
            db.upsert_material(
                material_id=mid,
                course_id="101",
                file_name=fpath.name,
                remote_url=f"https://canvas.ssu.ac.kr/files/{mid}",
                local_path=fpath,
                remote_updated_at="2026-12-01T00:00:00+09:00",
                downloaded_at="2026-12-01T01:00:00+09:00",
            )

        res = DocParser(settings=settings, db=db).parse_all(dry_run=False)
        assert res.parsed == 5
        assert res.failed == 0
        assert res.skipped_unsupported == 0

        xlsx_txt = read_cached_text(settings.paths.extracted_text_dir, "m_xlsx") or ""
        assert "[Sheet: Schedule]" in xlsx_txt
        assert "Week 1 | Linear Regression | Quiz 10%" in xlsx_txt

        hwpx_txt = read_cached_text(settings.paths.extracted_text_dir, "m_hwpx") or ""
        assert "중간고사 과제 제출 안내" in hwpx_txt

        csv_txt = read_cached_text(settings.paths.extracted_text_dir, "m_csv") or ""
        assert "A | Transformer" in csv_txt

        md_txt = read_cached_text(settings.paths.extracted_text_dir, "m_md") or ""
        assert "Run pytest before submitting." in md_txt

        nb_txt = read_cached_text(settings.paths.extracted_text_dir, "m_ipynb") or ""
        assert "Gradient Descent" in nb_txt
        assert "lr = 0.01" in nb_txt
