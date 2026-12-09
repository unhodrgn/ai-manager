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


def test_planner_context_excludes_overdue_and_ended_events_and_sorts_urgent_first(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    now_kst = datetime(2026, 12, 10, 12, 0, tzinfo=tz)

    fake_genai = FakePlannerGenAI()
    fake_gcal = FakeGCalSyncer(
        events=[
            {
                "summary": "Ended Breakfast Meeting",
                "start": "2026-12-10T09:00:00+09:00",
                "end": "2026-12-10T10:00:00+09:00",
                "all_day": False,
            },
            {
                "summary": "Ongoing Lecture",
                "start": "2026-12-10T11:30:00+09:00",
                "end": "2026-12-10T13:00:00+09:00",
                "all_day": False,
            },
            {
                "summary": "Evening Study",
                "start": "2026-12-10T18:00:00+09:00",
                "end": "2026-12-10T19:00:00+09:00",
                "all_day": False,
            },
        ]
    )

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Cloud Computing", "2026-2", tmp_path / "Cloud")
        db.upsert_assignment(
            assignment_id="past",
            course_id="101",
            title="Past Overdue",
            due_at=(now_kst - timedelta(days=1)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        db.upsert_assignment(
            assignment_id="u_late",
            course_id="101",
            title="Urgent 30h",
            due_at=(now_kst + timedelta(hours=30)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        db.upsert_assignment(
            assignment_id="u_soon",
            course_id="101",
            title="Urgent 5h",
            due_at=(now_kst + timedelta(hours=5)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        db.upsert_assignment(
            assignment_id="future_5d",
            course_id="101",
            title="Future 5d",
            due_at=(now_kst + timedelta(days=5)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )

        planner = DailyPlanner(
            settings=settings,
            db=db,
            gcal_syncer=fake_gcal,  # type: ignore[arg-type]
            client=fake_genai,
            now_fn=lambda: now_kst,
        )
        planner.generate_morning_brief("2026-12-10", dry_run=True)

        ctx = json.loads(fake_genai.calls[0]["contents"])
        assert [ev["summary"] for ev in ctx["busy_events"]] == [
            "Ongoing Lecture",
            "Evening Study",
        ]
        assert [d["title"] for d in ctx["urgent_deadlines"]] == ["Urgent 5h", "Urgent 30h"]
        assert ctx["urgent_deadlines"][0]["remaining_time"] == "còn 5h"
        assert [d["title"] for d in ctx["upcoming_deadlines"]] == ["Future 5d"]
        assert all(d["title"] != "Past Overdue" for d in ctx["pending_deadlines"])
        # At 12:00 KST, elapsed morning (09:00-11:30) must NOT be reported as free
        assert ctx["free_blocks_kst"] == [
            {"start": "13:00", "end": "18:00", "duration_minutes": 300},
            {"start": "19:00", "end": "22:00", "duration_minutes": 180},
        ]


def test_compute_free_blocks_clamps_elapsed_hours_with_not_before() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Seoul")
    events = [
        {
            "summary": "Afternoon Lab",
            "start": "2026-12-10T16:00:00+09:00",
            "end": "2026-12-10T18:00:00+09:00",
            "all_day": False,
        }
    ]
    blocks = compute_free_blocks(
        date(2026, 12, 10),
        events,
        workday_start_hour=9,
        workday_end_hour=22,
        min_block_minutes=30,
        not_before=datetime(2026, 12, 10, 14, 7, tzinfo=tz),
    )
    assert blocks == [
        {"start": "14:10", "end": "16:00", "duration_minutes": 110},
        {"start": "18:00", "end": "22:00", "duration_minutes": 240},
    ]

    # After workday end -> no free blocks left
    late_blocks = compute_free_blocks(
        date(2026, 12, 10),
        events,
        workday_start_hour=9,
        workday_end_hour=22,
        min_block_minutes=30,
        not_before=datetime(2026, 12, 10, 22, 15, tzinfo=tz),
    )
    assert late_blocks == []


def test_planner_retries_transient_503_on_generate_morning_brief(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    sleep_delays: list[float] = []

    class _FlakyPlannerGenAI:
        def __init__(self) -> None:
            self.attempts = 0
            parent = self

            class _Models:
                def generate_content(self, *, model: str, contents: str, config: Any) -> _FakeResponse:
                    parent.attempts += 1
                    if parent.attempts == 1:
                        raise RuntimeError("503 UNAVAILABLE. high demand")
                    return _FakeResponse("## 🌅 Tổng quan hôm nay (2026-12-10 KST)\nRecovered!")

            self.models = _Models()

    with Database(settings.paths.database) as db:
        db.initialize()
        flaky = _FlakyPlannerGenAI()
        planner = DailyPlanner(
            settings=settings,
            db=db,
            gcal_syncer=FakeGCalSyncer(),  # type: ignore[arg-type]
            client=flaky,
            sleep_fn=sleep_delays.append,
        )
        result = planner.generate_morning_brief("2026-12-10", dry_run=True)
        assert "Recovered!" in result
        assert flaky.attempts == 2
        assert sleep_delays == [5.0]
