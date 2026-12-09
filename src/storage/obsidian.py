"""Generated Obsidian LMS Dashboard writer (strictly isolated to LMS_Dashboard.md)."""

from __future__ import annotations

import logging
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.collectors.lms_sync import sanitize_windows_name
from src.config import Settings
from src.storage.db import Database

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

    def generate(self, dry_run: bool = False) -> ObsidianSyncSummary:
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
            now_kst = datetime.now(ZoneInfo(tz_name))

            active_courses = self.db.get_active_courses()
            assignments = self.db.get_assignments_with_due_dates(active_courses_only=True)
            announcements = self.db.get_latest_announcements(limit=20, active_courses_only=True)
            materials = self.db.get_downloaded_materials(active_courses_only=True)
            last_lms_sync = self.db.get_last_successful_sync_run("lms") or self.db.get_last_successful_sync_run()

            summary.active_courses_count = len(active_courses)
            summary.deadlines_count = len(assignments)
            summary.announcements_count = len(announcements)
            summary.materials_count = len(materials)

            markdown = self._render_markdown(
                now_kst=now_kst,
                tz_name=tz_name,
                active_courses_count=len(active_courses),
                assignments=assignments,
                announcements=announcements,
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

    def _render_markdown(
        self,
        *,
        now_kst: datetime,
        tz_name: str,
        active_courses_count: int,
        assignments: list[Any],
        announcements: list[Any],
        materials: list[Any],
        last_sync: Any,
    ) -> str:
        lines: list[str] = [
            "---",
            "generated_by: personal-ai-manager",
            f"updated_at: {now_kst.isoformat()}",
            "---",
            "",
            "# LMS Dashboard",
            "",
            "> [!NOTE]",
            "> This file is auto-generated from `data/state.db`. Do not edit manually; changes will be overwritten on the next sync.",
            "",
            "## Overdue & Upcoming Deadlines",
            "",
        ]

        if not assignments:
            lines.append("_No assignments with due dates found._")
        else:
            lines.extend(
                [
                    "| Course | Assignment | Due Date (KST) | Status | Link |",
                    "| --- | --- | --- | --- | --- |",
                ]
            )
            for row in assignments:
                course_name = _escape_md_cell(row["course_name"] or row["course_id"])
                title = _escape_md_cell(row["title"])
                summary_html = _format_summary_for_table(row["description_summary"])
                assignment_cell = f"**{title}**<br>{summary_html}" if summary_html else title
                due_raw = row["due_at"]
                due_display = _format_kst_datetime(due_raw, tz_name)

                submitted = int(row["submitted"] or 0) == 1
                if submitted:
                    status = "✅ Submitted"
                else:
                    is_overdue = False
                    try:
                        due_dt = datetime.fromisoformat(due_raw)
                        if due_dt.tzinfo is None:
                            due_dt = due_dt.replace(tzinfo=ZoneInfo(tz_name))
                        is_overdue = due_dt < now_kst
                    except (TypeError, ValueError):
                        pass
                    status = "🔴 Overdue" if is_overdue else "⏳ Pending"

                html_url = str(row["html_url"] or "").strip()
                link_cell = f"[Open]({html_url})" if html_url else "-"
                lines.append(
                    f"| {course_name} | {assignment_cell} | {due_display} | {status} | {link_cell} |"
                )

        lines.extend(["", "## Latest Announcements", ""])
        if not announcements:
            lines.append("_No announcements found._")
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
