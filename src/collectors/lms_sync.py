"""Canvas / LearningX LMS collector with Windows-safe material downloads."""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests

from src.collectors.lms_auth import (
    AuthExpiredError,
    LMSAuthManager,
    LMSAuthSession,
    extract_canvas_error_message,
    is_invalid_token_response,
)
from src.config import Settings
from src.storage.db import Database

logger = logging.getLogger(__name__)

_ILLEGAL_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_EMOJI_RE = re.compile(
    r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\uFE0E\uFE0F\u200D\u20E3]+"
)
_WHITESPACE_RE = re.compile(r"\s+")
_LINK_SEGMENT_RE = re.compile(r'<([^>]+)>([^<]*)')
_REL_NEXT_RE = re.compile(r'\brel\s*=\s*"?([^";,]+)"?', re.IGNORECASE)

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def strip_emojis(text: str) -> str:
    """Remove emoji and invisible formatting characters while keeping text and punctuation."""
    cleaned = _EMOJI_RE.sub("", str(text or ""))
    return "".join(ch for ch in cleaned if unicodedata.category(ch) not in {"So", "Cf"})


def sanitize_windows_name(
    name: str,
    replacement: str = "_",
    max_length: int = 120,
    is_file: bool = False,
) -> str:
    """Sanitize a folder or file name for Windows 11 NTFS compatibility."""
    raw = strip_emojis(str(name or ""))
    cleaned = _ILLEGAL_WIN_CHARS_RE.sub(replacement, raw)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")

    if not cleaned or (replacement and not cleaned.strip(replacement)):
        return "untitled"

    if is_file:
        path_obj = Path(cleaned)
        suffix = path_obj.suffix
        stem = path_obj.stem if suffix else cleaned
        stem = stem.strip(" .")

        if not stem:
            stem = "untitled"

        if stem.upper() in _WINDOWS_RESERVED_NAMES:
            stem = f"_{stem}"

        if len(stem) + len(suffix) > max_length:
            allowed_stem_len = max(1, max_length - len(suffix))
            stem = stem[:allowed_stem_len].rstrip(" .") or "untitled"

        result = f"{stem}{suffix}".rstrip(" .")
        return result or "untitled"

    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"

    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(" .")

    return cleaned or "untitled"


def parse_next_link(link_header: str | None) -> str | None:
    """Parse an RFC 5988 Link header and return the URL for rel='next', if present."""
    if not link_header:
        return None

    for url, params_part in _LINK_SEGMENT_RE.findall(link_header):
        rel_match = _REL_NEXT_RE.search(params_part)
        if not rel_match:
            continue
        relations = {token.strip().lower() for token in rel_match.group(1).split()}
        if "next" in relations:
            return url.strip()

    return None


def convert_to_timezone(iso_str: str | None, tz_name: str = "Asia/Seoul") -> str | None:
    """Convert an ISO-8601 timestamp string to the configured target timezone."""
    if not iso_str:
        return None

    raw = str(iso_str).strip()
    if not raw:
        return None

    normalized = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        logger.warning("Unable to parse ISO timestamp '%s'; treating as None.", raw)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt.astimezone(ZoneInfo(tz_name)).isoformat()


_NON_ONLINE_SUBMISSION_TYPES = frozenset({"none", "not_graded", "on_paper"})


def is_non_online_assignment(assignment_payload: dict[str, Any]) -> bool:
    """Return True if submission_types only contains non-online/placeholder types."""
    raw_types = assignment_payload.get("submission_types")
    if not isinstance(raw_types, (list, tuple, set)):
        return False
    cleaned = [str(t).strip().lower() for t in raw_types if str(t).strip()]
    if not cleaned:
        return False
    return all(t in _NON_ONLINE_SUBMISSION_TYPES for t in cleaned)


def is_submission_completed(assignment_payload: dict[str, Any]) -> int:
    """Return 1 if an assignment payload reflects a completed, graded, or excused submission."""
    submission = assignment_payload.get("submission")
    if not isinstance(submission, dict):
        return 0

    workflow_state = str(submission.get("workflow_state") or "").strip().lower()
    if workflow_state in {"submitted", "graded", "pending_review"}:
        return 1
    if submission.get("submitted_at"):
        return 1
    if submission.get("score") is not None:
        return 1
    if submission.get("excused") is True:
        return 1
    return 0


