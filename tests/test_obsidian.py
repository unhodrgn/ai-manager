"""Unit tests for Obsidian LMS_Dashboard.md generation and CLI resilience."""

from __future__ import annotations

from pathlib import Path

from scripts import run_sync
from src.config import AppSettings, GoogleSettings, LMSSettings, PathsSettings, Settings
from src.storage.db import Database
from src.storage.obsidian import ObsidianDashboardGenerator


def _make_settings(tmp_path: Path) -> Settings:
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
            google_credentials=tmp_path / "config" / "google_credentials.json",
            google_token=tmp_path / "config" / "google_token.json",
        ),
        lms=LMSSettings(
            base_url="https://canvas.ssu.ac.kr",
            request_timeout_seconds=10,
            per_page=100,
            announcements_lookback_days=180,
            download_materials=True,
            max_file_size_mb=50,
            allowed_extensions=(".pdf",),
        ),
        google=GoogleSettings(),
    )


def test_obsidian_dashboard_renders_all_sections_without_touching_user_notes(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    vault = settings.paths.obsidian_vault
    user_note = vault / "00-Inbox" / "MyNote.md"
    user_note.parent.mkdir(parents=True, exist_ok=True)
    user_note.write_text("# My Personal Note\nDo not touch!", encoding="utf-8")

    with Database(settings.paths.database) as db:
        db.initialize()
        course_dir = vault / "02-Areas" / "알고리즘 (01반)"
        db.upsert_course("101", "CSE201", "알고리즘 (01반)", "2026-2", course_dir)

        db.upsert_assignment(
            assignment_id="a1",
            course_id="101",
            title="Lab | 1",
            due_at="2020-01-01T23:59:00+09:00",
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
            description_raw="",
            last_updated="2026-12-01T00:00:00+09:00",
        )
        db.upsert_assignment(
            assignment_id="a2",
            course_id="101",
            title="Lab 2",
            due_at="2099-12-31T23:59:00+09:00",
            submitted=1,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a2",
            description_raw="",
            last_updated="2026-12-01T00:00:00+09:00",
        )
        db.upsert_announcement(
            announcement_id="ann1",
            course_id="101",
            title="Midterm Info",
            posted_at="2026-12-08T14:00:00+09:00",
            raw_text="Details",
        )
        db.upsert_material(
            material_id="m1",
            course_id="101",
            file_name="Week01.pdf",
            remote_url="https://canvas.ssu.ac.kr/files/m1",
            local_path=course_dir / "materials" / "Week01.pdf",
            remote_updated_at="2026-12-01T09:00:00+09:00",
            downloaded_at="2026-12-01T10:00:00+09:00",
        )
        run_id = db.start_sync_run("lms", started_at="2026-12-09T08:00:00+00:00")
        db.finish_sync_run(
            run_id, "SUCCESS", "ok", finished_at="2026-12-09T08:01:00+00:00"
        )

        # Dry run must not write LMS_Dashboard.md
        dry_summary = ObsidianDashboardGenerator(settings, db).generate(dry_run=True)
        assert dry_summary.deadlines_count == 2
        assert not (vault / "LMS_Dashboard.md").exists()

        summary = ObsidianDashboardGenerator(settings, db).generate(dry_run=False)
        assert summary.status == "SUCCESS"
        assert summary.active_courses_count == 1
        assert summary.deadlines_count == 2
        assert summary.announcements_count == 1
        assert summary.materials_count == 1

        content = (vault / "LMS_Dashboard.md").read_text(encoding="utf-8")
        assert "## Overdue & Upcoming Deadlines" in content
        assert "Lab \\| 1" in content
        assert "🔴 Overdue" in content
        assert "✅ Submitted" in content
        assert "## Latest Announcements" in content
        assert "Midterm Info" in content
        assert "## Downloaded Materials" in content
        assert "[[02-Areas/알고리즘 (01반)/materials/Week01.pdf|Week01.pdf]]" in content
        assert "## Sync Metadata" in content
        assert "**Active Courses:** 1" in content

        # User note completely untouched
        assert user_note.read_text(encoding="utf-8") == "# My Personal Note\nDo not touch!"
        # No stray .tmp file left behind
        assert not (vault / ".LMS_Dashboard.md.tmp").exists()


def test_run_sync_skips_missing_google_credentials_gracefully(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cfg_path = tmp_path / "settings.yaml"
    vault = tmp_path / "SecondBrain"
    cfg_path.write_text(
        f"""
app:
  timezone: "Asia/Seoul"
  log_level: "INFO"
  log_file: '{tmp_path / "logs" / "app.log"}'
paths:
  obsidian_vault: '{vault}'
  obsidian_areas_dir: '02-Areas'
  obsidian_dashboard_file: 'LMS_Dashboard.md'
  database: '{tmp_path / "data" / "state.db"}'
  google_credentials: '{tmp_path / "config" / "google_credentials.json"}'
  google_token: '{tmp_path / "config" / "google_token.json"}'
lms:
  base_url: "https://canvas.ssu.ac.kr"
google:
  calendar_name: "LMS Deadlines"
""".strip(),
        encoding="utf-8",
    )

    exit_code_gcal = run_sync.main(["--only", "gcal", "--config", str(cfg_path)])
    assert exit_code_gcal == 0
    captured = capsys.readouterr().out
    assert "WARNING: Skipping Google Calendar sync" in captured

    exit_code_gmail = run_sync.main(["--only", "gmail", "--config", str(cfg_path)])
    assert exit_code_gmail == 0
    captured_gmail = capsys.readouterr().out
    assert "WARNING: Skipping Gmail sync" in captured_gmail
