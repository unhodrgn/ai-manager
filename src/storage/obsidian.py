"""Generated Obsidian LMS Dashboard writer (strictly isolated to LMS_Dashboard.md)."""

from __future__ import annotations

import logging
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.collectors.lms_sync import sanitize_windows_name
from src.config import Settings
from src.storage.db import Database, format_remaining_time, parse_iso_in_tz

logger = logging.getLogger(__name__)


@dataclass
class ObsidianSyncSummary:
    """Structured summary of Obsidian dashboard generation."""

    status: str = "SUCCESS"
    dry_run: bool = False
    output_path: Path = Path("LMS_Dashboard.md")
    deadlines_count: int = 0
    announcements_count: int = 0
    materials_count: int = 0
    active_courses_count: int = 0


def _escape_md_cell(value: Any) -> str:
    text = str(value if value is not None else "").replace("\r", " ").replace("\n", " ").strip()
    return text.replace("|", "\\|")


def _format_summary_for_table(summary_text: str | None) -> str:
    if not summary_text or not str(summary_text).strip():
        return ""
    lines = [
        _escape_md_cell(line.lstrip("- ").strip())
        for line in str(summary_text).splitlines()
        if line.strip()
    ]
    return "<br>".join(lines)


def _format_kst_datetime(iso_str: str | None, tz_name: str) -> str:
    if not iso_str:
        return "-"
    try:
        normalized = f"{iso_str[:-1]}+00:00" if iso_str.endswith("Z") else iso_str
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(tz_name))
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(iso_str)


