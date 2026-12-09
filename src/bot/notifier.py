"""Standalone proactive Telegram push notifier with SQLite idempotency."""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

import requests

from src.config import Settings, get_telegram_allowed_chat_id, get_telegram_bot_token
from src.processors.summarizer import format_due_kst
from src.storage.db import Database, format_remaining_time, parse_iso_in_tz

logger = logging.getLogger(__name__)

TELEGRAM_MAX_MESSAGE_LENGTH = 4096
DEFAULT_DIGEST_THRESHOLD = 4

_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_MD_BOLD_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$")


def markdown_to_telegram_html(text: str) -> str:
    """Convert common Markdown constructs (headings, **bold**, `code`, links) to safe Telegram HTML."""
    escaped = html.escape(text or "", quote=False)

    code_tokens: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(f"<code>{match.group(1)}</code>")
        return f"\x00CODE{idx}\x00"

    working = _INLINE_CODE_RE.sub(_stash_code, escaped)
    working = _MD_LINK_RE.sub(r'<a href="\2">\1</a>', working)
    working = _MD_BOLD_RE.sub(r"<b>\1</b>", working)

    out_lines: list[str] = []
    for line in working.splitlines():
        m = _MD_HEADING_RE.match(line.strip())
        if m:
            heading_inner = m.group(1).replace("<b>", "").replace("</b>", "")
            out_lines.append(f"<b>{heading_inner}</b>")
        else:
            out_lines.append(line)
    rendered = "\n".join(out_lines)

    for idx, token_html in enumerate(code_tokens):
        rendered = rendered.replace(f"\x00CODE{idx}\x00", token_html)

    return rendered


class TelegramConfigMissingError(Exception):
    """Raised when TELEGRAM_BOT_TOKEN or TELEGRAM_ALLOWED_CHAT_ID is missing."""


