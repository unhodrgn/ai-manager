"""SQLite persistence layer (Single Source of Truth) for Personal AI Manager."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def parse_iso_in_tz(iso_str: str | None, tz_name: str = "Asia/Seoul") -> datetime | None:
    """Parse an ISO-8601 timestamp string and convert it to the target timezone."""
    if not iso_str:
        return None
    raw = str(iso_str).strip()
    if not raw:
        return None
    try:
        normalized = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    tz = ZoneInfo(tz_name)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def format_remaining_time(due_dt: datetime, now_dt: datetime) -> str:
    """Format remaining duration until due_dt in concise Vietnamese (e.g. 'còn 5h', 'còn 1d 3h')."""
    delta_seconds = int((due_dt - now_dt).total_seconds())
    if delta_seconds <= 0:
        return "còn 0m"
    total_minutes = delta_seconds // 60
    if total_minutes < 60:
        return f"còn {max(1, total_minutes)}m"
    total_hours = total_minutes // 60
    if total_hours < 24:
        rem_mins = total_minutes % 60
        return f"còn {total_hours}h" if rem_mins == 0 else f"còn {total_hours}h {rem_mins}m"
    days = total_hours // 24
    rem_hours = total_hours % 24
    return f"còn {days}d" if rem_hours == 0 else f"còn {days}d {rem_hours}h"


def filter_active_calendar_events(
    events: list[dict[str, Any]],
    now_kst: datetime,
    tz_name: str = "Asia/Seoul",
) -> list[dict[str, Any]]:
    """Return only ongoing (end >= now_kst) or upcoming (start >= now_kst) events, sorted by start ASC."""
    tz = ZoneInfo(tz_name)
    now_local = now_kst.astimezone(tz)
    today_date = now_local.date()
    kept: list[tuple[datetime, dict[str, Any]]] = []

    for ev in events:
        if ev.get("all_day"):
            start_raw = str(ev.get("start") or "").strip()[:10]
            end_raw = str(ev.get("end") or "").strip()[:10]
            try:
                start_d = date.fromisoformat(start_raw) if start_raw else today_date
            except ValueError:
                start_d = today_date
            try:
                end_d = date.fromisoformat(end_raw) if end_raw else (start_d + timedelta(days=1))
            except ValueError:
                end_d = start_d + timedelta(days=1)
            if end_d > today_date or start_d >= today_date:
                sort_dt = datetime.combine(start_d, time.min, tzinfo=tz)
                kept.append((sort_dt, ev))
            continue

        start_dt = parse_iso_in_tz(ev.get("start"), tz_name)
        end_dt = parse_iso_in_tz(ev.get("end"), tz_name)
        if start_dt is None and end_dt is None:
            continue
        effective_end = end_dt or start_dt
        effective_start = start_dt or end_dt
        assert effective_end is not None and effective_start is not None
        if effective_end >= now_local or effective_start >= now_local:
            kept.append((effective_start, ev))

    kept.sort(key=lambda pair: pair[0])
    return [ev for _, ev in kept]


SCHEMA_V1_SQL = """
CREATE TABLE IF NOT EXISTS courses (
    id TEXT PRIMARY KEY,
    code TEXT,
    name TEXT,
    term TEXT,
    local_folder_path TEXT,
    is_active INTEGER
);

CREATE TABLE IF NOT EXISTS assignments (
    id TEXT PRIMARY KEY,
    course_id TEXT,
    title TEXT,
    due_at TEXT,
    submitted INTEGER,
    html_url TEXT,
    gcal_event_id TEXT,
    description_raw TEXT,
    description_summary TEXT,
    last_updated TEXT
);

CREATE TABLE IF NOT EXISTS announcements (
    id TEXT PRIMARY KEY,
    course_id TEXT,
    title TEXT,
    posted_at TEXT,
    raw_text TEXT,
    ai_summary TEXT,
    is_urgent INTEGER,
    notified INTEGER
);

CREATE TABLE IF NOT EXISTS materials (
    id TEXT PRIMARY KEY,
    course_id TEXT,
    file_name TEXT,
    remote_url TEXT,
    local_path TEXT,
    remote_updated_at TEXT,
    extracted_text_hash TEXT,
    downloaded_at TEXT
);

