"""Unit tests for DailyPlanner free-slot calculation and Morning/Evening briefs."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from src.agent.planner import DailyPlanner, compute_free_blocks
from src.collectors.gcal_sync import GoogleCredentialsMissingError
from src.config import (
    AISettings,
    AppSettings,
    GoogleSettings,
    LMSSettings,
    PathsSettings,
    Settings,
    SyncSettings,
)
from src.storage.db import Database


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text


class FakePlannerGenAI:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        parent = self

        class _Models:
            def generate_content(self, *, model: str, contents: str, config: Any) -> _FakeResponse:
                parent.calls.append({"model": model, "contents": contents})
                ctx = json.loads(contents)
                if "tomorrow_date" in ctx:
                    return _FakeResponse(
                        f"## 🌙 Tổng kết ngày ({ctx['target_date']} KST)\nReview done."
                    )
                return _FakeResponse(
                    f"## 🌅 Tổng quan hôm nay ({ctx['target_date']} KST)\n"
                    f"Top priority mapped to {ctx['free_blocks_kst'][0]['start']}."
                )

        self.models = _Models()


class FakeGCalSyncer:
    def __init__(self, events: list[dict[str, Any]] | None = None, fail: bool = False) -> None:
        self._events = events or []
        self._fail = fail

    def get_events_for_date(self, target_date: date | str) -> list[dict[str, Any]]:
        if self._fail:
            raise GoogleCredentialsMissingError("Missing google_credentials.json")
        return self._events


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
        ai=AISettings(workday_start_hour=9, workday_end_hour=22, min_free_block_minutes=30),
    )


def test_compute_free_blocks_merges_overlaps_and_ignores_all_day() -> None:
    events = [
        {
            "summary": "University Holiday Banner",
            "start": "2026-12-09",
            "end": "2026-12-10",
            "all_day": True,
        },
        {
            "summary": "Class A",
            "start": "2026-12-09T10:00:00+09:00",
            "end": "2026-12-09T11:30:00+09:00",
            "all_day": False,
        },
        {
            "summary": "Overlapping Meeting",
            "start": "2026-12-09T11:00:00+09:00",
            "end": "2026-12-09T12:30:00+09:00",
            "all_day": False,
        },
        {
            "summary": "Short Call leaving 15-min gap",
            "start": "2026-12-09T12:45:00+09:00",
            "end": "2026-12-09T14:00:00+09:00",
            "all_day": False,
        },
    ]
    blocks = compute_free_blocks(
        date(2026, 12, 9),
        events,
        workday_start_hour=9,
        workday_end_hour=22,
        min_block_minutes=30,
    )
    assert blocks == [
        {"start": "09:00", "end": "10:00", "duration_minutes": 60},
        {"start": "14:00", "end": "22:00", "duration_minutes": 480},
    ]


def test_generate_morning_and_evening_briefs_and_fallback(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake_genai = FakePlannerGenAI()
    fake_gcal = FakeGCalSyncer(
        events=[
            {
                "summary": "Cloud Computing Lecture",
                "start": "2026-12-09T10:30:00+09:00",
                "end": "2026-12-09T12:00:00+09:00",
                "all_day": False,
            }
        ]
    )

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Cloud Computing", "2026-2", tmp_path / "Cloud")
        db.upsert_assignment(
            assignment_id="a1",
            course_id="101",
            title="Final Project",
            due_at="2026-12-14T23:59:00+09:00",
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
            description_raw="Build app",
            last_updated="2026-12-09T08:00:00+09:00",
        )

        planner = DailyPlanner(
            settings=settings, db=db, gcal_syncer=fake_gcal, client=fake_genai  # type: ignore[arg-type]
        )
        morning = planner.generate_morning_brief("2026-12-09")
        assert "2026-12-09 KST" in morning
        assert "09:00" in morning

        evening = planner.generate_evening_review("2026-12-09")
        assert "Tổng kết ngày (2026-12-09 KST)" in evening

        row = db.get_daily_brief("2026-12-09")
        assert row is not None
        assert row["morning_plan_md"] == morning
        assert row["evening_review_md"] == evening

        # Graceful fallback when Google credentials are missing
        planner_no_gcal = DailyPlanner(
            settings=settings,
            db=db,
            gcal_syncer=FakeGCalSyncer(fail=True),  # type: ignore[arg-type]
            client=fake_genai,
        )
        fallback_morning = planner_no_gcal.generate_morning_brief("2026-12-10", dry_run=True)
        assert "2026-12-10 KST" in fallback_morning
        assert db.get_daily_brief("2026-12-10") is None
