"""Local read-only MCP stdio server exposing grounded Personal AI Manager context."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer

from src.collectors.gcal_sync import (
    GCalSyncer,
    GoogleAuthExpiredError,
    GoogleCredentialsMissingError,
)
from src.config import Settings, load_settings
from src.logger import setup_logging
from src.processors.doc_parser import read_cached_text
from src.storage.db import (
    Database,
    filter_active_calendar_events,
    format_remaining_time,
    parse_iso_in_tz,
)

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_SEARCH_STOPWORDS: frozenset[str] = frozenset(
    {
        # Vietnamese conversational filler words
        "hôm",
        "nay",
        "ngày",
        "mai",
        "tuần",
        "này",
        "có",
        "gì",
        "về",
        "nói",
        "của",
        "trong",
        "cho",
        "mình",
        "anh",
        "em",
        "bạn",
        "tôi",
        "là",
        "không",
        "nào",
        "khi",
        "đâu",
        "sao",
        "như",
        "thế",
        "nhé",
        "nhỉ",
        "với",
        "được",
        "cần",
        "phải",
        "xem",
        "tìm",
        "giúp",
        "hỏi",
        "biết",
        "môn",
        "tài",
        "liệu",
        "file",
        "tệp",
        "đọc",
        "tóm",
        "tắt",
        # English conversational filler words
        "the",
        "what",
        "about",
        "is",
        "are",
        "was",
        "were",
        "in",
        "on",
        "at",
        "of",
        "to",
        "for",
        "and",
        "or",
        "how",
        "when",
        "where",
        "please",
        "tell",
        "me",
        "show",
        "find",
        "search",
        "check",
        "this",
        "that",
        "with",
        "from",
    }
)


def extract_search_terms(query: str) -> list[str]:
    """Extract meaningful deduplicated search keywords from a natural-language question."""
    raw_tokens = [tok.lower() for tok in _TOKEN_RE.findall(query or "")]
    filtered: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if len(tok) < 2 or tok in _SEARCH_STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        filtered.append(tok)
    if filtered:
        return filtered
    fallback: list[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and tok not in seen:
            seen.add(tok)
            fallback.append(tok)
    return fallback


def _extract_snippet(
    text: str,
    query: str,
    *,
    terms: list[str] | None = None,
    max_chars: int = 1200,
) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    candidates: list[str] = []
    q = (query or "").strip().lower()
    if q:
        candidates.append(q)
    if terms:
        candidates.extend(sorted(terms, key=len, reverse=True))

    for needle in candidates:
        idx = lowered.find(needle)
        if idx != -1:
            start = max(0, idx - 250)
            end = min(len(cleaned), start + max_chars)
            prefix = "..." if start > 0 else ""
            suffix = "..." if end < len(cleaned) else ""
            return f"{prefix}{cleaned[start:end]}{suffix}"

    if len(cleaned) > max_chars:
        return cleaned[:max_chars] + "..."
    return cleaned


class MCPService:
    """Strictly grounded, read-only query backend for MCP tools."""

    def __init__(
        self,
        settings: Settings,
        db: Database | None = None,
        gcal_syncer: GCalSyncer | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self._injected_db = db
        self._gcal_syncer = gcal_syncer
        self._now_fn = now_fn or (lambda: datetime.now(ZoneInfo(self.settings.app.timezone)))

    def _now_kst(self) -> datetime:
        return self._now_fn().astimezone(ZoneInfo(self.settings.app.timezone))

    def _open_db(self) -> tuple[Database | None, bool]:
        if self._injected_db is not None:
            return self._injected_db, False
        if not self.settings.paths.database.exists():
            logger.warning(
                "SQLite database not found at '%s'; returning empty read-only result.",
                self.settings.paths.database,
            )
            return None, False
        return Database(self.settings.paths.database, read_only=True), True

    def get_deadlines(
        self,
        days_ahead: int | None = 7,
        include_overdue: bool | None = None,
    ) -> dict[str, Any]:
        """Return grounded upcoming unsubmitted LMS deadlines sorted most urgent first."""
        tz_name = self.settings.app.timezone
        now_kst = self._now_kst()
        effective_include_overdue = (
            self.settings.lms.show_overdue
            if include_overdue is None
            else bool(include_overdue)
        )
        urgent_hours = self.settings.lms.urgent_within_hours
        urgent_cutoff = now_kst + timedelta(hours=urgent_hours)

        db, should_close = self._open_db()
        if db is None:
            return {
                "timezone": tz_name,
                "days_ahead": days_ahead,
                "include_overdue": effective_include_overdue,
                "urgent_within_hours": urgent_hours,
                "count": 0,
                "deadlines": [],
                "urgent_deadlines": [],
                "upcoming_deadlines": [],
            }
        try:
            rows = db.get_upcoming_deadlines(
                now=now_kst,
                tz_name=tz_name,
                days_ahead=days_ahead,
                show_overdue=effective_include_overdue,
                active_courses_only=True,
            )
            items: list[dict[str, Any]] = []
            urgent_items: list[dict[str, Any]] = []
            upcoming_items: list[dict[str, Any]] = []

            for row in rows:
                due_raw = str(row["due_at"])
                due_dt = parse_iso_in_tz(due_raw, tz_name)
                if due_dt is None:
                    continue

                is_overdue = due_dt < now_kst
                is_urgent = (not is_overdue) and (due_dt <= urgent_cutoff)
                entry = {
                    "id": row["id"],
                    "course": row["course_name"] or row["course_id"],
                    "title": row["title"],
                    "due_at": due_raw,
                    "submitted": False,
                    "is_overdue": is_overdue,
                    "is_urgent": is_urgent,
                    "remaining_time": format_remaining_time(due_dt, now_kst),
                    "hours_remaining": round((due_dt - now_kst).total_seconds() / 3600.0, 1),
                    "html_url": row["html_url"],
                    "summary": row["description_summary"],
                }
                items.append(entry)
                if is_urgent or is_overdue:
                    urgent_items.append(entry)
                else:
                    upcoming_items.append(entry)

            return {
                "timezone": tz_name,
                "days_ahead": days_ahead,
                "include_overdue": effective_include_overdue,
                "urgent_within_hours": urgent_hours,
                "count": len(items),
                "deadlines": items,
                "urgent_deadlines": urgent_items,
                "upcoming_deadlines": upcoming_items,
            }
        finally:
            if should_close:
                db.close()

    def get_today_schedule(
        self,
        target_date: str | None = None,
        *,
        include_ended: bool = False,
    ) -> dict[str, Any]:
        """Return ongoing and upcoming Google Calendar events for target_date (default today in KST)."""
        tz_name = self.settings.app.timezone
        now_kst = self._now_kst()
        resolved_date = (
            date.fromisoformat(target_date)
            if target_date
            else now_kst.date()
        )
        syncer = self._gcal_syncer or GCalSyncer(
            settings=self.settings, db=None, interactive_auth=False
        )
        try:
            events = syncer.get_events_for_date(resolved_date)
            if not include_ended and resolved_date == now_kst.date():
                events = filter_active_calendar_events(events, now_kst, tz_name)
            return {
                "date": resolved_date.isoformat(),
                "timezone": tz_name,
                "count": len(events),
                "events": events,
            }
        except (GoogleCredentialsMissingError, GoogleAuthExpiredError) as exc:
            return {
                "date": resolved_date.isoformat(),
                "timezone": tz_name,
                "count": 0,
                "events": [],
                "warning": str(exc),
            }
        except Exception as exc:
            logger.warning("get_today_schedule failed: %s", exc)
            return {
                "date": resolved_date.isoformat(),
                "timezone": tz_name,
                "count": 0,
                "events": [],
                "warning": str(exc),
            }

    def get_recent_announcements(
        self,
        limit: int = 15,
        urgent_only: bool = False,
    ) -> dict[str, Any]:
        """Return recent LMS announcements (within recent_items_days) from SQLite."""
        tz_name = self.settings.app.timezone
        now_kst = self._now_kst()
        recent_days = self.settings.lms.recent_items_days
        db, should_close = self._open_db()
        if db is None:
            return {"count": 0, "announcements": []}
        try:
            rows = db.get_latest_announcements(
                limit=int(limit),
                active_courses_only=True,
                urgent_only=urgent_only,
                max_age_days=recent_days,
                now=now_kst,
                tz_name=tz_name,
            )
            items = [
                {
                    "id": row["id"],
                    "course": row["course_name"] or row["course_id"],
                    "title": row["title"],
                    "posted_at": row["posted_at"],
                    "is_urgent": bool(row["is_urgent"]),
                    "summary": row["ai_summary"],
                }
                for row in rows
            ]
            return {"count": len(items), "announcements": items}
        finally:
            if should_close:
                db.close()

    def get_recent_emails(self, limit: int = 10) -> dict[str, Any]:
        """Return recent academic emails (within recent_items_days) cached in SQLite."""
        tz_name = self.settings.app.timezone
        now_kst = self._now_kst()
        recent_days = self.settings.lms.recent_items_days
        db, should_close = self._open_db()
        if db is None:
            return {"count": 0, "emails": []}
        try:
            rows = db.get_recent_emails(
                limit=int(limit),
                max_age_days=recent_days,
                now=now_kst,
                tz_name=tz_name,
            )
            items = [
                {
                    "id": row["id"],
                    "sender": row["sender"],
                    "subject": row["subject"],
                    "received_at": row["received_at"],
                    "is_unread": bool(row["is_unread"]),
                    "snippet": row["snippet"],
                }
                for row in rows
            ]
            return {"count": len(items), "emails": items}
        finally:
            if should_close:
                db.close()

    def list_available_materials(
        self,
        limit: int = 15,
        preview_chars: int = 300,
    ) -> list[dict[str, Any]]:
        """Return a compact index of downloaded active course materials (useful for voice Q&A)."""
        db, should_close = self._open_db()
        if db is None:
            return []
        try:
            cache_dir = self.settings.paths.extracted_text_dir
            rows = db.get_downloaded_materials(active_courses_only=True)
            items: list[dict[str, Any]] = []
            for row in rows[:limit]:
                mid = str(row["id"])
                cached = read_cached_text(cache_dir, mid)
                preview = (
                    _extract_snippet(cached, "", max_chars=preview_chars)
                    if cached
                    else None
                )
                items.append(
                    {
                        "id": mid,
                        "course": row["course_name"] or row["course_id"],
                        "file_name": row["file_name"],
                        "local_path": row["local_path"],
                        "preview": preview,
                    }
                )
            return items
        finally:
            if should_close:
                db.close()

    def search_and_read_material(self, query: str) -> dict[str, Any]:
        """Search downloaded materials by exact phrase or extracted keywords across metadata and cached text."""
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            return {"query": query, "count": 0, "matches": []}

        db, should_close = self._open_db()
        if db is None:
            return {"query": cleaned_query, "count": 0, "matches": []}
        try:
            cache_dir = self.settings.paths.extracted_text_dir
            q_lower = cleaned_query.lower()
            terms = extract_search_terms(cleaned_query)
            scored: list[tuple[int, str, dict[str, Any]]] = []

            for row in db.get_downloaded_materials(active_courses_only=True):
                mid = str(row["id"])
                course_label = str(row["course_name"] or row["course_id"] or "")
                file_name = str(row["file_name"] or "")
                meta_haystack = f"{file_name} {course_label}".lower()
                cached = read_cached_text(cache_dir, mid)
                text_lower = cached.lower() if cached else ""

                score = 0
                matched_terms: list[str] = []

                if q_lower in meta_haystack:
                    score += 12
                if text_lower and q_lower in text_lower:
                    score += 10

                for term in terms:
                    hit_meta = term in meta_haystack
                    hit_text = bool(text_lower and term in text_lower)
                    if hit_meta:
                        score += 4
                    if hit_text:
                        score += 2
                    if hit_meta or hit_text:
                        matched_terms.append(term)

                if score <= 0:
                    continue

                snippet = (
                    _extract_snippet(cached, cleaned_query, terms=matched_terms)
                    if cached
                    else None
                )
                scored.append(
                    (
                        score,
                        str(row["downloaded_at"] or ""),
                        {
                            "id": mid,
                            "course": course_label,
                            "file_name": file_name,
                            "local_path": row["local_path"],
                            "text_snippet": snippet,
                        },
                    )
                )

            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
            results = [entry for _, _, entry in scored[:10]]
            return {"query": cleaned_query, "count": len(results), "matches": results}
        finally:
            if should_close:
                db.close()

    def get_morning_brief(self, target_date: str | None = None) -> dict[str, Any]:
        """Retrieve stored morning_plan_md from SQLite daily_briefs."""
        date_str = (
            date.fromisoformat(target_date).isoformat()
            if target_date
            else self._now_kst().date().isoformat()
        )
        db, should_close = self._open_db()
        if db is None:
            return {"date": date_str, "found": False, "morning_plan_md": None}
        try:
            row = db.get_daily_brief(date_str)
            return {
                "date": date_str,
                "found": bool(row and row["morning_plan_md"]),
                "morning_plan_md": row["morning_plan_md"] if row else None,
            }
        finally:
            if should_close:
                db.close()

    def get_evening_review(self, target_date: str | None = None) -> dict[str, Any]:
        """Retrieve stored evening_review_md from SQLite daily_briefs."""
        date_str = (
            date.fromisoformat(target_date).isoformat()
            if target_date
            else self._now_kst().date().isoformat()
        )
        db, should_close = self._open_db()
        if db is None:
            return {"date": date_str, "found": False, "evening_review_md": None}
        try:
            row = db.get_daily_brief(date_str)
            return {
                "date": date_str,
                "found": bool(row and row["evening_review_md"]),
                "evening_review_md": row["evening_review_md"] if row else None,
            }
        finally:
            if should_close:
                db.close()


mcp = MCPServer("personal-ai-manager")
_SERVICE: MCPService | None = None


def _get_service() -> MCPService:
    global _SERVICE
    if _SERVICE is None:
        settings = load_settings()
        setup_logging(
            log_file=settings.app.log_file,
            level=settings.app.log_level,
            max_bytes=settings.app.log_max_bytes,
            backup_count=settings.app.log_backup_count,
        )
        _SERVICE = MCPService(settings=settings)
    return _SERVICE


@mcp.tool()
def get_deadlines(days_ahead: int = 7, include_overdue: bool = False) -> dict[str, Any]:
    """Get upcoming unsubmitted LMS assignment deadlines from SQLite, sorted most urgent first."""
    return _get_service().get_deadlines(days_ahead=days_ahead, include_overdue=include_overdue)


@mcp.tool()
def get_today_schedule(date: str | None = None) -> dict[str, Any]:
    """Get Google Calendar events for a YYYY-MM-DD date (defaults to today in KST)."""
    return _get_service().get_today_schedule(target_date=date)


@mcp.tool()
def get_recent_announcements(limit: int = 15, urgent_only: bool = False) -> dict[str, Any]:
    """Get recent LMS course announcements with Vietnamese summaries."""
    return _get_service().get_recent_announcements(limit=limit, urgent_only=urgent_only)


@mcp.tool()
def get_recent_emails(limit: int = 10) -> dict[str, Any]:
    """Get recent academic emails synced into SQLite."""
    return _get_service().get_recent_emails(limit=limit)


@mcp.tool()
def search_and_read_material(query: str) -> dict[str, Any]:
    """Search downloaded LMS course materials and return exact local paths + text snippets."""
    return _get_service().search_and_read_material(query=query)


@mcp.tool()
def get_morning_brief(date: str | None = None) -> dict[str, Any]:
    """Get the stored Morning Brief Markdown for a YYYY-MM-DD date (defaults to today)."""
    return _get_service().get_morning_brief(target_date=date)


@mcp.tool()
def get_evening_review(date: str | None = None) -> dict[str, Any]:
    """Get the stored Evening Review Markdown for a YYYY-MM-DD date (defaults to today)."""
    return _get_service().get_evening_review(target_date=date)


def main() -> None:
    """Run the Personal AI Manager MCP server over stdio."""
    _get_service()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