CREATE TABLE IF NOT EXISTS daily_briefs (
    date TEXT PRIMARY KEY,
    morning_plan_md TEXT,
    evening_review_md TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT,
    status TEXT,
    message TEXT,
    started_at TEXT,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_assignments_course_id ON assignments(course_id);
CREATE INDEX IF NOT EXISTS idx_assignments_due_at ON assignments(due_at);
CREATE INDEX IF NOT EXISTS idx_announcements_course_id ON announcements(course_id);
CREATE INDEX IF NOT EXISTS idx_announcements_posted_at ON announcements(posted_at);
CREATE INDEX IF NOT EXISTS idx_materials_course_id ON materials(course_id);
CREATE INDEX IF NOT EXISTS idx_sync_runs_source_started ON sync_runs(source, started_at DESC);
"""

SCHEMA_V2_SQL = """
CREATE TABLE IF NOT EXISTS emails (
    id TEXT PRIMARY KEY,
    sender TEXT,
    subject TEXT,
    received_at TEXT,
    snippet TEXT,
    is_unread INTEGER,
    fetched_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_emails_received_at ON emails(received_at DESC);
CREATE INDEX IF NOT EXISTS idx_emails_is_unread ON emails(is_unread);
"""


class Database:
    """SQLite database manager with versioned migrations and idempotent upserts."""

    def __init__(self, db_path: str | Path, read_only: bool = False) -> None:
        self.is_memory = str(db_path) == ":memory:"
        self.read_only = read_only
        self.db_path = ":memory:" if self.is_memory else Path(db_path)

        if read_only and not self.is_memory:
            uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True)
        else:
            if not self.is_memory:
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(self.db_path))

        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA busy_timeout = 5000;")
        if not self.is_memory and not read_only:
            self.conn.execute("PRAGMA journal_mode = WAL;")

    def __enter__(self) -> Database:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the SQLite connection if open."""
        if getattr(self, "conn", None) is not None:
            self.conn.close()
            self.conn = None  # type: ignore[assignment]

    def initialize(self) -> None:
        """Apply pending schema migrations idempotently."""
        with self.conn:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                """
            )
            applied = {
                row["version"]
                for row in self.conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            if 1 not in applied:
                self.conn.executescript(SCHEMA_V1_SQL)
                self.conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (1, _utc_now_iso()),
                )
            if 2 not in applied:
                self.conn.executescript(SCHEMA_V2_SQL)
                self.conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (2, _utc_now_iso()),
                )
            if 3 not in applied:
                for table in ("announcements", "assignments", "emails"):
                    cols = {
                        row["name"]
                        for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
                    }
                    if "notified_at" not in cols:
                        self.conn.execute(f"ALTER TABLE {table} ADD COLUMN notified_at TEXT")
                    self.conn.execute(
                        f"CREATE INDEX IF NOT EXISTS idx_{table}_notified_at ON {table}(notified_at)"
                    )
                self.conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (3, _utc_now_iso()),
                )

    def upsert_course(
        self,
        course_id: str,
        code: str | None,
        name: str,
        term: str | None,
        local_folder_path: str | Path,
        is_active: int = 1,
    ) -> str:
        """Insert or update a course row. Returns 'inserted', 'updated', or 'unchanged'."""
        cid = str(course_id)
        folder_str = str(local_folder_path)
        active_int = 1 if is_active else 0

        existing = self.conn.execute(
            "SELECT code, name, term, local_folder_path, is_active FROM courses WHERE id = ?",
            (cid,),
        ).fetchone()

        if existing is None:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO courses (id, code, name, term, local_folder_path, is_active)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (cid, code, name, term, folder_str, active_int),
                )
            return "inserted"

        unchanged = (
            existing["code"] == code
            and existing["name"] == name
            and existing["term"] == term
            and existing["local_folder_path"] == folder_str
            and int(existing["is_active"] or 0) == active_int
        )
        if unchanged:
            return "unchanged"

        with self.conn:
            self.conn.execute(
                """
                UPDATE courses
                SET code = ?, name = ?, term = ?, local_folder_path = ?, is_active = ?
                WHERE id = ?
                """,
                (code, name, term, folder_str, active_int, cid),
            )
        return "updated"

    def deactivate_missing_courses(self, active_course_ids: set[str]) -> int:
        """Mark previously active courses absent from active_course_ids as inactive."""
        with self.conn:
            if not active_course_ids:
                cur = self.conn.execute(
                    "UPDATE courses SET is_active = 0 WHERE is_active = 1"
                )
                return cur.rowcount

            placeholders = ", ".join("?" for _ in active_course_ids)
            params = tuple(sorted(str(cid) for cid in active_course_ids))
            cur = self.conn.execute(
                f"UPDATE courses SET is_active = 0 WHERE is_active = 1 AND id NOT IN ({placeholders})",
                params,
            )
            return cur.rowcount

    def upsert_assignment(
        self,
        assignment_id: str,
        course_id: str,
        title: str,
        due_at: str | None,
        submitted: int | bool,
        html_url: str | None,
        description_raw: str | None,
        last_updated: str | None,
    ) -> str:
        """Insert or update an assignment while preserving gcal_event_id and valid summaries."""
        aid = str(assignment_id)
        cid = str(course_id)
        submitted_int = 1 if submitted else 0

        existing = self.conn.execute(
            """
            SELECT course_id, title, due_at, submitted, html_url, description_raw,
                   description_summary, last_updated
            FROM assignments
            WHERE id = ?
            """,
            (aid,),
        ).fetchone()

        if existing is None:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO assignments (
                        id, course_id, title, due_at, submitted, html_url,
                        gcal_event_id, description_raw, description_summary, last_updated
                    )
                    VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?)
                    """,
                    (aid, cid, title, due_at, submitted_int, html_url, description_raw, last_updated),
                )
            return "inserted"

        unchanged = (
            existing["course_id"] == cid
            and existing["title"] == title
            and existing["due_at"] == due_at
            and int(existing["submitted"] or 0) == submitted_int
            and existing["html_url"] == html_url
            and existing["description_raw"] == description_raw
            and existing["last_updated"] == last_updated
        )
        if unchanged:
            return "unchanged"

        description_changed = existing["description_raw"] != description_raw
        new_summary = None if description_changed else existing["description_summary"]

        with self.conn:
            self.conn.execute(
                """
                UPDATE assignments
                SET course_id = ?, title = ?, due_at = ?, submitted = ?, html_url = ?,
                    description_raw = ?, description_summary = ?, last_updated = ?
                WHERE id = ?
                """,
                (
                    cid,
                    title,
                    due_at,
                    submitted_int,
                    html_url,
                    description_raw,
                    new_summary,
                    last_updated,
                    aid,
                ),
            )
        return "updated"

    def upsert_announcement(
        self,
        announcement_id: str,
        course_id: str,
        title: str,
        posted_at: str | None,
        raw_text: str | None,
    ) -> str:
        """Insert or update an announcement while preserving notified/is_urgent flags."""
        ann_id = str(announcement_id)
        cid = str(course_id)

        existing = self.conn.execute(
            """
            SELECT course_id, title, posted_at, raw_text, ai_summary
            FROM announcements
            WHERE id = ?
            """,
            (ann_id,),
        ).fetchone()

        if existing is None:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO announcements (
                        id, course_id, title, posted_at, raw_text, ai_summary, is_urgent, notified
                    )
                    VALUES (?, ?, ?, ?, ?, NULL, 0, 0)
                    """,
                    (ann_id, cid, title, posted_at, raw_text),
                )
            return "inserted"

        unchanged = (
            existing["course_id"] == cid
            and existing["title"] == title
            and existing["posted_at"] == posted_at
            and existing["raw_text"] == raw_text
        )
        if unchanged:
            return "unchanged"

        raw_changed = existing["raw_text"] != raw_text
        new_summary = None if raw_changed else existing["ai_summary"]

        with self.conn:
            self.conn.execute(
                """
                UPDATE announcements
                SET course_id = ?, title = ?, posted_at = ?, raw_text = ?, ai_summary = ?
                WHERE id = ?
                """,
                (cid, title, posted_at, raw_text, new_summary, ann_id),
            )
        return "updated"

    def material_needs_download(
        self,
        material_id: str,
        remote_updated_at: str | None,
        expected_local_path: Path | None = None,
    ) -> bool:
        """Determine whether a course material must be downloaded or re-downloaded."""
        row = self.conn.execute(
            """
            SELECT local_path, remote_updated_at, downloaded_at
            FROM materials
            WHERE id = ?
            """,
            (str(material_id),),
        ).fetchone()

        if row is None:
            return True
        if not row["downloaded_at"]:
            return True
        if row["remote_updated_at"] != remote_updated_at:
            return True

        target_path = (
            Path(expected_local_path)
            if expected_local_path is not None
            else (Path(row["local_path"]) if row["local_path"] else None)
        )
        if target_path is None or not target_path.exists():
            return True

        return False

    def upsert_material(
        self,
        material_id: str,
        course_id: str,
        file_name: str,
        remote_url: str | None,
        local_path: str | Path,
        remote_updated_at: str | None,
        downloaded_at: str | None,
    ) -> str:
        """Insert or update a material record, resetting extracted_text_hash only on update."""
        mid = str(material_id)
        cid = str(course_id)
        local_str = str(local_path)

        existing = self.conn.execute(
            """
            SELECT course_id, file_name, remote_url, local_path, remote_updated_at,
                   extracted_text_hash, downloaded_at
            FROM materials
            WHERE id = ?
            """,
            (mid,),
        ).fetchone()

        if existing is None:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO materials (
                        id, course_id, file_name, remote_url, local_path,
                        remote_updated_at, extracted_text_hash, downloaded_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (mid, cid, file_name, remote_url, local_str, remote_updated_at, downloaded_at),
                )
            return "inserted"

        unchanged = (
            existing["course_id"] == cid
            and existing["file_name"] == file_name
            and existing["remote_url"] == remote_url
            and existing["local_path"] == local_str
            and existing["remote_updated_at"] == remote_updated_at
            and existing["downloaded_at"] == downloaded_at
        )
        if unchanged:
            return "unchanged"

        version_changed = existing["remote_updated_at"] != remote_updated_at
        new_hash = None if version_changed else existing["extracted_text_hash"]

        with self.conn:
            self.conn.execute(
                """
                UPDATE materials
                SET course_id = ?, file_name = ?, remote_url = ?, local_path = ?,
                    remote_updated_at = ?, extracted_text_hash = ?, downloaded_at = ?
                WHERE id = ?
                """,
                (
                    cid,
                    file_name,
                    remote_url,
                    local_str,
                    remote_updated_at,
                    new_hash,
                    downloaded_at,
                    mid,
                ),
            )
        return "updated"

    def start_sync_run(self, source: str, started_at: str | None = None) -> int:
        """Record the start of a sync run and return its row ID."""
        ts = started_at or _utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO sync_runs (source, status, message, started_at, finished_at)
                VALUES (?, 'RUNNING', '', ?, NULL)
                """,
                (source, ts),
            )
            return int(cur.lastrowid)

    def finish_sync_run(
        self,
        run_id: int,
        status: str,
        message: str = "",
        finished_at: str | None = None,
    ) -> None:
        """Mark a sync run as finished with a status and summary message."""
        ts = finished_at or _utc_now_iso()
        with self.conn:
            self.conn.execute(
                """
                UPDATE sync_runs
                SET status = ?, message = ?, finished_at = ?
                WHERE id = ?
                """,
                (status, message, ts, run_id),
            )

    def get_course(self, course_id: str) -> sqlite3.Row | None:
        """Fetch a single course row by ID."""
        return self.conn.execute(
            "SELECT * FROM courses WHERE id = ?", (str(course_id),)
        ).fetchone()

    def get_active_courses(self) -> list[sqlite3.Row]:
        """Fetch all active courses ordered by name."""
        return self.conn.execute(
            "SELECT * FROM courses WHERE is_active = 1 ORDER BY name"
        ).fetchall()

    def delete_assignment(self, assignment_id: str) -> bool:
        """Delete an assignment row by ID. Returns True if a row was removed."""
        with self.conn:
            cur = self.conn.execute(
                "DELETE FROM assignments WHERE id = ?",
                (str(assignment_id),),
            )
            return cur.rowcount > 0

    def get_assignment(self, assignment_id: str) -> sqlite3.Row | None:
        """Fetch a single assignment row by ID."""
        return self.conn.execute(
            "SELECT * FROM assignments WHERE id = ?", (str(assignment_id),)
        ).fetchone()

    def get_assignments_by_course(self, course_id: str) -> list[sqlite3.Row]:
        """Fetch assignments for a course ordered by due_at."""
        return self.conn.execute(
            "SELECT * FROM assignments WHERE course_id = ? ORDER BY due_at",
            (str(course_id),),
        ).fetchall()

    def get_announcement(self, announcement_id: str) -> sqlite3.Row | None:
        """Fetch a single announcement row by ID."""
        return self.conn.execute(
            "SELECT * FROM announcements WHERE id = ?", (str(announcement_id),)
        ).fetchone()

    def get_material(self, material_id: str) -> sqlite3.Row | None:
        """Fetch a single material row by ID."""
        return self.conn.execute(
            "SELECT * FROM materials WHERE id = ?", (str(material_id),)
        ).fetchone()

    def get_latest_sync_run(self, source: str) -> sqlite3.Row | None:
        """Fetch the most recent sync_runs record for the given source."""
        return self.conn.execute(
            """
            SELECT * FROM sync_runs
            WHERE source = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (source,),
        ).fetchone()

    def get_last_successful_sync_run(self, source: str | None = None) -> sqlite3.Row | None:
        """Fetch the most recent SUCCESS sync_runs record (optionally filtered by source)."""
        if source:
            return self.conn.execute(
                """
                SELECT * FROM sync_runs
                WHERE source = ? AND status = 'SUCCESS'
                ORDER BY id DESC
                LIMIT 1
                """,
                (source,),
            ).fetchone()
        return self.conn.execute(
            """
            SELECT * FROM sync_runs
            WHERE status = 'SUCCESS'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()

    def update_assignment_gcal_event_id(
        self,
        assignment_id: str,
        gcal_event_id: str | None,
    ) -> None:
        """Persist Google Calendar event ID on an assignment row."""
        with self.conn:
            self.conn.execute(
                "UPDATE assignments SET gcal_event_id = ? WHERE id = ?",
                (gcal_event_id, str(assignment_id)),
            )

    def get_assignments_with_due_dates(
        self,
        active_courses_only: bool = True,
    ) -> list[sqlite3.Row]:
        """Fetch assignments with non-null due_at joined with course metadata."""
        where_active = "AND COALESCE(c.is_active, 1) = 1" if active_courses_only else ""
        return self.conn.execute(
            f"""
            SELECT a.*, c.name AS course_name, c.code AS course_code,
                   c.local_folder_path AS course_folder_path
            FROM assignments a
            LEFT JOIN courses c ON c.id = a.course_id
            WHERE a.due_at IS NOT NULL AND TRIM(a.due_at) != ''
            {where_active}
            ORDER BY a.due_at ASC
            """
        ).fetchall()

    def get_upcoming_deadlines(
        self,
        *,
        now: datetime | None = None,
        tz_name: str = "Asia/Seoul",
        days_ahead: int | None = None,
        show_overdue: bool = False,
        active_courses_only: bool = True,
    ) -> list[sqlite3.Row]:
        """Fetch unsubmitted assignments strictly >= now (unless show_overdue=True), sorted due_at ASC."""
        tz = ZoneInfo(tz_name)
        now_kst = now.astimezone(tz) if now is not None else datetime.now(tz)
        max_dt = (
            now_kst + timedelta(days=int(days_ahead))
            if days_ahead is not None
            else None
        )
        where_active = "AND COALESCE(c.is_active, 1) = 1" if active_courses_only else ""
        rows = self.conn.execute(
            f"""
            SELECT a.*, c.name AS course_name, c.code AS course_code,
                   c.local_folder_path AS course_folder_path
            FROM assignments a
            LEFT JOIN courses c ON c.id = a.course_id
            WHERE COALESCE(a.submitted, 0) = 0
              AND a.due_at IS NOT NULL AND TRIM(a.due_at) != ''
            {where_active}
            ORDER BY a.due_at ASC
            """
        ).fetchall()

        matched: list[tuple[datetime, sqlite3.Row]] = []
        for row in rows:
            due_dt = parse_iso_in_tz(row["due_at"], tz_name)
            if due_dt is None:
                continue
            if not show_overdue and due_dt < now_kst:
                continue
            if max_dt is not None and due_dt > max_dt:
                continue
            matched.append((due_dt, row))

        matched.sort(key=lambda pair: pair[0])
        return [row for _, row in matched]

    def get_latest_announcements(
        self,
        limit: int = 20,
        active_courses_only: bool = True,
        urgent_only: bool = False,
        *,
        max_age_days: int | None = None,
        now: datetime | None = None,
        tz_name: str = "Asia/Seoul",
    ) -> list[sqlite3.Row]:
        """Fetch newest announcements joined with course name, optionally bounded by max_age_days."""
        conditions: list[str] = []
        if active_courses_only:
            conditions.append("COALESCE(c.is_active, 1) = 1")
        if urgent_only:
            conditions.append("COALESCE(ann.is_urgent, 0) = 1")
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        if max_age_days is None:
            return self.conn.execute(
                f"""
                SELECT ann.*, c.name AS course_name
                FROM announcements ann
                LEFT JOIN courses c ON c.id = ann.course_id
                {where_clause}
                ORDER BY ann.posted_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        tz = ZoneInfo(tz_name)
        now_kst = now.astimezone(tz) if now is not None else datetime.now(tz)
        cutoff = now_kst - timedelta(days=int(max_age_days))
        rows = self.conn.execute(
            f"""
            SELECT ann.*, c.name AS course_name
            FROM announcements ann
            LEFT JOIN courses c ON c.id = ann.course_id
            {where_clause}
            ORDER BY ann.posted_at DESC
            """
        ).fetchall()
        filtered: list[tuple[datetime, sqlite3.Row]] = []
        for row in rows:
            posted_dt = parse_iso_in_tz(row["posted_at"], tz_name)
            if posted_dt is None or posted_dt < cutoff:
                continue
            filtered.append((posted_dt, row))
        filtered.sort(key=lambda pair: pair[0], reverse=True)
        return [row for _, row in filtered[:limit]]

    def get_downloaded_materials(
        self,
        active_courses_only: bool = True,
    ) -> list[sqlite3.Row]:
        """Fetch downloaded materials joined with course name and folder path."""
        where_active = "AND COALESCE(c.is_active, 1) = 1" if active_courses_only else ""
        return self.conn.execute(
            f"""
            SELECT m.*, c.name AS course_name, c.local_folder_path AS course_folder_path
            FROM materials m
            LEFT JOIN courses c ON c.id = m.course_id
            WHERE m.downloaded_at IS NOT NULL AND TRIM(m.downloaded_at) != ''
            {where_active}
            ORDER BY COALESCE(c.name, m.course_id) ASC, m.file_name ASC
            """
        ).fetchall()

    def upsert_email(
        self,
        email_id: str,
        sender: str | None,
        subject: str | None,
        received_at: str | None,
        snippet: str | None,
        is_unread: int | bool,
        fetched_at: str | None = None,
    ) -> str:
        """Insert or update an email record idempotently."""
        eid = str(email_id)
        unread_int = 1 if is_unread else 0
        ts = fetched_at or _utc_now_iso()

        existing = self.conn.execute(
            """
            SELECT sender, subject, received_at, snippet, is_unread
            FROM emails
            WHERE id = ?
            """,
            (eid,),
        ).fetchone()

        if existing is None:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO emails (
                        id, sender, subject, received_at, snippet, is_unread, fetched_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (eid, sender, subject, received_at, snippet, unread_int, ts),
                )
            return "inserted"

        unchanged = (
            existing["sender"] == sender
            and existing["subject"] == subject
            and existing["received_at"] == received_at
            and existing["snippet"] == snippet
            and int(existing["is_unread"] or 0) == unread_int
        )
        if unchanged:
            return "unchanged"

        with self.conn:
            self.conn.execute(
                """
                UPDATE emails
                SET sender = ?, subject = ?, received_at = ?, snippet = ?,
                    is_unread = ?, fetched_at = ?
                WHERE id = ?
                """,
                (sender, subject, received_at, snippet, unread_int, ts, eid),
            )
        return "updated"

    def get_email(self, email_id: str) -> sqlite3.Row | None:
        """Fetch a single email row by ID."""
        return self.conn.execute(
            "SELECT * FROM emails WHERE id = ?", (str(email_id),)
        ).fetchone()

    def get_recent_emails(
        self,
        limit: int = 50,
        unread_only: bool = False,
        *,
        max_age_days: int | None = None,
        now: datetime | None = None,
        tz_name: str = "Asia/Seoul",
    ) -> list[sqlite3.Row]:
        """Fetch recent emails ordered by received_at descending, optionally bounded by max_age_days."""
        where_clause = "WHERE is_unread = 1" if unread_only else ""
        if max_age_days is None:
            return self.conn.execute(
                f"""
                SELECT * FROM emails
                {where_clause}
                ORDER BY received_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        tz = ZoneInfo(tz_name)
        now_kst = now.astimezone(tz) if now is not None else datetime.now(tz)
        cutoff = now_kst - timedelta(days=int(max_age_days))
        rows = self.conn.execute(
            f"""
            SELECT * FROM emails
            {where_clause}
            ORDER BY received_at DESC
            """
        ).fetchall()
        filtered: list[tuple[datetime, sqlite3.Row]] = []
        for row in rows:
            received_dt = parse_iso_in_tz(row["received_at"], tz_name)
            if received_dt is None or received_dt < cutoff:
                continue
            filtered.append((received_dt, row))
        filtered.sort(key=lambda pair: pair[0], reverse=True)
        return [row for _, row in filtered[:limit]]

    def update_material_extracted_hash(
        self,
        material_id: str,
        extracted_text_hash: str,
    ) -> None:
        """Persist extracted text SHA-256 hash on a material row."""
        with self.conn:
            self.conn.execute(
                "UPDATE materials SET extracted_text_hash = ? WHERE id = ?",
                (extracted_text_hash, str(material_id)),
            )

    def search_materials(
        self,
        query: str,
        active_courses_only: bool = True,
        limit: int = 10,
    ) -> list[sqlite3.Row]:
        """Search downloaded materials by file name or course name."""
        pattern = f"%{query.strip()}%"
        where_active = "AND COALESCE(c.is_active, 1) = 1" if active_courses_only else ""
        return self.conn.execute(
            f"""
            SELECT m.*, c.name AS course_name
            FROM materials m
            LEFT JOIN courses c ON c.id = m.course_id
            WHERE m.downloaded_at IS NOT NULL
              AND TRIM(m.downloaded_at) != ''
              {where_active}
              AND (
                  m.file_name LIKE ? COLLATE NOCASE
                  OR COALESCE(c.name, '') LIKE ? COLLATE NOCASE
              )
            ORDER BY m.downloaded_at DESC
            LIMIT ?
            """,
            (pattern, pattern, limit),
        ).fetchall()

    def get_unsummarized_announcements(
        self,
        limit: int = 30,
        active_courses_only: bool = True,
    ) -> list[sqlite3.Row]:
        """Fetch announcements whose ai_summary has not been generated yet."""
        where_active = "AND COALESCE(c.is_active, 1) = 1" if active_courses_only else ""
        return self.conn.execute(
            f"""
            SELECT ann.*, c.name AS course_name
            FROM announcements ann
            LEFT JOIN courses c ON c.id = ann.course_id
            WHERE (ann.ai_summary IS NULL OR TRIM(ann.ai_summary) = '')
            {where_active}
            ORDER BY ann.posted_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    def update_announcement_summary(
        self,
        announcement_id: str,
        ai_summary: str,
        is_urgent: int | bool,
    ) -> None:
        """Persist AI summary and urgency flag for an announcement."""
        with self.conn:
            self.conn.execute(
                """
                UPDATE announcements
                SET ai_summary = ?, is_urgent = ?
                WHERE id = ?
                """,
                (ai_summary, 1 if is_urgent else 0, str(announcement_id)),
            )

    def get_unsummarized_assignments(
        self,
        limit: int = 30,
        active_courses_only: bool = True,
        unsubmitted_only: bool = True,
    ) -> list[sqlite3.Row]:
        """Fetch assignments whose description_summary has not been generated yet."""
        conditions = ["(a.description_summary IS NULL OR TRIM(a.description_summary) = '')"]
        if active_courses_only:
            conditions.append("COALESCE(c.is_active, 1) = 1")
        if unsubmitted_only:
            conditions.append("COALESCE(a.submitted, 0) = 0")
        where_clause = " AND ".join(conditions)
        return self.conn.execute(
            f"""
            SELECT a.*, c.name AS course_name
            FROM assignments a
            LEFT JOIN courses c ON c.id = a.course_id
            WHERE {where_clause}
            ORDER BY COALESCE(a.submitted, 0) ASC,
                     CASE WHEN a.due_at IS NULL THEN 1 ELSE 0 END,
                     a.due_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    def update_assignment_summary(
        self,
        assignment_id: str,
        description_summary: str,
    ) -> None:
        """Persist AI summary for an assignment."""
        with self.conn:
            self.conn.execute(
                "UPDATE assignments SET description_summary = ? WHERE id = ?",
                (description_summary, str(assignment_id)),
            )

    def upsert_daily_brief(
        self,
        date_str: str,
        morning_plan_md: str | None = None,
        evening_review_md: str | None = None,
        created_at: str | None = None,
    ) -> None:
        """Insert or update morning_plan_md / evening_review_md without clearing the other."""
        ts = created_at or _utc_now_iso()
        existing = self.conn.execute(
            "SELECT morning_plan_md, evening_review_md FROM daily_briefs WHERE date = ?",
            (date_str,),
        ).fetchone()

        if existing is None:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO daily_briefs (date, morning_plan_md, evening_review_md, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (date_str, morning_plan_md, evening_review_md, ts),
                )
            return

        new_morning = (
            morning_plan_md if morning_plan_md is not None else existing["morning_plan_md"]
        )
        new_evening = (
            evening_review_md
            if evening_review_md is not None
            else existing["evening_review_md"]
        )
        with self.conn:
            self.conn.execute(
                """
                UPDATE daily_briefs
                SET morning_plan_md = ?, evening_review_md = ?, created_at = ?
                WHERE date = ?
                """,
                (new_morning, new_evening, ts, date_str),
            )

    def get_daily_brief(self, date_str: str) -> sqlite3.Row | None:
        """Fetch daily_briefs row for a YYYY-MM-DD date."""
        return self.conn.execute(
            "SELECT * FROM daily_briefs WHERE date = ?", (date_str,)
        ).fetchone()

    def get_unnotified_urgent_announcements(
        self,
        active_courses_only: bool = True,
        *,
        max_age_days: int | None = None,
        now: datetime | None = None,
        tz_name: str = "Asia/Seoul",
    ) -> list[sqlite3.Row]:
        """Fetch urgent announcements that have not yet been pushed to Telegram."""
        where_active = "AND COALESCE(c.is_active, 1) = 1" if active_courses_only else ""
        rows = self.conn.execute(
            f"""
            SELECT ann.*, c.name AS course_name
            FROM announcements ann
            LEFT JOIN courses c ON c.id = ann.course_id
            WHERE COALESCE(ann.is_urgent, 0) = 1
              AND ann.notified_at IS NULL
              {where_active}
            ORDER BY ann.posted_at DESC
            """
        ).fetchall()
        if max_age_days is None:
            return rows

        tz = ZoneInfo(tz_name)
        now_kst = now.astimezone(tz) if now is not None else datetime.now(tz)
        cutoff = now_kst - timedelta(days=int(max_age_days))
        filtered: list[tuple[datetime, sqlite3.Row]] = []
        for row in rows:
            posted_dt = parse_iso_in_tz(row["posted_at"], tz_name)
            if posted_dt is None or posted_dt < cutoff:
                continue
            filtered.append((posted_dt, row))
        filtered.sort(key=lambda pair: pair[0], reverse=True)
        return [row for _, row in filtered]

    def mark_announcement_notified(
        self,
        announcement_id: str,
        notified_at: str | None = None,
    ) -> None:
        """Mark an announcement as notified on Telegram."""
        ts = notified_at or _utc_now_iso()
        with self.conn:
            self.conn.execute(
                "UPDATE announcements SET notified_at = ?, notified = 1 WHERE id = ?",
                (ts, str(announcement_id)),
            )

    def get_unnotified_pending_assignments(
        self,
        active_courses_only: bool = True,
        *,
        now: datetime | None = None,
        tz_name: str = "Asia/Seoul",
        show_overdue: bool = False,
    ) -> list[sqlite3.Row]:
        """Fetch unsubmitted assignments with due dates that have not been alerted yet."""
        where_active = "AND COALESCE(c.is_active, 1) = 1" if active_courses_only else ""
        rows = self.conn.execute(
            f"""
            SELECT a.*, c.name AS course_name
            FROM assignments a
            LEFT JOIN courses c ON c.id = a.course_id
            WHERE COALESCE(a.submitted, 0) = 0
              AND a.due_at IS NOT NULL
              AND TRIM(a.due_at) != ''
              AND a.notified_at IS NULL
              {where_active}
            ORDER BY a.due_at ASC
            """
        ).fetchall()
        if now is None:
            return rows

        tz = ZoneInfo(tz_name)
        now_kst = now.astimezone(tz)
        matched: list[tuple[datetime, sqlite3.Row]] = []
        for row in rows:
            due_dt = parse_iso_in_tz(row["due_at"], tz_name)
            if due_dt is None:
                continue
            if not show_overdue and due_dt < now_kst:
                continue
            matched.append((due_dt, row))
        matched.sort(key=lambda pair: pair[0])
        return [row for _, row in matched]

    def mark_assignment_notified(
        self,
        assignment_id: str,
        notified_at: str | None = None,
    ) -> None:
        """Mark an assignment deadline alert as sent."""
        ts = notified_at or _utc_now_iso()
        with self.conn:
            self.conn.execute(
                "UPDATE assignments SET notified_at = ? WHERE id = ?",
                (ts, str(assignment_id)),
            )

    def get_unnotified_unread_emails(
        self,
        limit: int = 20,
        *,
        max_age_days: int | None = None,
        now: datetime | None = None,
        tz_name: str = "Asia/Seoul",
    ) -> list[sqlite3.Row]:
        """Fetch unread emails that have not yet been alerted on Telegram."""
        if max_age_days is None:
            return self.conn.execute(
                """
                SELECT * FROM emails
                WHERE COALESCE(is_unread, 0) = 1
                  AND notified_at IS NULL
                ORDER BY received_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        tz = ZoneInfo(tz_name)
        now_kst = now.astimezone(tz) if now is not None else datetime.now(tz)
        cutoff = now_kst - timedelta(days=int(max_age_days))
        rows = self.conn.execute(
            """
            SELECT * FROM emails
            WHERE COALESCE(is_unread, 0) = 1
              AND notified_at IS NULL
            ORDER BY received_at DESC
            """
        ).fetchall()
        filtered: list[tuple[datetime, sqlite3.Row]] = []
        for row in rows:
            received_dt = parse_iso_in_tz(row["received_at"], tz_name)
            if received_dt is None or received_dt < cutoff:
                continue
            filtered.append((received_dt, row))
        filtered.sort(key=lambda pair: pair[0], reverse=True)
        return [row for _, row in filtered[:limit]]

    def mark_email_notified(
        self,
        email_id: str,
        notified_at: str | None = None,
    ) -> None:
        """Mark an email alert as sent."""
        ts = notified_at or _utc_now_iso()
        with self.conn:
            self.conn.execute(
                "UPDATE emails SET notified_at = ? WHERE id = ?",
                (ts, str(email_id)),
            )
