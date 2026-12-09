"""Local read-only MCP stdio server exposing grounded Personal AI Manager context."""

from __future__ import annotations

import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer

from src.collectors.gcal_sync import GCalSyncer, GoogleCredentialsMissingError
from src.config import Settings, load_settings
from src.processors.doc_parser import read_cached_text
from src.storage.db import Database

logger = logging.getLogger(__name__)


def _configure_mcp_logging(settings: Settings) -> None:
    """Route logs to file and stderr only so stdio JSON-RPC on stdout stays clean."""
    from logging.handlers import RotatingFileHandler

    settings.app.log_file.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(getattr(logging, settings.app.log_level, logging.INFO))
    for h in list(root.handlers):
        root.removeHandler(h)

    fmt = logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
    fh = RotatingFileHandler(
        str(settings.app.log_file),
        maxBytes=settings.app.log_max_bytes,
        backupCount=settings.app.log_backup_count,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    if sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)


def _extract_snippet(text: str, query: str, max_chars: int = 1200) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    q = query.strip().lower()
    if q:
        idx = cleaned.lower().find(q)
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
    ) -> None:
        self.settings = settings
        self._injected_db = db
        self._gcal_syncer = gcal_syncer

    def _open_db(self) -> tuple[Database, bool]:
        if self._injected_db is not None:
            return self._injected_db, False
        if not self.settings.paths.database.exists():
            db = Database(self.settings.paths.database)
            db.initialize()
            return db, True
        return Database(self.settings.paths.database, read_only=True), True

    def get_deadlines(
        self,
        days_ahead: int = 7,
        include_overdue: bool = True,
    ) -> dict[str, Any]:
        """Return grounded LMS assignment deadlines from SQLite."""
        tz_name = self.settings.app.timezone
        tz = ZoneInfo(tz_name)
        now_kst = datetime.now(tz)
        cutoff = now_kst + timedelta(days=int(days_ahead))

        db, should_close = self._open_db()
        try:
            rows = db.get_assignments_with_due_dates(active_courses_only=True)
            items: list[dict[str, Any]] = []
            for row in rows:
                due_raw = str(row["due_at"])
                try:
                    due_dt = datetime.fromisoformat(due_raw)
                    if due_dt.tzinfo is None:
                        due_dt = due_dt.replace(tzinfo=tz)
                    due_dt = due_dt.astimezone(tz)
                except ValueError:
                    continue

                is_overdue = due_dt < now_kst
                if is_overdue and not include_overdue:
                    continue
                if due_dt > cutoff:
                    continue

                items.append(
                    {
                        "id": row["id"],
                        "course": row["course_name"] or row["course_id"],
                        "title": row["title"],
                        "due_at": due_raw,
                        "submitted": bool(row["submitted"]),
                        "is_overdue": is_overdue,
                        "html_url": row["html_url"],
                        "summary": row["description_summary"],
                    }
                )
            return {
                "timezone": tz_name,
                "days_ahead": days_ahead,
                "include_overdue": include_overdue,
                "count": len(items),
                "deadlines": items,
            }
        finally:
            if should_close:
                db.close()

    def get_today_schedule(self, target_date: str | None = None) -> dict[str, Any]:
        """Return Google Calendar events for target_date (default today in KST)."""
        tz_name = self.settings.app.timezone
        resolved_date = (
            date.fromisoformat(target_date)
            if target_date
            else datetime.now(ZoneInfo(tz_name)).date()
        )
        syncer = self._gcal_syncer or GCalSyncer(settings=self.settings, db=None)
        try:
            events = syncer.get_events_for_date(resolved_date)
            return {
                "date": resolved_date.isoformat(),
                "timezone": tz_name,
                "count": len(events),
                "events": events,
            }
        except GoogleCredentialsMissingError as exc:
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
        """Return recent LMS announcements from SQLite."""
        db, should_close = self._open_db()
        try:
            rows = db.get_latest_announcements(
                limit=int(limit), active_courses_only=True, urgent_only=urgent_only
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
        """Return recent academic emails cached in SQLite."""
        db, should_close = self._open_db()
        try:
            rows = db.get_recent_emails(limit=int(limit))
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

    def search_and_read_material(self, query: str) -> dict[str, Any]:
        """Search downloaded materials by filename/course or cached extracted text."""
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            return {"query": query, "count": 0, "matches": []}

        db, should_close = self._open_db()
        try:
            cache_dir = self.settings.paths.extracted_text_dir
            meta_rows = db.search_materials(cleaned_query, active_courses_only=True, limit=10)
            matches_by_id: dict[str, dict[str, Any]] = {}

            for row in meta_rows:
                mid = str(row["id"])
                cached = read_cached_text(cache_dir, mid)
                matches_by_id[mid] = {
                    "id": mid,
                    "course": row["course_name"] or row["course_id"],
                    "file_name": row["file_name"],
                    "local_path": row["local_path"],
                    "text_snippet": _extract_snippet(cached, cleaned_query) if cached else None,
                }

            # Also scan cached extracted texts for content matches not caught by filename.
            if len(matches_by_id) < 10:
                q_lower = cleaned_query.lower()
                for row in db.get_downloaded_materials(active_courses_only=True):
                    mid = str(row["id"])
                    if mid in matches_by_id:
                        continue
                    cached = read_cached_text(cache_dir, mid)
                    if cached and q_lower in cached.lower():
                        matches_by_id[mid] = {
                            "id": mid,
                            "course": row["course_name"] or row["course_id"],
                            "file_name": row["file_name"],
                            "local_path": row["local_path"],
                            "text_snippet": _extract_snippet(cached, cleaned_query),
                        }
                        if len(matches_by_id) >= 10:
                            break

            results = list(matches_by_id.values())
            return {"query": cleaned_query, "count": len(results), "matches": results}
        finally:
            if should_close:
                db.close()

    def get_morning_brief(self, target_date: str | None = None) -> dict[str, Any]:
        """Retrieve stored morning_plan_md from SQLite daily_briefs."""
        tz_name = self.settings.app.timezone
        date_str = (
            date.fromisoformat(target_date).isoformat()
            if target_date
            else datetime.now(ZoneInfo(tz_name)).date().isoformat()
        )
        db, should_close = self._open_db()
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
        tz_name = self.settings.app.timezone
        date_str = (
            date.fromisoformat(target_date).isoformat()
            if target_date
            else datetime.now(ZoneInfo(tz_name)).date().isoformat()
        )
        db, should_close = self._open_db()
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
        _configure_mcp_logging(settings)
        _SERVICE = MCPService(settings=settings)
    return _SERVICE


@mcp.tool()
def get_deadlines(days_ahead: int = 7, include_overdue: bool = True) -> dict[str, Any]:
    """Get upcoming and overdue LMS assignment deadlines from SQLite."""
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