@dataclass
class SyncSummary:
    """Structured summary of an LMS sync run."""

    status: str = "SUCCESS"
    dry_run: bool = False
    courses_seen: int = 0
    courses_upserted: int = 0
    courses_deactivated: int = 0
    assignments_seen: int = 0
    assignments_upserted: int = 0
    announcements_seen: int = 0
    announcements_upserted: int = 0
    materials_seen: int = 0
    materials_downloaded: int = 0
    materials_skipped: int = 0
    materials_would_download: int = 0
    planned_actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class LMSSyncer:
    """Collects active Canvas courses, assignments, announcements, and materials."""

    def __init__(
        self,
        settings: Settings,
        db: Database | None,
        auth_manager: LMSAuthManager,
    ) -> None:
        self.settings = settings
        self.db = db
        self.auth_manager = auth_manager
        self._auth_session: LMSAuthSession | None = None

    def _build_url(self, path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            return path_or_url
        base = f"{self.settings.lms.base_url}/"
        return urljoin(base, path_or_url.lstrip("/"))

    def _request(
        self,
        method: str,
        path_or_url: str,
        params: dict[str, Any] | None = None,
        stream: bool = False,
        allow_404: bool = False,
        allow_forbidden: bool = False,
        resource_label: str | None = None,
    ) -> requests.Response:
        if self._auth_session is None:
            raise RuntimeError("LMSAuthSession has not been initialized.")

        url = self._build_url(path_or_url)
        response = self._auth_session.session.request(
            method=method,
            url=url,
            params=params,
            timeout=self.settings.lms.request_timeout_seconds,
            stream=stream,
        )

        if response.status_code in (401, 403):
            detail = extract_canvas_error_message(response)
            detail_suffix = f" ({detail})" if detail else ""
            if is_invalid_token_response(response) or not allow_forbidden:
                response.close()
                msg = f"AUTH_EXPIRED: LMS returned HTTP {response.status_code} for {url}{detail_suffix}"
                logger.error(msg)
                raise AuthExpiredError(msg)

            label = resource_label or url
            logger.warning(
                "%s disabled or restricted (HTTP %d%s), skipping.",
                label,
                response.status_code,
                detail_suffix,
            )
            response.close()
            return response

        if allow_404 and response.status_code == 404:
            return response

        content_type = response.headers.get("Content-Type", "").lower()
        if not stream and response.status_code == 200 and "text/html" in content_type:
            response.close()
            msg = f"AUTH_EXPIRED: LMS returned HTML login page instead of JSON for {url}"
            logger.error(msg)
            raise AuthExpiredError(msg)

        response.raise_for_status()
        return response

    def _get_paginated(
        self,
        path_or_url: str,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
        allow_forbidden: bool = False,
        resource_label: str | None = None,
        max_pages: int = 100,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_url: str | None = path_or_url
        current_params = params
        visited: set[str] = set()

        for _ in range(max_pages):
            if not next_url:
                break
            resolved = self._build_url(next_url)
            if current_params is None and resolved in visited:
                logger.warning("Pagination loop detected for URL: %s", resolved)
                break
            visited.add(resolved)

            response = self._request(
                "GET",
                next_url,
                params=current_params,
                stream=False,
                allow_404=allow_404,
                allow_forbidden=allow_forbidden,
                resource_label=resource_label,
            )
            current_params = None

            if allow_404 and response.status_code == 404:
                logger.warning("Endpoint returned 404 (skipping): %s", resolved)
                break
            if allow_forbidden and response.status_code in (401, 403):
                break

            payload = response.json()
            if isinstance(payload, list):
                results.extend(item for item in payload if isinstance(item, dict))
            elif isinstance(payload, dict):
                results.append(payload)

            next_url = parse_next_link(response.headers.get("Link"))

        return results

    def _fetch_target_courses(self) -> list[dict[str, Any]]:
        if self.settings.lms.only_favorites:
            raw_courses = self._get_paginated(
                "/api/v1/users/self/favorites/courses",
                params={
                    "include[]": "term",
                    "per_page": self.settings.lms.per_page,
                },
            )
        else:
            raw_courses = self._get_paginated(
                "/api/v1/courses",
                params={
                    "enrollment_state": "active",
                    "include[]": "term",
                    "per_page": self.settings.lms.per_page,
                },
            )

        exclude_ids = set(self.settings.lms.exclude_course_ids)
        include_ids = set(self.settings.lms.include_course_ids)
        exclude_prefixes = tuple(
            p.casefold() for p in self.settings.lms.exclude_name_prefixes if p
        )

        courses_by_id: dict[str, dict[str, Any]] = {}
        for course in raw_courses:
            cid = str(course.get("id") or "").strip()
            if cid:
                courses_by_id[cid] = course

        for cid in self.settings.lms.include_course_ids:
            if cid in courses_by_id or cid in exclude_ids:
                continue
            resp = self._request(
                "GET",
                f"/api/v1/courses/{cid}",
                params={"include[]": "term"},
                stream=False,
                allow_404=True,
                allow_forbidden=True,
                resource_label=f"Course {cid}: /courses/{cid}",
            )
            if resp.status_code in (401, 403, 404):
                continue
            payload = resp.json()
            if isinstance(payload, dict) and str(payload.get("id") or "").strip():
                courses_by_id[str(payload["id"]).strip()] = payload

        filtered: list[dict[str, Any]] = []
        for course_id, course in courses_by_id.items():
            course_name = str(course.get("name") or "").strip()
            if not course_id or not course_name:
                continue
            if course_id in exclude_ids:
                logger.info("Skipping excluded course ID %s (%s).", course_id, course_name)
                continue

            if course_id not in include_ids and exclude_prefixes:
                normalized_name = strip_emojis(course_name).strip()
                if normalized_name.casefold().startswith(exclude_prefixes):
                    logger.info(
                        "Skipping course ID %s (%s) matching exclude_name_prefixes.",
                        course_id,
                        course_name,
                    )
                    continue

            filtered.append(course)

        return filtered

    def sync(self, dry_run: bool = False) -> SyncSummary:
        """Synchronize LMS courses, assignments, announcements, and course files."""
        summary = SyncSummary(dry_run=dry_run)
        run_id: int | None = None

        if not dry_run:
            if self.db is None:
                raise ValueError("Database instance is required when dry_run=False.")
            self.db.initialize()
            run_id = self.db.start_sync_run("lms")

        try:
            self._auth_session = self.auth_manager.build_session()
            self.auth_manager.verify_session(self._auth_session)
            courses = self._fetch_target_courses()

            active_course_ids: set[str] = set()
            for course in courses:
                course_id = str(course["id"]).strip()
                active_course_ids.add(course_id)
                summary.courses_seen += 1
                self._sync_course(course, summary, dry_run=dry_run)

            if not dry_run and self.db is not None:
                summary.courses_deactivated = self.db.deactivate_missing_courses(active_course_ids)
                msg = (
                    f"courses={summary.courses_seen}, "
                    f"assignments={summary.assignments_seen}, "
                    f"announcements={summary.announcements_seen}, "
                    f"materials_downloaded={summary.materials_downloaded}"
                )
                self.db.finish_sync_run(run_id, "SUCCESS", msg)  # type: ignore[arg-type]

            logger.info(
                "LMS sync completed (dry_run=%s): courses=%d, assignments=%d, announcements=%d, "
                "downloaded=%d, would_download=%d, skipped=%d",
                dry_run,
                summary.courses_seen,
                summary.assignments_seen,
                summary.announcements_seen,
                summary.materials_downloaded,
                summary.materials_would_download,
                summary.materials_skipped,
            )
            return summary

        except AuthExpiredError as exc:
            summary.status = "AUTH_EXPIRED"
            summary.errors.append(str(exc))
            if not dry_run and self.db is not None and run_id is not None:
                self.db.finish_sync_run(run_id, "AUTH_EXPIRED", str(exc))
            raise
        except Exception as exc:
            summary.status = "FAILED"
            summary.errors.append(str(exc))
            logger.exception("LMS sync failed: %s", exc)
            if not dry_run and self.db is not None and run_id is not None:
                self.db.finish_sync_run(run_id, "FAILED", str(exc))
            raise

    def _sync_course(
        self,
        course: dict[str, Any],
        summary: SyncSummary,
        dry_run: bool,
    ) -> None:
        course_id = str(course["id"])
        course_name = str(course["name"]).strip()
        course_code = str(course.get("course_code") or "").strip() or None
        term_obj = course.get("term")
        term_name = (
            str(term_obj.get("name") or "").strip() or None
            if isinstance(term_obj, dict)
            else None
        )

        safe_course_folder = sanitize_windows_name(course_name, is_file=False)
        course_dir = (
            self.settings.paths.obsidian_vault
            / self.settings.paths.obsidian_areas_dir
            / safe_course_folder
        )
        materials_dir = course_dir / "materials"

        if dry_run:
            existing = self.db.get_course(course_id) if self.db is not None else None
            if existing is None:
                summary.courses_upserted += 1
                summary.planned_actions.append(
                    f"[COURSE] Add '{course_name}' -> {course_dir}"
                )
        else:
            assert self.db is not None
            outcome = self.db.upsert_course(
                course_id=course_id,
                code=course_code,
                name=course_name,
                term=term_name,
                local_folder_path=course_dir,
                is_active=1,
            )
            if outcome in {"inserted", "updated"}:
                summary.courses_upserted += 1

        self._sync_assignments(course_id, summary, dry_run=dry_run)
        announcement_attachments = self._sync_announcements(
            course_id, summary, dry_run=dry_run
        )
        self._sync_materials(
            course_id,
            materials_dir,
            summary,
            dry_run=dry_run,
            extra_files=announcement_attachments,
        )

    def _sync_assignments(
        self,
        course_id: str,
        summary: SyncSummary,
        dry_run: bool,
    ) -> None:
        assignments = self._get_paginated(
            f"/api/v1/courses/{course_id}/assignments",
            params={
                "include[]": "submission",
                "per_page": self.settings.lms.per_page,
            },
            allow_404=True,
            allow_forbidden=True,
            resource_label=f"Course {course_id}: /assignments",
        )

        tz_name = self.settings.app.timezone
        for item in assignments:
            aid = str(item.get("id") or "").strip()
            title = str(item.get("name") or "").strip()
            if not aid or not title:
                continue

            if is_non_online_assignment(item):
                logger.debug(
                    "Skipping non-online assignment %s ('%s') with submission_types=%s.",
                    aid,
                    title,
                    item.get("submission_types"),
                )
                if not dry_run and self.db is not None:
                    self.db.delete_assignment(aid)
                continue

            summary.assignments_seen += 1
            due_at = convert_to_timezone(item.get("due_at"), tz_name)
            last_updated = convert_to_timezone(item.get("updated_at"), tz_name)
            submitted = is_submission_completed(item)
            html_url = str(item.get("html_url") or "").strip() or None
            description_raw = item.get("description")
            if description_raw is not None:
                description_raw = str(description_raw)

            if dry_run:
                existing = self.db.get_assignment(aid) if self.db is not None else None
                if existing is None or existing["last_updated"] != last_updated:
                    summary.assignments_upserted += 1
                    summary.planned_actions.append(
                        f"[ASSIGNMENT] Sync '{title}' (course={course_id}, due={due_at})"
                    )
            else:
                assert self.db is not None
                outcome = self.db.upsert_assignment(
                    assignment_id=aid,
                    course_id=course_id,
                    title=title,
                    due_at=due_at,
                    submitted=submitted,
                    html_url=html_url,
                    description_raw=description_raw,
                    last_updated=last_updated,
                )
                if outcome in {"inserted", "updated"}:
                    summary.assignments_upserted += 1

    def _sync_announcements(
        self,
        course_id: str,
        summary: SyncSummary,
        dry_run: bool,
    ) -> list[dict[str, Any]]:
        now_utc = datetime.now(timezone.utc)
        start_dt = now_utc - timedelta(days=self.settings.lms.announcements_lookback_days)
        end_dt = now_utc + timedelta(days=1)

        announcements = self._get_paginated(
            "/api/v1/announcements",
            params={
                "context_codes[]": f"course_{course_id}",
                "start_date": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_date": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "per_page": self.settings.lms.per_page,
            },
            allow_404=True,
            allow_forbidden=True,
            resource_label=f"Course {course_id}: /announcements",
        )

        attachments: list[dict[str, Any]] = []
        tz_name = self.settings.app.timezone
        for item in announcements:
            ann_id = str(item.get("id") or "").strip()
            title = str(item.get("title") or "").strip()
            if not ann_id or not title:
                continue

            raw_attachments = item.get("attachments")
            if isinstance(raw_attachments, list):
                for idx, att in enumerate(raw_attachments):
                    if not isinstance(att, dict):
                        continue
                    att_copy = dict(att)
                    if not str(att_copy.get("id") or "").strip():
                        att_copy["id"] = f"ann_{ann_id}_att_{idx}"
                    attachments.append(att_copy)

            summary.announcements_seen += 1
            posted_at = convert_to_timezone(item.get("posted_at"), tz_name)
            raw_text = item.get("message")
            if raw_text is not None:
                raw_text = str(raw_text)

            if dry_run:
                existing = self.db.get_announcement(ann_id) if self.db is not None else None
                if existing is None or existing["raw_text"] != raw_text:
                    summary.announcements_upserted += 1
                    summary.planned_actions.append(
                        f"[ANNOUNCEMENT] Sync '{title}' (course={course_id})"
                    )
            else:
                assert self.db is not None
                outcome = self.db.upsert_announcement(
                    announcement_id=ann_id,
                    course_id=course_id,
                    title=title,
                    posted_at=posted_at,
                    raw_text=raw_text,
                )
                if outcome in {"inserted", "updated"}:
                    summary.announcements_upserted += 1

        return attachments

    def _collect_course_files(
        self,
        course_id: str,
        extra_files: list[dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        files_by_id: dict[str, dict[str, Any]] = {}

        direct_files = self._get_paginated(
            f"/api/v1/courses/{course_id}/files",
            params={"per_page": self.settings.lms.per_page},
            allow_404=True,
            allow_forbidden=True,
            resource_label=f"Course {course_id}: /files",
        )
        for file_obj in direct_files:
            fid = str(file_obj.get("id") or "").strip()
            if fid:
                files_by_id[fid] = file_obj

        modules = self._get_paginated(
            f"/api/v1/courses/{course_id}/modules",
            params={"include[]": "items", "per_page": self.settings.lms.per_page},
            allow_404=True,
            allow_forbidden=True,
            resource_label=f"Course {course_id}: /modules",
        )
        for module in modules:
            items = module.get("items")
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("type") != "File":
                    continue
                content_id = str(item.get("content_id") or "").strip()
                item_url = str(item.get("url") or "").strip()
                if content_id and content_id in files_by_id:
                    continue
                if not item_url:
                    continue
                resp = self._request(
                    "GET",
                    item_url,
                    stream=False,
                    allow_404=True,
                    allow_forbidden=True,
                    resource_label=f"Course {course_id}: module file {content_id or item_url}",
                )
                if resp.status_code in (401, 403, 404):
                    continue
                meta = resp.json()
                if isinstance(meta, dict):
                    fid = str(meta.get("id") or content_id).strip()
                    if fid:
                        files_by_id[fid] = meta

        for file_obj in extra_files or []:
            fid = str(file_obj.get("id") or "").strip()
            if fid and fid not in files_by_id:
                files_by_id[fid] = file_obj

        return files_by_id

    def _sync_materials(
        self,
        course_id: str,
        materials_dir: Path,
        summary: SyncSummary,
        dry_run: bool,
        extra_files: list[dict[str, Any]] | None = None,
    ) -> None:
        files_by_id = self._collect_course_files(course_id, extra_files=extra_files)
        allowed_exts = set(self.settings.lms.allowed_extensions)
        max_bytes = self.settings.lms.max_file_size_mb * 1024 * 1024
        tz_name = self.settings.app.timezone
        used_paths: set[Path] = set()

        for file_id in sorted(files_by_id):
            file_obj = files_by_id[file_id]
            raw_name = str(
                file_obj.get("display_name") or file_obj.get("filename") or ""
            ).strip()
            remote_url = str(file_obj.get("url") or "").strip()
            if not raw_name or not remote_url:
                continue

            ext = Path(raw_name).suffix.lower()
            if allowed_exts and ext not in allowed_exts:
                continue

            size_val = file_obj.get("size")
            if isinstance(size_val, (int, float)) and max_bytes > 0 and size_val > max_bytes:
                logger.info(
                    "Skipping oversized file '%s' (%d bytes > %d MB limit).",
                    raw_name,
                    int(size_val),
                    self.settings.lms.max_file_size_mb,
                )
                continue

            summary.materials_seen += 1
            safe_file_name = sanitize_windows_name(raw_name, is_file=True)
            target_path = materials_dir / safe_file_name

            # Disambiguate colliding file names inside the same course folder.
            if target_path in used_paths:
                stem = Path(safe_file_name).stem
                suffix = Path(safe_file_name).suffix
                disambiguated = sanitize_windows_name(
                    f"{stem}_{file_id}{suffix}", is_file=True
                )
                target_path = materials_dir / disambiguated
            used_paths.add(target_path)

            remote_updated_at = convert_to_timezone(
                file_obj.get("updated_at") or file_obj.get("modified_at"),
                tz_name,
            )

            needs_download = (
                self.db.material_needs_download(file_id, remote_updated_at, target_path)
                if self.db is not None
                else True
            )

            if not needs_download:
                summary.materials_skipped += 1
                continue

            if not self.settings.lms.download_materials:
                summary.materials_skipped += 1
                continue

            if dry_run:
                summary.materials_would_download += 1
                summary.planned_actions.append(
                    f"[MATERIAL] Download '{target_path.name}' -> {target_path}"
                )
                continue

            assert self.db is not None
            downloaded = self._download_file(
                remote_url,
                target_path,
                resource_label=f"Course {course_id}: file '{raw_name}'",
            )
            if not downloaded:
                summary.materials_skipped += 1
                continue

            downloaded_at = datetime.now(ZoneInfo(tz_name)).isoformat()
            self.db.upsert_material(
                material_id=file_id,
                course_id=course_id,
                file_name=target_path.name,
                remote_url=remote_url,
                local_path=target_path,
                remote_updated_at=remote_updated_at,
                downloaded_at=downloaded_at,
            )
            summary.materials_downloaded += 1

    def _download_file(
        self,
        url: str,
        target_path: Path,
        resource_label: str | None = None,
    ) -> bool:
        response = self._request(
            "GET",
            url,
            stream=True,
            allow_forbidden=True,
            resource_label=resource_label,
        )
        if response.status_code in (401, 403):
            return False

        target_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = target_path.with_name(target_path.name + ".part")
        max_bytes = max(0, int(self.settings.lms.max_file_size_mb)) * 1024 * 1024
        bytes_written = 0
        try:
            with part_path.open("wb") as fh:
                for chunk in response.iter_content(chunk_size=65_536):
                    if chunk:
                        bytes_written += len(chunk)
                        if max_bytes > 0 and bytes_written > max_bytes:
                            logger.warning(
                                "Aborting download for %s: streamed size exceeded %d MB limit.",
                                resource_label or target_path.name,
                                self.settings.lms.max_file_size_mb,
                            )
                            fh.close()
                            part_path.unlink(missing_ok=True)
                            return False
                        fh.write(chunk)
            part_path.replace(target_path)
            return True
        except Exception:
            if part_path.exists():
                part_path.unlink(missing_ok=True)
            raise
        finally:
            response.close()
