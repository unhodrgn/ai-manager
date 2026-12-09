"""Unit tests for Google Calendar synchronization and daily busy-block lookup."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.collectors.gcal_sync import GCalSyncer, GoogleCredentialsMissingError
from src.config import AppSettings, GoogleSettings, LMSSettings, PathsSettings, Settings
from src.storage.db import Database


class _Exec:
    def __init__(self, payload: Any = None, exc: Exception | None = None) -> None:
        self._payload = payload
        self._exc = exc

    def execute(self) -> Any:
        if self._exc is not None:
            raise self._exc
        return self._payload


class FakeCalendarService:
    """In-memory mock of the Google Calendar v3 API resource."""

    def __init__(self) -> None:
        self.calendars_store: dict[str, dict[str, Any]] = {
            "primary": {
                "id": "primary",
                "summary": "Primary Calendar",
                "primary": True,
                "selected": True,
            }
        }
        self.events_store: dict[str, dict[str, dict[str, Any]]] = {"primary": {}}
        self._next_cal_id = 1
        self._next_event_id = 1
        self.insert_calls = 0
        self.update_calls = 0

    def calendarList(self) -> Any:
        parent = self

        class _CalendarList:
            def list(self, pageToken: str | None = None) -> _Exec:
                return _Exec({"items": list(parent.calendars_store.values())})

        return _CalendarList()

    def calendars(self) -> Any:
        parent = self

        class _Calendars:
            def insert(self, body: dict[str, Any]) -> _Exec:
                cal_id = f"lms_cal_{parent._next_cal_id}"
                parent._next_cal_id += 1
                cal = {
                    "id": cal_id,
                    "summary": body["summary"],
                    "primary": False,
                    "selected": True,
                }
                parent.calendars_store[cal_id] = cal
                parent.events_store[cal_id] = {}
                return _Exec(cal)

        return _Calendars()

    def events(self) -> Any:
        parent = self

        class _Events:
            def get(self, calendarId: str, eventId: str) -> _Exec:
                ev = parent.events_store.get(calendarId, {}).get(eventId)
                if ev is None:
                    err = Exception("Not Found")
                    err.resp = MagicMock(status=404)  # type: ignore[attr-defined]
                    return _Exec(exc=err)
                return _Exec(ev)

            def list(
                self,
                calendarId: str,
                privateExtendedProperty: str | None = None,
                showDeleted: bool = False,
                timeMin: str | None = None,
                timeMax: str | None = None,
                singleEvents: bool = False,
                orderBy: str | None = None,
                pageToken: str | None = None,
            ) -> _Exec:
                items = list(parent.events_store.get(calendarId, {}).values())
                if privateExtendedProperty and "=" in privateExtendedProperty:
                    k, v = privateExtendedProperty.split("=", 1)
                    items = [
                        e
                        for e in items
                        if e.get("extendedProperties", {}).get("private", {}).get(k) == v
                    ]
                if timeMin and timeMax:
                    filtered = []
                    for ev in items:
                        start = (ev.get("start") or {}).get("dateTime") or (
                            ev.get("start") or {}
                        ).get("date")
                        if start and timeMin[:10] <= start[:10] <= timeMax[:10]:
                            filtered.append(ev)
                    items = filtered
                return _Exec({"items": items})

            def insert(self, calendarId: str, body: dict[str, Any]) -> _Exec:
                parent.insert_calls += 1
                ev_id = f"evt_{parent._next_event_id}"
                parent._next_event_id += 1
                ev = {"id": ev_id, "status": "confirmed", **body}
                parent.events_store.setdefault(calendarId, {})[ev_id] = ev
                return _Exec(ev)

            def update(self, calendarId: str, eventId: str, body: dict[str, Any]) -> _Exec:
                parent.update_calls += 1
                ev = {"id": eventId, "status": "confirmed", **body}
                parent.events_store.setdefault(calendarId, {})[eventId] = ev
                return _Exec(ev)

        return _Events()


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
        google=GoogleSettings(calendar_name="LMS Deadlines", default_event_duration_minutes=60),
    )


def test_gcal_sync_creates_secondary_calendar_and_is_idempotent(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake_service = FakeCalendarService()

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        db.upsert_assignment(
            assignment_id="a1",
            course_id="101",
            title="Homework 1",
            due_at="2026-12-15T23:59:00+09:00",
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
            description_raw="<p>Solve DP</p>",
            last_updated="2026-12-09T10:00:00+09:00",
        )
        # Assignment without due_at must be skipped
        db.upsert_assignment(
            assignment_id="a2",
            course_id="101",
            title="No Due Date",
            due_at=None,
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated="2026-12-09T10:00:00+09:00",
        )

        syncer = GCalSyncer(settings, db=db, service=fake_service)

        # Run 1: creates secondary calendar + 1 event, persists gcal_event_id
        s1 = syncer.sync(dry_run=False)
        assert s1.calendar_id == "lms_cal_1"
        assert s1.events_created == 1
        assert s1.events_updated == 0
        assert db.get_assignment("a1")["gcal_event_id"] == "evt_1"
        assert fake_service.events_store["primary"] == {}
        assert fake_service.events_store["lms_cal_1"]["evt_1"]["summary"] == "[Algorithms] Homework 1"

        # Run 2: completely idempotent — zero inserts/updates
        s2 = syncer.sync(dry_run=False)
        assert s2.events_created == 0
        assert s2.events_updated == 0
        assert s2.events_skipped == 1
        assert fake_service.insert_calls == 1
        assert fake_service.update_calls == 0

        # Run 3: assignment submitted & due_at changed -> updates existing event with [DONE]
        db.upsert_assignment(
            assignment_id="a1",
            course_id="101",
            title="Homework 1",
            due_at="2026-12-16T23:59:00+09:00",
            submitted=1,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
            description_raw="<p>Solve DP</p>",
            last_updated="2026-12-10T10:00:00+09:00",
        )
        s3 = syncer.sync(dry_run=False)
        assert s3.events_created == 0
        assert s3.events_updated == 1
        updated_ev = fake_service.events_store["lms_cal_1"]["evt_1"]
        assert updated_ev["summary"] == "[DONE] [Algorithms] Homework 1"
        assert updated_ev["end"]["dateTime"] == "2026-12-16T23:59:00+09:00"
        assert updated_ev["start"]["dateTime"] == "2026-12-16T22:59:00+09:00"


def test_get_events_for_date_reads_primary_and_secondary(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake_service = FakeCalendarService()
    fake_service.calendars_store["lms_cal_1"] = {
        "id": "lms_cal_1",
        "summary": "LMS Deadlines",
        "primary": False,
        "selected": True,
    }
    fake_service.events_store["primary"]["p1"] = {
        "id": "p1",
        "status": "confirmed",
        "summary": "Dentist",
        "start": {"dateTime": "2026-12-15T14:00:00+09:00"},
        "end": {"dateTime": "2026-12-15T15:00:00+09:00"},
    }
    fake_service.events_store["lms_cal_1"] = {
        "e1": {
            "id": "e1",
            "status": "confirmed",
            "summary": "[Algorithms] Homework 1",
            "start": {"dateTime": "2026-12-15T22:59:00+09:00"},
            "end": {"dateTime": "2026-12-15T23:59:00+09:00"},
        }
    }

    syncer = GCalSyncer(settings, db=None, service=fake_service)
    events = syncer.get_events_for_date(date(2026, 12, 15))
    assert [e["summary"] for e in events] == ["Dentist", "[Algorithms] Homework 1"]


def test_missing_google_credentials_raises_clear_error(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    with Database(settings.paths.database) as db:
        syncer = GCalSyncer(settings, db=db)
        with pytest.raises(GoogleCredentialsMissingError):
            syncer.sync(dry_run=False)
