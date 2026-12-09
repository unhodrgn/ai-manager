"""Unit tests for Obsidian LMS_Dashboard.md generation and CLI resilience."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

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
            show_overdue=False,
            urgent_within_hours=48,
            recent_items_days=7,
        ),
        google=GoogleSettings(),
    )


def test_obsidian_dashboard_renders_urgency_first_present_future_only(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    vault = settings.paths.obsidian_vault
    user_note = vault / "00-Inbox" / "MyNote.md"
    user_note.parent.mkdir(parents=True, exist_ok=True)
    user_note.write_text("# My Personal Note\nDo not touch!", encoding="utf-8")

    tz = ZoneInfo("Asia/Seoul")
    now_kst = datetime(2026, 12, 10, 9, 0, tzinfo=tz)

    with Database(settings.paths.database) as db:
        db.initialize()
        course_dir = vault / "02-Areas" / "알고리즘 (01반)"
        db.upsert_course("101", "CSE201", "알고리즘 (01반)", "2026-2", course_dir)

        # Past/overdue assignment -> MUST be excluded
        db.upsert_assignment(
            assignment_id="a_overdue",
            course_id="101",
            title="Past Overdue HW",
            due_at=(now_kst - timedelta(hours=3)).isoformat(),
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/overdue",
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Already submitted upcoming assignment -> MUST be excluded
        db.upsert_assignment(
            assignment_id="a_submitted",
            course_id="101",
            title="Completed Lab",
            due_at=(now_kst + timedelta(hours=10)).isoformat(),
            submitted=1,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/sub",
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Urgent +27h (còn 1d 3h)
        db.upsert_assignment(
            assignment_id="a_urgent_2",
            course_id="101",
            title="Lab | 2",
            due_at=(now_kst + timedelta(hours=27)).isoformat(),
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/u2",
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Urgent +5h (còn 5h) — should appear BEFORE Lab | 2
        db.upsert_assignment(
            assignment_id="a_urgent_1",
            course_id="101",
            title="Lab | 1",
            due_at=(now_kst + timedelta(hours=5)).isoformat(),
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/u1",
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Later >48h (+5 days)
        db.upsert_assignment(
            assignment_id="a_later",
            course_id="101",
            title="Final Project",
            due_at=(now_kst + timedelta(days=5)).isoformat(),
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/later",
            description_raw="",
            last_updated=now_kst.isoformat(),
        )

        # Recent urgent announcement (2 days ago -> included)
        db.upsert_announcement(
            announcement_id="ann_recent",
            course_id="101",
            title="Final Exam Room",
            posted_at=(now_kst - timedelta(days=2)).isoformat(),
            raw_text="Details",
        )
        db.update_announcement_summary("ann_recent", "- Phòng thi đổi sang 301", True)
        # Stale announcement (15 days ago -> excluded)
        db.upsert_announcement(
            announcement_id="ann_old",
            course_id="101",
            title="Stale Old Notice",
            posted_at=(now_kst - timedelta(days=15)).isoformat(),
            raw_text="Old",
        )

        # Recent unread email (1 day ago -> included) + stale email (10 days ago -> excluded)
        db.upsert_email(
            email_id="em_recent",
            sender="prof@ssu.ac.kr",
            subject="Project Submission Link",
            received_at=(now_kst - timedelta(days=1)).isoformat(),
            snippet="Submit by Friday",
            is_unread=1,
            fetched_at=now_kst.isoformat(),
        )
        db.upsert_email(
            email_id="em_old",
            sender="prof@ssu.ac.kr",
            subject="Stale Old Email",
            received_at=(now_kst - timedelta(days=10)).isoformat(),
            snippet="Old mail",
            is_unread=1,
            fetched_at=now_kst.isoformat(),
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
        dry_summary = ObsidianDashboardGenerator(settings, db).generate(
            dry_run=True, now=now_kst
        )
        assert dry_summary.deadlines_count == 3
        assert dry_summary.announcements_count == 1
        assert not (vault / "LMS_Dashboard.md").exists()

        summary = ObsidianDashboardGenerator(settings, db).generate(
            dry_run=False, now=now_kst
        )
        assert summary.status == "SUCCESS"
        assert summary.active_courses_count == 1
        assert summary.deadlines_count == 3
        assert summary.announcements_count == 1
        assert summary.materials_count == 1

        content = (vault / "LMS_Dashboard.md").read_text(encoding="utf-8")
        # Excluded items
        assert "Past Overdue HW" not in content
        assert "Completed Lab" not in content
        assert "Stale Old Notice" not in content
        assert "Stale Old Email" not in content
        assert "🔴 Overdue" not in content

        # Urgency-first ordering: Lab | 1 (còn 5h) < Lab | 2 (còn 1d 3h) < Final Project (còn 5d)
        assert "## 🔥 Gấp (Trong 48h & Khẩn cấp)" in content
        assert "## 📅 Sắp tới (Sau 48h)" in content
        assert "còn 5h" in content
        assert "còn 1d 3h" in content
        assert content.index("Lab \\| 1") < content.index("Lab \\| 2") < content.index("Final Project")
        assert "Final Exam Room" in content
        assert "Project Submission Link" in content
        assert "[[02-Areas/알고리즘 (01반)/materials/Week01.pdf|Week01.pdf]]" in content
        assert "**Active Courses:** 1" in content

        # User note completely untouched & no stray .tmp file
        assert user_note.read_text(encoding="utf-8") == "# My Personal Note\nDo not touch!"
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