class ObsidianDashboardGenerator:
    """Generates ONLY <obsidian_vault>/LMS_Dashboard.md strictly from SQLite state."""

    def __init__(self, settings: Settings, db: Database | None) -> None:
        self.settings = settings
        self.db = db

    def generate(
        self,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> ObsidianSyncSummary:
        """Render LMS_Dashboard.md from SQLite and write atomically unless dry_run=True."""
        target_path = (
            self.settings.paths.obsidian_vault / self.settings.paths.obsidian_dashboard_file
        )
        summary = ObsidianSyncSummary(dry_run=dry_run, output_path=target_path)

        if self.db is None:
            return summary

        run_id: int | None = None
        if not dry_run:
            self.db.initialize()
            run_id = self.db.start_sync_run("obsidian")

        try:
            tz_name = self.settings.app.timezone
            tz = ZoneInfo(tz_name)
            now_kst = now.astimezone(tz) if now is not None else datetime.now(tz)
            urgent_hours = self.settings.lms.urgent_within_hours
            recent_days = self.settings.lms.recent_items_days
            show_overdue = self.settings.lms.show_overdue

            active_courses = self.db.get_active_courses()
            assignments = self.db.get_upcoming_deadlines(
                now=now_kst,
                tz_name=tz_name,
                show_overdue=show_overdue,
                active_courses_only=True,
            )
            announcements = self.db.get_latest_announcements(
                limit=20,
                active_courses_only=True,
                max_age_days=recent_days,
                now=now_kst,
                tz_name=tz_name,
            )
            emails = self.db.get_recent_emails(
                limit=15,
                max_age_days=recent_days,
                now=now_kst,
                tz_name=tz_name,
            )
            materials = self.db.get_downloaded_materials(active_courses_only=True)
            last_lms_sync = (
                self.db.get_last_successful_sync_run("lms")
                or self.db.get_last_successful_sync_run()
            )

            summary.active_courses_count = len(active_courses)
            summary.deadlines_count = len(assignments)
            summary.announcements_count = len(announcements)
            summary.materials_count = len(materials)

            markdown = self._render_markdown(
                now_kst=now_kst,
                tz_name=tz_name,
                urgent_hours=urgent_hours,
                recent_days=recent_days,
                active_courses_count=len(active_courses),
                assignments=assignments,
                announcements=announcements,
                emails=emails,
                materials=materials,
                last_sync=last_lms_sync,
            )

            if not dry_run:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = target_path.with_name(f".{target_path.name}.tmp")
                tmp_path.write_text(markdown, encoding="utf-8")
                os.replace(tmp_path, target_path)

                if run_id is not None:
                    self.db.finish_sync_run(
                        run_id,
                        "SUCCESS",
                        (
                            f"deadlines={summary.deadlines_count}, "
                            f"announcements={summary.announcements_count}, "
                            f"materials={summary.materials_count}"
                        ),
                    )
                logger.info("Generated Obsidian dashboard at '%s'.", target_path)

            return summary

        except Exception as exc:
            summary.status = "FAILED"
            if not dry_run and run_id is not None:
                self.db.finish_sync_run(run_id, "FAILED", str(exc))
            raise

    def _render_assignment_table(
        self,
        rows: list[tuple[datetime, Any]],
        *,
        now_kst: datetime,
        tz_name: str,
        urgent: bool,
    ) -> list[str]:
        lines = [
            "| Course | Assignment | Due Date (KST) | Remaining | Link |",
            "| --- | --- | --- | --- | --- |",
        ]
        for due_dt, row in rows:
            course_name = _escape_md_cell(row["course_name"] or row["course_id"])
            title = _escape_md_cell(row["title"])
            summary_html = _format_summary_for_table(row["description_summary"])
            assignment_cell = f"**{title}**<br>{summary_html}" if summary_html else title
            due_display = _format_kst_datetime(row["due_at"], tz_name)
            rem_label = (
                f"🔥 {format_remaining_time(due_dt, now_kst)}"
                if urgent
                else f"⏳ {format_remaining_time(due_dt, now_kst)}"
            )
            html_url = str(row["html_url"] or "").strip()
            link_cell = f"[Open]({html_url})" if html_url else "-"
            lines.append(
                f"| {course_name} | {assignment_cell} | {due_display} | {rem_label} | {link_cell} |"
            )
        return lines

    def _render_markdown(
        self,
        *,
        now_kst: datetime,
        tz_name: str,
        urgent_hours: int,
        recent_days: int,
        active_courses_count: int,
        assignments: list[Any],
        announcements: list[Any],
        emails: list[Any],
        materials: list[Any],
        last_sync: Any,
    ) -> str:
        urgent_cutoff = now_kst + timedelta(hours=urgent_hours)
        urgent_assignments: list[tuple[datetime, Any]] = []
        later_assignments: list[tuple[datetime, Any]] = []

        for row in assignments:
            due_dt = parse_iso_in_tz(row["due_at"], tz_name)
            if due_dt is None:
                continue
            if due_dt <= urgent_cutoff:
                urgent_assignments.append((due_dt, row))
            else:
                later_assignments.append((due_dt, row))

        urgent_announcements = [
            row for row in announcements if int(row["is_urgent"] or 0) == 1
        ]
        unread_emails = [row for row in emails if int(row["is_unread"] or 0) == 1]

        lines: list[str] = [
            "---",
            "generated_by: personal-ai-manager",
            f"updated_at: {now_kst.isoformat()}",
            "---",
            "",
            "# LMS Dashboard",
            "",
            "> [!NOTE]",
            "> This file is auto-generated from `data/state.db`. Only current and upcoming items are shown, sorted most urgent first.",
            "",
            f"## 🔥 Gấp (Trong {urgent_hours}h & Khẩn cấp)",
            "",
        ]

        if not urgent_assignments and not urgent_announcements and not unread_emails:
            lines.append("_Không có hạn chót gấp hay thông báo/email khẩn cấp nào._")
        else:
            if urgent_assignments:
                lines.extend(["### ⏰ Hạn chót gấp", ""])
                lines.extend(
                    self._render_assignment_table(
                        urgent_assignments, now_kst=now_kst, tz_name=tz_name, urgent=True
                    )
                )
                lines.append("")

            if urgent_announcements:
                lines.extend(["### 🚨 Thông báo khẩn gần đây", ""])
                for row in urgent_announcements:
                    course_name = _escape_md_cell(row["course_name"] or row["course_id"])
                    posted_display = _format_kst_datetime(row["posted_at"], tz_name)
                    title = _escape_md_cell(row["title"])
                    lines.append(f"- 🚨 **[{course_name}] {title}** ({posted_display})")
                lines.append("")

            if unread_emails:
                lines.extend(["### 📧 Email chưa đọc gần đây", ""])
                for row in unread_emails:
                    sender = _escape_md_cell(row["sender"] or "Unknown")
                    subject = _escape_md_cell(row["subject"] or "(No subject)")
                    received_display = _format_kst_datetime(row["received_at"], tz_name)
                    lines.append(f"- 📧 **{subject}** — {sender} ({received_display})")
                lines.append("")

        lines.extend(["", f"## 📅 Sắp tới (Sau {urgent_hours}h)", ""])
        if not later_assignments:
            lines.append("_Không có hạn chót sắp tới nào khác._")
        else:
            lines.extend(
                self._render_assignment_table(
                    later_assignments, now_kst=now_kst, tz_name=tz_name, urgent=False
                )
            )

        lines.extend(["", f"## 📢 Thông báo gần đây ({recent_days} ngày gần nhất)", ""])
        if not announcements:
            lines.append("_Không có thông báo mới trong khoảng thời gian gần đây._")
        else:
            lines.extend(
                [
                    "| Course | Date (KST) | Title |",
                    "| --- | --- | --- |",
                ]
            )
            for row in announcements:
                course_name = _escape_md_cell(row["course_name"] or row["course_id"])
                posted_display = _format_kst_datetime(row["posted_at"], tz_name)
                title = _escape_md_cell(row["title"])
                urgent_prefix = "🚨 " if int(row["is_urgent"] or 0) == 1 else ""
                summary_html = _format_summary_for_table(row["ai_summary"])
                title_cell = (
                    f"{urgent_prefix}**{title}**<br>{summary_html}"
                    if summary_html
                    else f"{urgent_prefix}{title}"
                )
                lines.append(f"| {course_name} | {posted_display} | {title_cell} |")

        lines.extend(["", f"## 📧 Email gần đây ({recent_days} ngày gần nhất)", ""])
        if not emails:
            lines.append("_Không có email mới trong khoảng thời gian gần đây._")
        else:
            lines.extend(
                [
                    "| Date (KST) | Sender | Subject | Status |",
                    "| --- | --- | --- | --- |",
                ]
            )
            for row in emails:
                received_display = _format_kst_datetime(row["received_at"], tz_name)
                sender = _escape_md_cell(row["sender"] or "Unknown")
                subject = _escape_md_cell(row["subject"] or "(No subject)")
                status = "🔵 Unread" if int(row["is_unread"] or 0) == 1 else "Read"
                lines.append(f"| {received_display} | {sender} | {subject} | {status} |")

        lines.extend(["", "## Downloaded Materials", ""])
        if not materials:
            lines.append("_No materials downloaded yet._")
        else:
            areas_dir = self.settings.paths.obsidian_areas_dir.strip("/\\")
            grouped: dict[str, list[tuple[str, str]]] = defaultdict(list)
            for row in materials:
                course_label = str(row["course_name"] or row["course_id"]).strip()
                folder_path = row["course_folder_path"]
                folder_name = (
                    Path(folder_path).name
                    if folder_path
                    else sanitize_windows_name(course_label, is_file=False)
                )
                file_name = str(row["file_name"])
                wikilink = f"[[{areas_dir}/{folder_name}/materials/{file_name}|{file_name}]]"
                grouped[course_label].append((file_name, wikilink))

            for course_label in sorted(grouped):
                lines.append(f"### {course_label}")
                for _, wikilink in grouped[course_label]:
                    lines.append(f"- {wikilink}")
                lines.append("")

        last_sync_ts = (
            _format_kst_datetime(
                last_sync["finished_at"] or last_sync["started_at"],
                tz_name,
            )
            if last_sync is not None
            else "N/A"
        )
        last_sync_source = str(last_sync["source"]) if last_sync is not None else "-"

        lines.extend(
            [
                "## Sync Metadata",
                "",
                f"- **Last Successful Sync:** {last_sync_ts} (`{last_sync_source}`)",
                f"- **Active Courses:** {active_courses_count}",
                f"- **Dashboard Generated:** {now_kst.strftime('%Y-%m-%d %H:%M:%S %Z')}",
                "",
            ]
        )
        return "\n".join(lines)
