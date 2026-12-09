"""Daily Morning Brief & Evening Review planner powered by Gemini + Google Calendar + SQLite."""

from __future__ import annotations

import json
import logging
import time as time_mod
from datetime import date, datetime, time, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from src.collectors.gcal_sync import (
    GCalSyncer,
    GoogleAuthExpiredError,
    GoogleCredentialsMissingError,
)
from src.config import Settings
from src.processors.gemini_client import build_genai_client, generate_content_with_retry
from src.processors.summarizer import load_prompt
from src.storage.db import (
    Database,
    filter_active_calendar_events,
    format_remaining_time,
    parse_iso_in_tz,
)

logger = logging.getLogger(__name__)


def _parse_target_date(target_date: date | str | None, tz_name: str) -> date:
    if target_date is None:
        return datetime.now(ZoneInfo(tz_name)).date()
    if isinstance(target_date, date):
        return target_date
    return date.fromisoformat(str(target_date).strip())


def _round_up_minutes(dt: datetime, step_minutes: int = 5) -> datetime:
    """Round dt up to the next multiple of step_minutes (leaving exact boundaries unchanged)."""
    if step_minutes <= 1:
        return dt.replace(second=0, microsecond=0)
    if dt.second == 0 and dt.microsecond == 0 and dt.minute % step_minutes == 0:
        return dt
    base = dt.replace(second=0, microsecond=0)
    rem = base.minute % step_minutes
    add_mins = (step_minutes - rem) if rem != 0 else step_minutes
    return base + timedelta(minutes=add_mins)


