"""Gemini AI summarizer for LMS announcements and assignments."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from src.config import Settings, get_gemini_api_key
from src.storage.db import Database

logger = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "agent" / "prompts"
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_URGENT_TITLE_KEYWORDS = ("긴급", "휴강", "보강")


class GeminiAPIKeyMissingError(Exception):
    """Raised when GEMINI_API_KEY is not configured in config/.env."""


class RateLimitExhaustedError(Exception):
    """Raised when HTTP 429 rate limits persist after exponential backoff retries."""


@dataclass
class SummarizerSummary:
    """Structured summary of an AI summarization run."""

    status: str = "SUCCESS"
    dry_run: bool = False
    rate_limited: bool = False
    announcements_summarized: int = 0
    assignments_summarized: int = 0
    skipped: int = 0
    failed: int = 0
    planned_actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def is_rate_limit_error(exc: Exception) -> bool:
    """Return True if exc represents an HTTP 429 / RESOURCE_EXHAUSTED rate-limit error."""
    if getattr(exc, "code", None) == 429 or getattr(exc, "status_code", None) == 429:
        return True
    resp = getattr(exc, "response", None)
    if getattr(resp, "status_code", None) == 429:
        return True

    msg = str(exc).upper()
    return any(
        token in msg
        for token in (
            "429",
            "RESOURCE_EXHAUSTED",
            "RATE LIMIT",
            "RATE_LIMIT",
            "TOO MANY REQUESTS",
        )
    )


def load_prompt(filename: str) -> str:
    """Load a system prompt Markdown file from src/agent/prompts/."""
    prompt_path = PROMPTS_DIR / filename
    if not prompt_path.exists():
        raise FileNotFoundError(f"Prompt file not found: {prompt_path}")
    return prompt_path.read_text(encoding="utf-8").strip()


def clean_raw_text(raw_html: str | None, max_chars: int = 4000) -> str:
    """Strip HTML tags and normalize whitespace for LLM input."""
    if not raw_html:
        return ""
    text = unescape(_HTML_TAG_RE.sub(" ", raw_html))
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_chars:
        return text[: max_chars - 3] + "..."
    return text


def format_due_kst(due_at: str | None, tz_name: str = "Asia/Seoul") -> str:
    """Format an ISO due_at timestamp strictly from SQLite into KST."""
    if not due_at or not str(due_at).strip():
        return "Không có hạn chót"
    raw = str(due_at).strip()
    normalized = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(tz_name))
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M KST")
    except ValueError:
        return raw


def is_deadline_urgent(
    due_at: str | None,
    *,
    now: datetime | None = None,
    tz_name: str = "Asia/Seoul",
    within_hours: int = 48,
) -> bool:
    """Return True if due_at falls within the next within_hours from now."""
    if not due_at or not str(due_at).strip():
        return False
    raw = str(due_at).strip()
    normalized = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    try:
        tz = ZoneInfo(tz_name)
        due_dt = datetime.fromisoformat(normalized)
        if due_dt.tzinfo is None:
            due_dt = due_dt.replace(tzinfo=tz)
        due_dt = due_dt.astimezone(tz)
        ref_now = now.astimezone(tz) if now is not None else datetime.now(tz)
        return ref_now <= due_dt <= ref_now + timedelta(hours=within_hours)
    except ValueError:
        return False


def format_vietnamese_summary(
    core_requirement: str,
    due_at_kst: str,
    next_action: str,
) -> str:
    """Render deterministic Vietnamese structured summary lines."""
    core = core_requirement.strip() or "Không có thông tin chi tiết."
    action = next_action.strip() or "Kiểm tra lại thông báo trên LMS."
    return (
        f"- Yêu cầu cốt lõi: {core}\n"
        f"- Hạn chót: {due_at_kst}\n"
        f"- Việc cần làm tiếp theo: {action}"
    )


def _parse_gemini_json(response_text: str) -> dict[str, Any]:
    cleaned = _FENCE_RE.sub("", (response_text or "").strip()).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    return {
        "core_requirement": cleaned[:300] if cleaned else "Không có nội dung.",
        "next_action": "Xem chi tiết trực tiếp trên LMS.",
        "is_urgent": False,
    }


def build_genai_client(api_key: str | None = None) -> Any:
    """Create an official google-genai Client from GEMINI_API_KEY."""
    resolved_key = (api_key or get_gemini_api_key() or "").strip()
    if not resolved_key:
        raise GeminiAPIKeyMissingError(
            "GEMINI_API_KEY is not set in config/.env. "
            "Add GEMINI_API_KEY=... to config/.env to enable AI summarization and planning."
        )
    from google import genai

    return genai.Client(api_key=resolved_key)


class GeminiSummarizer:
    """Summarizes unsummarized LMS announcements and assignments into Vietnamese."""

    def __init__(
        self,
        settings: Settings,
        db: Database | None,
        client: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.db = db
        self._client = client
        self._sleep = sleep_fn

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = build_genai_client()
        return self._client

    def _invoke_summarizer(
        self,
        system_prompt: str,
        user_payload: dict[str, Any],
    ) -> dict[str, Any]:
        from google.genai import types

        client = self._get_client()
        max_retries = max(0, int(self.settings.ai.rate_limit_max_retries))
        base_backoff = float(self.settings.ai.rate_limit_base_backoff_seconds)

        for attempt in range(max_retries + 1):
            try:
                response = client.models.generate_content(
                    model=self.settings.ai.model,
                    contents=json.dumps(user_payload, ensure_ascii=False),
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        temperature=self.settings.ai.temperature,
                        response_mime_type="application/json",
                    ),
                )
                return _parse_gemini_json(getattr(response, "text", "") or "")
            except Exception as exc:
                if not is_rate_limit_error(exc):
                    raise
                if attempt >= max_retries:
                    raise RateLimitExhaustedError(
                        f"HTTP 429 rate limit persisted after {max_retries} retries: {exc}"
                    ) from exc
                delay = base_backoff * (2**attempt)
                logger.warning(
                    "Gemini rate limit (429) hit (attempt %d/%d); retrying in %.1fs...",
                    attempt + 1,
                    max_retries,
                    delay,
                )
                self._sleep(delay)

        raise RateLimitExhaustedError("HTTP 429 rate limit retries exhausted.")

    def summarize_all(self, dry_run: bool = False) -> SummarizerSummary:
        """Summarize unsummarized announcements and assignments idempotently and resumably."""
        summary = SummarizerSummary(dry_run=dry_run)
        if self.db is None:
            return summary

        run_id: int | None = None
        if not dry_run:
            self.db.initialize()
            run_id = self.db.start_sync_run("summarize")

        try:
            limit = self.settings.ai.max_summarize_per_run
            tz_name = self.settings.app.timezone
            announcements = self.db.get_unsummarized_announcements(
                limit=limit, active_courses_only=True
            )
            assignments = self.db.get_unsummarized_assignments(
                limit=limit, active_courses_only=True
            )

            if not announcements and not assignments:
                if not dry_run and run_id is not None:
                    self.db.finish_sync_run(run_id, "SUCCESS", "nothing_to_summarize")
                return summary

            if dry_run:
                for ann in announcements:
                    summary.planned_actions.append(
                        f"[SUMMARIZE] Announcement '{ann['title']}' ({ann['course_name'] or ann['course_id']})"
                    )
                for asg in assignments:
                    summary.planned_actions.append(
                        f"[SUMMARIZE] Assignment '{asg['title']}' ({asg['course_name'] or asg['course_id']})"
                    )
                return summary

            self._get_client()
            system_prompt = load_prompt("summarizer.md")
            request_delay = max(0.0, float(self.settings.ai.request_delay_seconds))
            has_called_api = False

            for ann in announcements:
                ann_id = str(ann["id"])
                title = str(ann["title"] or "")
                body_text = clean_raw_text(ann["raw_text"])
                payload = {
                    "type": "announcement",
                    "course": ann["course_name"] or ann["course_id"],
                    "title": title,
                    "posted_at": ann["posted_at"],
                    "due_at_kst": "Không có hạn chót",
                    "content": body_text,
                }
                if has_called_api and request_delay > 0:
                    self._sleep(request_delay)
                has_called_api = True
                try:
                    parsed = self._invoke_summarizer(system_prompt, payload)
                    formatted = format_vietnamese_summary(
                        core_requirement=str(parsed.get("core_requirement") or ""),
                        due_at_kst="Không có hạn chót",
                        next_action=str(parsed.get("next_action") or ""),
                    )
                    urgent_flag = bool(parsed.get("is_urgent")) or any(
                        kw in title for kw in _URGENT_TITLE_KEYWORDS
                    )
                    self.db.update_announcement_summary(ann_id, formatted, urgent_flag)
                    summary.announcements_summarized += 1
                except RateLimitExhaustedError as exc:
                    return self._handle_rate_limit_stop(summary, run_id, exc)
                except Exception as exc:
                    summary.failed += 1
                    summary.errors.append(f"announcement {ann_id}: {exc}")
                    logger.exception("Failed to summarize announcement %s: %s", ann_id, exc)

            for asg in assignments:
                aid = str(asg["id"])
                title = str(asg["title"] or "")
                due_kst = format_due_kst(asg["due_at"], tz_name)
                body_text = clean_raw_text(asg["description_raw"])
                payload = {
                    "type": "assignment",
                    "course": asg["course_name"] or asg["course_id"],
                    "title": title,
                    "due_at_kst": due_kst,
                    "submitted": bool(asg["submitted"]),
                    "content": body_text,
                }
                if has_called_api and request_delay > 0:
                    self._sleep(request_delay)
                has_called_api = True
                try:
                    parsed = self._invoke_summarizer(system_prompt, payload)
                    formatted = format_vietnamese_summary(
                        core_requirement=str(parsed.get("core_requirement") or title),
                        due_at_kst=due_kst,
                        next_action=str(parsed.get("next_action") or ""),
                    )
                    self.db.update_assignment_summary(aid, formatted)
                    summary.assignments_summarized += 1
                except RateLimitExhaustedError as exc:
                    return self._handle_rate_limit_stop(summary, run_id, exc)
                except Exception as exc:
                    summary.failed += 1
                    summary.errors.append(f"assignment {aid}: {exc}")
                    logger.exception("Failed to summarize assignment %s: %s", aid, exc)

            if run_id is not None:
                msg = (
                    f"announcements={summary.announcements_summarized}, "
                    f"assignments={summary.assignments_summarized}, "
                    f"failed={summary.failed}"
                )
                self.db.finish_sync_run(run_id, "SUCCESS", msg)

            logger.info(
                "Summarization completed: announcements=%d, assignments=%d, failed=%d",
                summary.announcements_summarized,
                summary.assignments_summarized,
                summary.failed,
            )
            return summary

        except Exception as exc:
            summary.status = "FAILED"
            summary.errors.append(str(exc))
            if not dry_run and run_id is not None:
                self.db.finish_sync_run(run_id, "FAILED", str(exc))
            raise

    def _handle_rate_limit_stop(
        self,
        summary: SummarizerSummary,
        run_id: int | None,
        exc: RateLimitExhaustedError,
    ) -> SummarizerSummary:
        summary.rate_limited = True
        summary.status = "RATE_LIMITED"
        summary.errors.append(str(exc))
        logger.warning(
            "Stopped batch summarization cleanly due to HTTP 429 rate limit (%s). "
            "Saved progress: announcements=%d, assignments=%d. Re-run '--only summarize' to resume.",
            exc,
            summary.announcements_summarized,
            summary.assignments_summarized,
        )
        if self.db is not None and run_id is not None:
            msg = (
                f"rate_limited; saved announcements={summary.announcements_summarized}, "
                f"assignments={summary.assignments_summarized}"
            )
            self.db.finish_sync_run(run_id, "RATE_LIMITED", msg)
        return summary