@dataclass
class NotificationSummary:
    """Structured summary of proactive Telegram notifications sent."""

    status: str = "SUCCESS"
    dry_run: bool = False
    urgent_announcements_sent: int = 0
    due_soon_assignments_sent: int = 0
    unread_emails_sent: int = 0
    messages_sent: int = 0
    planned_actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def split_telegram_message(
    text: str,
    max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH,
) -> list[str]:
    """Split a long message into <= max_length chunks along paragraph/line boundaries."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_length:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned

    while len(remaining) > max_length:
        window = remaining[:max_length]
        split_at = window.rfind("\n\n")
        if split_at < max_length // 3:
            split_at = window.rfind("\n")
        if split_at < max_length // 3:
            split_at = window.rfind(" ")
        if split_at < max_length // 3:
            split_at = max_length

        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


def send_telegram_message(
    text: str,
    *,
    bot_token: str | None = None,
    chat_id: str | None = None,
    session: requests.Session | None = None,
    timeout: int = 20,
    parse_mode: str | None = "HTML",
) -> int:
    """Send text (auto-chunked, Markdown->HTML formatted with plain-text fallback) via Telegram Bot API."""
    token = (bot_token or get_telegram_bot_token() or "").strip()
    target_chat = (chat_id or get_telegram_allowed_chat_id() or "").strip()
    if not token or not target_chat:
        raise TelegramConfigMissingError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID must be set in config/.env."
        )

    chunk_budget = 3800 if parse_mode == "HTML" else TELEGRAM_MAX_MESSAGE_LENGTH
    chunks = split_telegram_message(text, max_length=chunk_budget)
    if not chunks:
        return 0

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    sent = 0
    owns_session = session is None
    http = session or requests.Session()
    try:
        for chunk in chunks:
            payload: dict[str, object] = {
                "chat_id": target_chat,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if parse_mode == "HTML":
                html_chunk = markdown_to_telegram_html(chunk)
                if len(html_chunk) <= TELEGRAM_MAX_MESSAGE_LENGTH:
                    payload["text"] = html_chunk
                    payload["parse_mode"] = "HTML"

            resp = http.post(url, json=payload, timeout=timeout)
            if resp.status_code == 400 and "parse_mode" in payload:
                logger.warning("Telegram rejected HTML parse_mode; falling back to plain text.")
                resp = http.post(
                    url,
                    json={
                        "chat_id": target_chat,
                        "text": chunk,
                        "disable_web_page_preview": True,
                    },
                    timeout=timeout,
                )
            resp.raise_for_status()
            sent += 1
    finally:
        if owns_session:
            http.close()
    return sent


class TelegramNotifier:
    """Sends idempotent proactive Telegram alerts for urgent LMS/Gmail updates."""

    def __init__(
        self,
        settings: Settings,
        db: Database | None,
        send_fn: Callable[[str], int] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self._send_fn = send_fn

    def send_text(self, text: str) -> int:
        """Send an arbitrary message to TELEGRAM_ALLOWED_CHAT_ID."""
        if self._send_fn is not None:
            return self._send_fn(text)
        return send_telegram_message(text)

    def _ensure_configured(self) -> None:
        if self._send_fn is not None:
            return
        if not get_telegram_bot_token() or not get_telegram_allowed_chat_id():
            raise TelegramConfigMissingError(
                "TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID must be set in config/.env."
            )

    def notify_system_alert(
        self,
        alert_key: str,
        message: str,
        *,
        cooldown_hours: int = 12,
        now: datetime | None = None,
        dry_run: bool = False,
    ) -> bool:
        """Send a rate-limited operational alert (e.g. AUTH_EXPIRED) to Telegram."""
        tz_name = self.settings.app.timezone
        tz = ZoneInfo(tz_name)
        now_kst = now.astimezone(tz) if now is not None else datetime.now(tz)
        source = f"alert:{alert_key.strip()}"

        if self.db is not None:
            if not dry_run:
                self.db.initialize()
            last_alert = self.db.get_last_successful_sync_run(source)
            if last_alert is not None:
                last_ts = parse_iso_in_tz(
                    last_alert["finished_at"] or last_alert["started_at"], tz_name
                )
                if last_ts is not None and (now_kst - last_ts) < timedelta(hours=cooldown_hours):
                    logger.info(
                        "Skipping system alert '%s' (within %dh cooldown).",
                        alert_key,
                        cooldown_hours,
                    )
                    return False

        if dry_run:
            return True

        try:
            self._ensure_configured()
            self.send_text(message)
        except TelegramConfigMissingError as exc:
            logger.warning("Cannot send system alert '%s' to Telegram: %s", alert_key, exc)
            return False
        except Exception as exc:
            logger.warning("Failed to send system alert '%s' to Telegram: %s", alert_key, exc)
            return False

        if self.db is not None:
            now_iso = now_kst.isoformat()
            run_id = self.db.start_sync_run(source, started_at=now_iso)
            self.db.finish_sync_run(run_id, "SUCCESS", message[:200], finished_at=now_iso)
        return True

    def notify_pending(
        self,
        dry_run: bool = False,
        now: datetime | None = None,
        digest_threshold: int = DEFAULT_DIGEST_THRESHOLD,
    ) -> NotificationSummary:
        """Push alerts for unnotified urgent announcements, <48h assignments, and unread emails."""
        summary = NotificationSummary(dry_run=dry_run)
        if self.db is None:
            return summary

        run_id: int | None = None
        if not dry_run:
            self.db.initialize()
            run_id = self.db.start_sync_run("notify")

        try:
            tz_name = self.settings.app.timezone
            tz = ZoneInfo(tz_name)
            now_kst = now.astimezone(tz) if now is not None else datetime.now(tz)
            now_iso = now_kst.isoformat()
            urgent_hours = self.settings.lms.urgent_within_hours
            recent_days = self.settings.lms.recent_items_days
            horizon_urgent = now_kst + timedelta(hours=urgent_hours)

            urgent_announcements = self.db.get_unnotified_urgent_announcements(
                active_courses_only=True,
                max_age_days=recent_days,
                now=now_kst,
                tz_name=tz_name,
            )
            pending_assignments = self.db.get_unnotified_pending_assignments(
                active_courses_only=True,
                now=now_kst,
                tz_name=tz_name,
                show_overdue=False,
            )
            due_soon_assignments: list[tuple[datetime, object, str, str]] = []
            for row in pending_assignments:
                due_raw = str(row["due_at"] or "").strip()
                due_dt = parse_iso_in_tz(due_raw, tz_name)
                if due_dt is None:
                    continue
                if now_kst <= due_dt <= horizon_urgent:
                    due_soon_assignments.append(
                        (
                            due_dt,
                            row,
                            format_due_kst(due_raw, tz_name),
                            format_remaining_time(due_dt, now_kst),
                        )
                    )
            due_soon_assignments.sort(key=lambda item: item[0])

            unread_emails = self.db.get_unnotified_unread_emails(
                limit=20,
                max_age_days=recent_days,
                now=now_kst,
                tz_name=tz_name,
            )

            total_pending = (
                len(due_soon_assignments) + len(urgent_announcements) + len(unread_emails)
            )
            if total_pending == 0:
                if not dry_run and run_id is not None:
                    self.db.finish_sync_run(run_id, "SUCCESS", "nothing_to_notify")
                return summary

            if not dry_run:
                self._ensure_configured()

            # Group bursts (>= digest_threshold items) into a single clean digest message.
            if digest_threshold > 0 and total_pending >= digest_threshold:
                digest_lines = [f"🔔 **TỔNG HỢP CẢNH BÁO MỚI ({total_pending} mục)**", ""]
                if due_soon_assignments:
                    digest_lines.append(f"🔥 **SẮP ĐẾN HẠN (<{urgent_hours}h):**")
                    for _, row, due_kst, rem_label in due_soon_assignments:
                        course = str(row["course_name"] or row["course_id"])  # type: ignore[index]
                        title = str(row["title"] or "")  # type: ignore[index]
                        digest_lines.append(f"• [{course}] {title} — {due_kst} ({rem_label})")
                    digest_lines.append("")

                if urgent_announcements:
                    digest_lines.append("🚨 **THÔNG BÁO KHẨN:**")
                    for row in urgent_announcements:
                        course = str(row["course_name"] or row["course_id"])
                        title = str(row["title"] or "")
                        digest_lines.append(f"• [{course}] {title}")
                    digest_lines.append("")

                if unread_emails:
                    digest_lines.append("📧 **EMAIL CHƯA ĐỌC:**")
                    for row in unread_emails:
                        sender = str(row["sender"] or "Unknown sender")
                        subject = str(row["subject"] or "(No subject)")
                        digest_lines.append(f"• {subject} — {sender}")

                digest_text = "\n".join(digest_lines).strip()
                if dry_run:
                    summary.due_soon_assignments_sent = len(due_soon_assignments)
                    summary.urgent_announcements_sent = len(urgent_announcements)
                    summary.unread_emails_sent = len(unread_emails)
                    summary.planned_actions.append(
                        f"[NOTIFY] Digest ({total_pending} items)"
                    )
                else:
                    summary.messages_sent += self.send_text(digest_text)
                    for _, row, _, _ in due_soon_assignments:
                        self.db.mark_assignment_notified(str(row["id"]), now_iso)  # type: ignore[index]
                        summary.due_soon_assignments_sent += 1
                    for row in urgent_announcements:
                        self.db.mark_announcement_notified(str(row["id"]), now_iso)
                        summary.urgent_announcements_sent += 1
                    for row in unread_emails:
                        self.db.mark_email_notified(str(row["id"]), now_iso)
                        summary.unread_emails_sent += 1
            else:
                # 1. Unsubmitted assignments due within urgent_within_hours (sorted due_at ASC)
                for _, row, due_kst, rem_label in due_soon_assignments:
                    aid = str(row["id"])  # type: ignore[index]
                    course = str(row["course_name"] or row["course_id"])  # type: ignore[index]
                    title = str(row["title"] or "")  # type: ignore[index]
                    desc_sum = str(row["description_summary"] or "").strip()  # type: ignore[index]
                    html_url = str(row["html_url"] or "").strip()  # type: ignore[index]
                    msg = (
                        f"🔥 SẮP ĐẾN HẠN (<{urgent_hours}h, {rem_label}) — {course}\n"
                        f"{title}\nHạn chót: {due_kst}"
                    )
                    if desc_sum:
                        msg += f"\n{desc_sum}"
                    elif html_url:
                        msg += f"\nLink: {html_url}"

                    if dry_run:
                        summary.due_soon_assignments_sent += 1
                        summary.planned_actions.append(f"[NOTIFY] Assignment due soon: {title}")
                        continue

                    try:
                        summary.messages_sent += self.send_text(msg)
                        self.db.mark_assignment_notified(aid, now_iso)
                        summary.due_soon_assignments_sent += 1
                    except Exception as exc:
                        summary.errors.append(f"assignment {aid}: {exc}")
                        logger.exception("Failed to send Telegram alert for assignment %s: %s", aid, exc)

                # 2. Recent urgent announcements (newest first)
                for row in urgent_announcements:
                    ann_id = str(row["id"])
                    course = str(row["course_name"] or row["course_id"])
                    title = str(row["title"] or "")
                    ai_sum = str(row["ai_summary"] or "").strip()
                    msg = f"🚨 THÔNG BÁO KHẨN — {course}\n{title}"
                    if ai_sum:
                        msg += f"\n{ai_sum}"

                    if dry_run:
                        summary.urgent_announcements_sent += 1
                        summary.planned_actions.append(f"[NOTIFY] Urgent announcement: {title}")
                        continue

                    try:
                        summary.messages_sent += self.send_text(msg)
                        self.db.mark_announcement_notified(ann_id, now_iso)
                        summary.urgent_announcements_sent += 1
                    except Exception as exc:
                        summary.errors.append(f"announcement {ann_id}: {exc}")
                        logger.exception(
                            "Failed to send Telegram alert for announcement %s: %s", ann_id, exc
                        )

                # 3. Recent unread important emails (newest first)
                for row in unread_emails:
                    eid = str(row["id"])
                    sender = str(row["sender"] or "Unknown sender")
                    subject = str(row["subject"] or "(No subject)")
                    snippet = str(row["snippet"] or "").strip()
                    msg = f"📧 EMAIL MỚI — {sender}\n{subject}"
                    if snippet:
                        msg += f"\n{snippet[:300]}"

                    if dry_run:
                        summary.unread_emails_sent += 1
                        summary.planned_actions.append(f"[NOTIFY] Unread email: {subject}")
                        continue

                    try:
                        summary.messages_sent += self.send_text(msg)
                        self.db.mark_email_notified(eid, now_iso)
                        summary.unread_emails_sent += 1
                    except Exception as exc:
                        summary.errors.append(f"email {eid}: {exc}")
                        logger.exception("Failed to send Telegram alert for email %s: %s", eid, exc)

            if summary.errors:
                summary.status = (
                    "PARTIAL_SUCCESS" if summary.messages_sent > 0 else "FAILED"
                )

            if not dry_run and run_id is not None:
                status_msg = (
                    f"urgent_announcements={summary.urgent_announcements_sent}, "
                    f"due_soon={summary.due_soon_assignments_sent}, "
                    f"emails={summary.unread_emails_sent}, "
                    f"errors={len(summary.errors)}"
                )
                self.db.finish_sync_run(run_id, summary.status, status_msg)

            return summary

        except Exception as exc:
            summary.status = "FAILED"
            summary.errors.append(str(exc))
            if not dry_run and run_id is not None:
                self.db.finish_sync_run(run_id, "FAILED", str(exc))
            raise