def compute_free_blocks(
    target_date: date,
    busy_events: list[dict[str, Any]],
    *,
    tz_name: str = "Asia/Seoul",
    workday_start_hour: int = 9,
    workday_end_hour: int = 22,
    min_block_minutes: int = 30,
    not_before: datetime | None = None,
) -> list[dict[str, Any]]:
    """Compute available KST free time blocks inside workday bounds (optionally clamped by not_before)."""
    tz = ZoneInfo(tz_name)
    window_start = datetime.combine(target_date, time(hour=workday_start_hour), tzinfo=tz)
    window_end = datetime.combine(target_date, time(hour=workday_end_hour), tzinfo=tz)

    if not_before is not None:
        clamped_now = _round_up_minutes(not_before.astimezone(tz), step_minutes=5)
        if clamped_now > window_start:
            window_start = clamped_now

    if window_end <= window_start:
        return []

    busy_intervals: list[tuple[datetime, datetime]] = []
    for ev in busy_events:
        if ev.get("all_day"):
            continue
        start_raw = str(ev.get("start") or "").strip()
        end_raw = str(ev.get("end") or "").strip()
        if not start_raw or not end_raw:
            continue
        try:
            s_norm = f"{start_raw[:-1]}+00:00" if start_raw.endswith("Z") else start_raw
            e_norm = f"{end_raw[:-1]}+00:00" if end_raw.endswith("Z") else end_raw
            s_dt = datetime.fromisoformat(s_norm)
            e_dt = datetime.fromisoformat(e_norm)
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=tz)
            if e_dt.tzinfo is None:
                e_dt = e_dt.replace(tzinfo=tz)
            s_dt = max(s_dt.astimezone(tz), window_start)
            e_dt = min(e_dt.astimezone(tz), window_end)
            if e_dt > s_dt:
                busy_intervals.append((s_dt, e_dt))
        except ValueError:
            continue

    busy_intervals.sort(key=lambda pair: pair[0])
    merged: list[tuple[datetime, datetime]] = []
    for start_dt, end_dt in busy_intervals:
        if not merged or start_dt > merged[-1][1]:
            merged.append((start_dt, end_dt))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end_dt))

    free_blocks: list[dict[str, Any]] = []
    cursor = window_start
    for busy_start, busy_end in merged:
        if busy_start > cursor:
            mins = int((busy_start - cursor).total_seconds() // 60)
            if mins >= min_block_minutes:
                free_blocks.append(
                    {
                        "start": cursor.strftime("%H:%M"),
                        "end": busy_start.strftime("%H:%M"),
                        "duration_minutes": mins,
                    }
                )
        cursor = max(cursor, busy_end)

    if window_end > cursor:
        mins = int((window_end - cursor).total_seconds() // 60)
        if mins >= min_block_minutes:
            free_blocks.append(
                {
                    "start": cursor.strftime("%H:%M"),
                    "end": window_end.strftime("%H:%M"),
                    "duration_minutes": mins,
                }
            )

    return free_blocks


class DailyPlanner:
    """Generates strictly grounded Morning Briefs and Evening Reviews."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        gcal_syncer: GCalSyncer | None = None,
        client: Any | None = None,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], None] = time_mod.sleep,
    ) -> None:
        self.settings = settings
        self.db = db
        self.gcal_syncer = gcal_syncer or GCalSyncer(
            settings=settings, db=db, interactive_auth=False
        )
        self._client = client
        self._now_fn = now_fn or (lambda: datetime.now(ZoneInfo(self.settings.app.timezone)))
        self._sleep = sleep_fn

    def _now_kst(self) -> datetime:
        return self._now_fn().astimezone(ZoneInfo(self.settings.app.timezone))

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = build_genai_client()
        return self._client

    def _get_calendar_schedule(
        self, target_date: date
    ) -> tuple[list[dict[str, Any]], str | None]:
        try:
            events = self.gcal_syncer.get_events_for_date(target_date)
            return events, None
        except (GoogleCredentialsMissingError, GoogleAuthExpiredError) as exc:
            logger.warning("Google Calendar unavailable for planner: %s", exc)
            return [], str(exc)
        except Exception as exc:
            logger.warning("Failed to fetch Google Calendar schedule: %s", exc)
            return [], str(exc)

    def _collect_db_context(self, target_date: date) -> dict[str, Any]:
        tz_name = self.settings.app.timezone
        now_kst = self._now_kst()
        urgent_hours = self.settings.lms.urgent_within_hours
        recent_days = self.settings.lms.recent_items_days
        urgent_cutoff = now_kst + timedelta(hours=urgent_hours)

        urgent_deadlines: list[dict[str, Any]] = []
        upcoming_deadlines: list[dict[str, Any]] = []
        for row in self.db.get_upcoming_deadlines(
            now=now_kst,
            tz_name=tz_name,
            days_ahead=14,
            show_overdue=self.settings.lms.show_overdue,
            active_courses_only=True,
        ):
            due_raw = str(row["due_at"])
            due_dt = parse_iso_in_tz(due_raw, tz_name)
            if due_dt is None:
                continue
            is_urgent = due_dt <= urgent_cutoff
            entry = {
                "course": row["course_name"] or row["course_id"],
                "title": row["title"],
                "due_at_kst": due_raw,
                "is_urgent": is_urgent,
                "remaining_time": format_remaining_time(due_dt, now_kst),
                "hours_remaining": round((due_dt - now_kst).total_seconds() / 3600.0, 1),
                "summary": row["description_summary"],
                "html_url": row["html_url"],
            }
            if is_urgent:
                urgent_deadlines.append(entry)
            else:
                upcoming_deadlines.append(entry)

        urgent_anns = self.db.get_latest_announcements(
            limit=10,
            active_courses_only=True,
            urgent_only=True,
            max_age_days=recent_days,
            now=now_kst,
            tz_name=tz_name,
        )
        recent_anns = self.db.get_latest_announcements(
            limit=10,
            active_courses_only=True,
            urgent_only=False,
            max_age_days=recent_days,
            now=now_kst,
            tz_name=tz_name,
        )
        seen_ann_ids: set[str] = set()
        urgent_anns_ctx: list[dict[str, Any]] = []
        announcements_ctx: list[dict[str, Any]] = []
        for row in [*urgent_anns, *recent_anns]:
            aid = str(row["id"])
            if aid in seen_ann_ids:
                continue
            seen_ann_ids.add(aid)
            item = {
                "course": row["course_name"] or row["course_id"],
                "title": row["title"],
                "posted_at": row["posted_at"],
                "is_urgent": bool(row["is_urgent"]),
                "summary": row["ai_summary"],
            }
            announcements_ctx.append(item)
            if item["is_urgent"]:
                urgent_anns_ctx.append(item)

        emails_ctx = [
            {
                "sender": row["sender"],
                "subject": row["subject"],
                "received_at": row["received_at"],
                "is_unread": bool(row["is_unread"]),
                "snippet": row["snippet"],
            }
            for row in self.db.get_recent_emails(
                limit=10,
                max_age_days=recent_days,
                now=now_kst,
                tz_name=tz_name,
            )
        ]
        urgent_unread_emails = [e for e in emails_ctx if e["is_unread"]]

        return {
            "current_time_kst": now_kst.isoformat(),
            "urgent_within_hours": urgent_hours,
            "urgent_deadlines": urgent_deadlines,
            "urgent_announcements": urgent_anns_ctx,
            "urgent_unread_emails": urgent_unread_emails,
            "upcoming_deadlines": upcoming_deadlines,
            "pending_deadlines": [*urgent_deadlines, *upcoming_deadlines],
            "announcements": announcements_ctx[:15],
            "recent_emails": emails_ctx,
        }

    def _invoke_planner(self, prompt_file: str, context: dict[str, Any]) -> str:
        from google.genai import types

        system_prompt = load_prompt(prompt_file)
        client = self._get_client()
        response = generate_content_with_retry(
            client,
            model=self.settings.ai.model,
            contents=json.dumps(context, ensure_ascii=False, indent=2),
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=self.settings.ai.temperature,
            ),
            max_retries=self.settings.ai.rate_limit_max_retries,
            base_backoff_seconds=self.settings.ai.rate_limit_base_backoff_seconds,
            transient_base_backoff_seconds=5.0,
            sleep_fn=self._sleep,
            operation_label="Gemini planner",
        )
        return (getattr(response, "text", "") or "").strip()

    def generate_morning_brief(
        self,
        target_date: date | str | None = None,
        dry_run: bool = False,
    ) -> str:
        """Generate a grounded Morning Brief in Vietnamese and save to SQLite daily_briefs."""
        tz_name = self.settings.app.timezone
        now_kst = self._now_kst()
        resolved_date = _parse_target_date(target_date, tz_name)
        date_str = resolved_date.isoformat()

        raw_busy_events, calendar_warning = self._get_calendar_schedule(resolved_date)
        busy_events = (
            filter_active_calendar_events(raw_busy_events, now_kst, tz_name)
            if resolved_date == now_kst.date()
            else raw_busy_events
        )
        free_blocks = compute_free_blocks(
            resolved_date,
            busy_events,
            tz_name=tz_name,
            workday_start_hour=self.settings.ai.workday_start_hour,
            workday_end_hour=self.settings.ai.workday_end_hour,
            min_block_minutes=self.settings.ai.min_free_block_minutes,
            not_before=now_kst if resolved_date == now_kst.date() else None,
        )
        db_ctx = self._collect_db_context(resolved_date)

        context = {
            "target_date": date_str,
            "timezone": tz_name,
            "busy_events": busy_events,
            "free_blocks_kst": free_blocks,
            "calendar_warning": calendar_warning,
            **db_ctx,
        }

        brief_md = self._invoke_planner("morning_brief.md", context)
        if not dry_run:
            self.db.initialize()
            self.db.upsert_daily_brief(date_str=date_str, morning_plan_md=brief_md)
        return brief_md

    def generate_evening_review(
        self,
        target_date: date | str | None = None,
        dry_run: bool = False,
    ) -> str:
        """Generate a grounded Evening Review in Vietnamese and save to SQLite daily_briefs."""
        tz_name = self.settings.app.timezone
        now_kst = self._now_kst()
        resolved_date = _parse_target_date(target_date, tz_name)
        tomorrow_date = resolved_date + timedelta(days=1)
        date_str = resolved_date.isoformat()

        raw_today_events, cal_warn_today = self._get_calendar_schedule(resolved_date)
        today_events = (
            filter_active_calendar_events(raw_today_events, now_kst, tz_name)
            if resolved_date == now_kst.date()
            else raw_today_events
        )
        tomorrow_events, cal_warn_tomorrow = self._get_calendar_schedule(tomorrow_date)
        tomorrow_free = compute_free_blocks(
            tomorrow_date,
            tomorrow_events,
            tz_name=tz_name,
            workday_start_hour=self.settings.ai.workday_start_hour,
            workday_end_hour=self.settings.ai.workday_end_hour,
            min_block_minutes=self.settings.ai.min_free_block_minutes,
        )

        existing_brief = self.db.get_daily_brief(date_str)
        db_ctx = self._collect_db_context(resolved_date)

        context = {
            "target_date": date_str,
            "tomorrow_date": tomorrow_date.isoformat(),
            "timezone": tz_name,
            "today_events": today_events,
            "tomorrow_events": tomorrow_events,
            "tomorrow_free_blocks_kst": tomorrow_free,
            "calendar_warning": cal_warn_today or cal_warn_tomorrow,
            "morning_plan_md": existing_brief["morning_plan_md"] if existing_brief else None,
            **db_ctx,
        }

        review_md = self._invoke_planner("evening_review.md", context)
        if not dry_run:
            self.db.initialize()
            self.db.upsert_daily_brief(date_str=date_str, evening_review_md=review_md)
        return review_md
