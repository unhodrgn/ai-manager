"""Google Calendar synchronization for LMS assignment deadlines and daily busy blocks."""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from html import unescape
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.config import Settings
from src.storage.db import Database

logger = logging.getLogger(__name__)

GOOGLE_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.readonly",
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


class GoogleCredentialsMissingError(Exception):
    """Raised when config/google_credentials.json is missing and no valid token exists."""


class GoogleAuthExpiredError(Exception):
    """Raised when Google OAuth2 token refresh fails or interactive auth is unavailable."""


def _is_interactive_terminal() -> bool:
    """Return True only when stdin and stdout are attached to an interactive TTY."""
    if sys.stdin is None or sys.stdout is None:
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


@dataclass
class GCalSyncSummary:
    """Structured summary of a Google Calendar sync run."""

    status: str = "SUCCESS"
    dry_run: bool = False
    calendar_id: str | None = None
    events_created: int = 0
    events_updated: int = 0
    events_skipped: int = 0
    events_deleted: int = 0
    planned_actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def load_google_credentials(
    credentials_path: Path,
    token_path: Path,
    scopes: tuple[str, ...] = GOOGLE_SCOPES,
    interactive: bool | None = None,
) -> Any:
    """Load, refresh, or interactively authorize Google OAuth2 user credentials."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds: Any = None
    scope_list = list(scopes)
    allow_interactive = (
        _is_interactive_terminal() if interactive is None else bool(interactive)
    )

    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), scope_list)

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save_token_atomically(token_path, creds.to_json())
            return creds
        except RefreshError as exc:
            if not allow_interactive:
                raise GoogleAuthExpiredError(
                    f"Google OAuth token refresh failed ({exc}) in non-interactive mode. "
                    "Re-authorize interactively with: "
                    ".\\.venv\\Scripts\\python.exe scripts\\run_sync.py --only gcal --auth-google"
                ) from exc
            logger.warning(
                "Google OAuth token refresh failed (%s); falling back to interactive login.",
                exc,
            )

    if not credentials_path.exists():
        raise GoogleCredentialsMissingError(
            f"Google OAuth credentials file not found at '{credentials_path}'. "
            "Download your Desktop OAuth client JSON from Google Cloud Console and save it there."
        )

    if not allow_interactive:
        raise GoogleAuthExpiredError(
            "Google OAuth token is missing or expired and interactive browser login is disabled "
            "under background/pythonw execution. Re-authorize interactively with: "
            ".\\.venv\\Scripts\\python.exe scripts\\run_sync.py --only gcal --auth-google"
        )

    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), scope_list)
    creds = flow.run_local_server(port=0)
    _save_token_atomically(token_path, creds.to_json())
    return creds


def _save_token_atomically(token_path: Path, token_json: str) -> None:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = token_path.with_name(f".{token_path.name}.tmp")
    tmp_path.write_text(token_json, encoding="utf-8")
    os.replace(tmp_path, token_path)


def _clean_description(raw_html: str | None, html_url: str | None) -> str:
    parts: list[str] = []
    if html_url:
        parts.append(f"LMS Link: {html_url}")
    if raw_html:
        text = unescape(_HTML_TAG_RE.sub(" ", raw_html))
        text = _WHITESPACE_RE.sub(" ", text).strip()
        if text:
            if len(text) > 1200:
                text = text[:1197] + "..."
            parts.append(text)
    return "\n\n".join(parts)


def _parse_iso_dt(value: str | None, tz_name: str) -> datetime | None:
    if not value:
        return None
    normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz_name))
    return dt.astimezone(ZoneInfo(tz_name))


def _events_match(existing: dict[str, Any], desired: dict[str, Any], tz_name: str) -> bool:
    if (existing.get("summary") or "") != (desired.get("summary") or ""):
        return False
    if (existing.get("description") or "") != (desired.get("description") or ""):
        return False

    existing_start = _parse_iso_dt((existing.get("start") or {}).get("dateTime"), tz_name)
    desired_start = _parse_iso_dt((desired.get("start") or {}).get("dateTime"), tz_name)
    existing_end = _parse_iso_dt((existing.get("end") or {}).get("dateTime"), tz_name)
    desired_end = _parse_iso_dt((desired.get("end") or {}).get("dateTime"), tz_name)
    return existing_start == desired_start and existing_end == desired_end


def _is_not_found_http_error(exc: Exception) -> bool:
    status = getattr(getattr(exc, "resp", None), "status", None)
    return status in (404, 410)


class GCalSyncer:
    """Syncs LMS assignment deadlines to a dedicated secondary Google Calendar."""

    def __init__(
        self,
        settings: Settings,
        db: Database | None,
        service: Any | None = None,
        interactive_auth: bool | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self._service = service
        self._interactive_auth = interactive_auth

    def _get_service(self) -> Any:
        if self._service is None:
            from googleapiclient.discovery import build

            creds = load_google_credentials(
                credentials_path=self.settings.paths.google_credentials,
                token_path=self.settings.paths.google_token,
                scopes=GOOGLE_SCOPES,
                interactive=self._interactive_auth,
            )
            self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def _list_calendars(self, service: Any) -> list[dict[str, Any]]:
        calendars: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            resp = service.calendarList().list(pageToken=page_token).execute()
            calendars.extend(resp.get("items") or [])
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return calendars

    def ensure_lms_calendar(self, dry_run: bool = False) -> str | None:
        """Find or create the dedicated secondary 'LMS Deadlines' calendar."""
        service = self._get_service()
        target_name = self.settings.google.calendar_name

        for item in self._list_calendars(service):
            if item.get("summary") == target_name and not item.get("primary"):
                return str(item["id"])

        if dry_run:
            return None

        created = (
            service.calendars()
            .insert(
                body={
                    "summary": target_name,
                    "timeZone": self.settings.app.timezone,
                    "description": "Managed automatically by Personal AI Manager",
                }
            )
            .execute()
        )
        cal_id = str(created["id"])
        logger.info("Created secondary Google Calendar '%s' (id=%s).", target_name, cal_id)
        return cal_id

    def _list_calendar_events(
        self, service: Any, calendar_id: str
    ) -> list[dict[str, Any]]:
        """Fetch all active events from a Google Calendar in a single paginated pass."""
        events: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            resp = (
                service.events()
                .list(
                    calendarId=calendar_id,
                    showDeleted=False,
                    pageToken=page_token,
                )
                .execute()
            )
            for ev in resp.get("items") or []:
                if ev.get("status") != "cancelled":
                    events.append(ev)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return events

    def sync(self, dry_run: bool = False) -> GCalSyncSummary:
        """Upsert all LMS assignments with due_at into the secondary LMS Deadlines calendar."""
        summary = GCalSyncSummary(dry_run=dry_run)
        run_id: int | None = None

        if not dry_run:
            if self.db is None:
                raise ValueError("Database instance is required when dry_run=False.")
            self.db.initialize()
            run_id = self.db.start_sync_run("gcal")

        try:
            service = self._get_service()
            cal_id = self.ensure_lms_calendar(dry_run=dry_run)
            summary.calendar_id = cal_id
            if dry_run and cal_id is None:
                summary.planned_actions.append(
                    f"[GCAL] Create secondary calendar '{self.settings.google.calendar_name}'"
                )

            existing_events: list[dict[str, Any]] = (
                self._list_calendar_events(service, cal_id) if cal_id else []
            )
            events_by_id: dict[str, dict[str, Any]] = {}
            events_by_assignment_id: dict[str, dict[str, Any]] = {}
            for ev in existing_events:
                ev_id = str(ev.get("id") or "").strip()
                if ev_id:
                    events_by_id[ev_id] = ev
                managed_aid = str(
                    ((ev.get("extendedProperties") or {}).get("private") or {}).get(
                        "lms_assignment_id"
                    )
                    or ""
                ).strip()
                if managed_aid and managed_aid not in events_by_assignment_id:
                    events_by_assignment_id[managed_aid] = ev

            assignments = (
                self.db.get_assignments_with_due_dates(active_courses_only=True)
                if self.db is not None
                else []
            )
            tz_name = self.settings.app.timezone
            duration = timedelta(minutes=self.settings.google.default_event_duration_minutes)
            active_assignment_ids: set[str] = set()

            for row in assignments:
                aid = str(row["id"])
                due_dt = _parse_iso_dt(row["due_at"], tz_name)
                if due_dt is None:
                    continue
                active_assignment_ids.add(aid)
                start_dt = due_dt - duration

                course_label = str(row["course_name"] or row["course_id"]).strip()
                prefix = "[DONE] " if int(row["submitted"] or 0) == 1 else ""
                event_summary = f"{prefix}[{course_label}] {row['title']}"
                description = _clean_description(row["description_raw"], row["html_url"])

                event_body: dict[str, Any] = {
                    "summary": event_summary,
                    "description": description,
                    "start": {"dateTime": start_dt.isoformat(), "timeZone": tz_name},
                    "end": {"dateTime": due_dt.isoformat(), "timeZone": tz_name},
                    "extendedProperties": {"private": {"lms_assignment_id": aid}},
                }

                existing_event_id = str(row["gcal_event_id"] or "").strip() or None
                existing_event: dict[str, Any] | None = (
                    events_by_id.get(existing_event_id) if existing_event_id else None
                )

                if existing_event is None:
                    matched_ev = events_by_assignment_id.get(aid)
                    if matched_ev is not None:
                        existing_event = matched_ev
                        existing_event_id = str(matched_ev["id"])
                        if not dry_run and self.db is not None:
                            self.db.update_assignment_gcal_event_id(aid, existing_event_id)

                if existing_event is not None and existing_event_id:
                    if _events_match(existing_event, event_body, tz_name):
                        summary.events_skipped += 1
                        continue
                    if dry_run:
                        summary.events_updated += 1
                        summary.planned_actions.append(
                            f"[GCAL] Update event '{event_summary}' ({due_dt.isoformat()})"
                        )
                        continue
                    service.events().update(
                        calendarId=cal_id,
                        eventId=existing_event_id,
                        body=event_body,
                    ).execute()
                    summary.events_updated += 1
                else:
                    if dry_run:
                        summary.events_created += 1
                        summary.planned_actions.append(
                            f"[GCAL] Create event '{event_summary}' ({due_dt.isoformat()})"
                        )
                        continue
                    assert cal_id is not None
                    assert self.db is not None
                    created = (
                        service.events().insert(calendarId=cal_id, body=event_body).execute()
                    )
                    self.db.update_assignment_gcal_event_id(aid, str(created["id"]))
                    summary.events_created += 1

            # Clean up orphan LMS-managed events (e.g., removed non-online assignments or deactivated courses)
            if cal_id and self.db is not None:
                for ev in existing_events:
                    ev_id = str(ev.get("id") or "").strip()
                    managed_aid = str(
                        ((ev.get("extendedProperties") or {}).get("private") or {}).get(
                            "lms_assignment_id"
                        )
                        or ""
                    ).strip()
                    if not ev_id or not managed_aid or managed_aid in active_assignment_ids:
                        continue
                    ev_title = str(ev.get("summary") or ev_id)
                    if dry_run:
                        summary.events_deleted += 1
                        summary.planned_actions.append(
                            f"[GCAL] Delete orphan event '{ev_title}' (assignment={managed_aid})"
                        )
                        continue
                    try:
                        service.events().delete(calendarId=cal_id, eventId=ev_id).execute()
                        summary.events_deleted += 1
                    except Exception as exc:
                        if not _is_not_found_http_error(exc):
                            raise

            if not dry_run and self.db is not None and run_id is not None:
                msg = (
                    f"created={summary.events_created}, "
                    f"updated={summary.events_updated}, "
                    f"skipped={summary.events_skipped}, "
                    f"deleted={summary.events_deleted}"
                )
                self.db.finish_sync_run(run_id, "SUCCESS", msg)

            logger.info(
                "GCal sync completed (dry_run=%s): created=%d, updated=%d, skipped=%d, deleted=%d",
                dry_run,
                summary.events_created,
                summary.events_updated,
                summary.events_skipped,
                summary.events_deleted,
            )
            return summary

        except Exception as exc:
            summary.status = "FAILED"
            summary.errors.append(str(exc))
            if not dry_run and self.db is not None and run_id is not None:
                self.db.finish_sync_run(run_id, "FAILED", str(exc))
            raise

    def get_events_for_date(self, target_date: date | str) -> list[dict[str, Any]]:
        """Read busy blocks across all selected calendars (including primary) for target_date."""
        parsed_date = (
            date.fromisoformat(target_date) if isinstance(target_date, str) else target_date
        )
        tz_name = self.settings.app.timezone
        tz = ZoneInfo(tz_name)
        day_start = datetime.combine(parsed_date, time.min, tzinfo=tz)
        day_end = day_start + timedelta(days=1)

        service = self._get_service()
        events_out: list[dict[str, Any]] = []

        for cal in self._list_calendars(service):
            if not (cal.get("selected", True) or cal.get("primary", False)):
                continue
            cal_id = str(cal["id"])
            cal_name = str(cal.get("summary") or cal_id)

            page_token: str | None = None
            while True:
                resp = (
                    service.events()
                    .list(
                        calendarId=cal_id,
                        timeMin=day_start.isoformat(),
                        timeMax=day_end.isoformat(),
                        singleEvents=True,
                        orderBy="startTime",
                        pageToken=page_token,
                    )
                    .execute()
                )
                for ev in resp.get("items") or []:
                    if ev.get("status") == "cancelled":
                        continue
                    start_obj = ev.get("start") or {}
                    end_obj = ev.get("end") or {}
                    start_val = start_obj.get("dateTime") or start_obj.get("date") or ""
                    end_val = end_obj.get("dateTime") or end_obj.get("date") or ""
                    events_out.append(
                        {
                            "calendar_id": cal_id,
                            "calendar_name": cal_name,
                            "event_id": str(ev.get("id") or ""),
                            "summary": str(ev.get("summary") or "(No title)"),
                            "start": str(start_val),
                            "end": str(end_val),
                            "all_day": "date" in start_obj and "dateTime" not in start_obj,
                        }
                    )
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break

        events_out.sort(key=lambda item: (item["start"], item["summary"]))
        return events_out
