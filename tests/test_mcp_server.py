"""Unit tests for local read-only MCP server tools."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from src.agent.mcp_server import MCPService
from src.config import (
    AISettings,
    AppSettings,
    GoogleSettings,
    LMSSettings,
    PathsSettings,
    Settings,
    SyncSettings,
)
from src.processors.doc_parser import get_cached_text_path
from src.storage.db import Database


class _FakeGCal:
    def get_events_for_date(self, target_date):
        return [
            {
                "calendar_id": "primary",
                "calendar_name": "Primary",
                "event_id": "e1",
                "summary": "Algorithms Lecture",
                "start": "2026-12-09T13:00:00+09:00",
                "end": "2026-12-09T14:30:00+09:00",
                "all_day": False,
            }
        ]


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
            extracted_text_dir=tmp_path / "data" / "extracted_text",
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
        sync=SyncSettings(),
        ai=AISettings(),
    )


def test_mcp_service_all_seven_read_only_tools(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    now = datetime.now(tz)
    upcoming_due = (now + timedelta(days=2)).isoformat()
    overdue_due = (now - timedelta(days=2)).isoformat()

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        db.upsert_assignment(
            assignment_id="a_upcoming",
            course_id="101",
            title="Upcoming Lab",
            due_at=upcoming_due,
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/1",
            description_raw="Build graph",
            last_updated=now.isoformat(),
        )
        db.upsert_assignment(
            assignment_id="a_overdue",
            course_id="101",
            title="Overdue Lab",
            due_at=overdue_due,
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/2",
            description_raw="Old lab",
            last_updated=now.isoformat(),
        )
        db.upsert_announcement(
            announcement_id="ann1",
            course_id="101",
            title="Exam Room Changed",
            posted_at=now.isoformat(),
            raw_text="Room 301",
        )
        db.update_announcement_summary("ann1", "- Yêu cầu cốt lõi: Đổi phòng thi", True)
        db.upsert_email(
            email_id="e1",
            sender="prof@ssu.ac.kr",
            subject="Midterm Scope",
            received_at=now.isoformat(),
            snippet="Chapters 1-5",
            is_unread=1,
            fetched_at=now.isoformat(),
        )

        mat_path = tmp_path / "SecondBrain" / "02-Areas" / "Algorithms" / "materials" / "notes.pdf"
        db.upsert_material(
            material_id="m1",
            course_id="101",
            file_name="notes.pdf",
            remote_url="https://canvas.ssu.ac.kr/files/m1",
            local_path=mat_path,
            remote_updated_at=now.isoformat(),
            downloaded_at=now.isoformat(),
        )
        cache_file = get_cached_text_path(settings.paths.extracted_text_dir, "m1")
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(
            "Week 3 covers Dijkstra shortest path and Bellman-Ford.", encoding="utf-8"
        )

        db.upsert_daily_brief(
            "2026-12-09",
            morning_plan_md="## Morning Plan",
            evening_review_md="## Evening Review",
        )

        svc = MCPService(settings=settings, db=db, gcal_syncer=_FakeGCal())  # type: ignore[arg-type]

        deadlines_all = svc.get_deadlines(days_ahead=7, include_overdue=True)
        assert deadlines_all["count"] == 2
        deadlines_no_overdue = svc.get_deadlines(days_ahead=7, include_overdue=False)
        assert [d["id"] for d in deadlines_no_overdue["deadlines"]] == ["a_upcoming"]

        sched = svc.get_today_schedule("2026-12-09")
        assert sched["count"] == 1
        assert sched["events"][0]["summary"] == "Algorithms Lecture"

        anns = svc.get_recent_announcements(limit=15, urgent_only=True)
        assert anns["count"] == 1
        assert anns["announcements"][0]["is_urgent"] is True

        emails = svc.get_recent_emails(limit=10)
        assert emails["count"] == 1
        assert emails["emails"][0]["subject"] == "Midterm Scope"

        # Content-based search inside extracted text cache
        mat_search = svc.search_and_read_material("Dijkstra")
        assert mat_search["count"] == 1
        assert mat_search["matches"][0]["local_path"] == str(mat_path)
        assert "Dijkstra" in mat_search["matches"][0]["text_snippet"]

        morning = svc.get_morning_brief("2026-12-09")
        assert morning["found"] is True
        assert morning["morning_plan_md"] == "## Morning Plan"

        evening = svc.get_evening_review("2026-12-09")
        assert evening["found"] is True
        assert evening["evening_review_md"] == "## Evening Review"
