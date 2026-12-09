"""Standalone proactive Telegram push notifier with SQLite idempotency."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

import requests

from src.config import Settings, get_telegram_allowed_chat_id, get_telegram_bot_token
from src.processors.summarizer import format_due_kst
from src.storage.db import Database

logger = logging.getLogger(__name__)

TELEGRAM_MAX_MESSAGE_LENGTH = 4096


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
) -> int:
    """Send text (auto-chunked) directly via Telegram Bot HTTP API."""
    token = (bot_token or get_telegram_bot_token() or "").strip()
    target_chat = (chat_id or get_telegram_allowed_chat_id() or "").strip()
    if not token or not target_chat:
        raise TelegramConfigMissingError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID must be set in config/.env."
        )

    chunks = split_telegram_message(text)
    if not chunks:
        return 0

    http = session or requests.Session()
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    sent = 0
    for chunk in chunks:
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

    def notify_pending(
        self,
        dry_run: bool = False,
        now: datetime | None = None,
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
            horizon_48h = now_kst + timedelta(hours=48)

            urgent_announcements = self.db.get_unnotified_urgent_announcements(
                active_courses_only=True
            )
            pending_assignments = self.db.get_unnotified_pending_assignments(
                active_courses_only=True
            )
            due_soon_assignments: list[tuple[object, str]] = []
            for row in pending_assignments:
                due_raw = str(row["due_at"] or "").strip()
                try:
                    norm = f"{due_raw[:-1]}+00:00" if due_raw.endswith("Z") else due_raw
                    due_dt = datetime.fromisoformat(norm)
                    if due_dt.tzinfo is None:
                        due_dt = due_dt.replace(tzinfo=tz)
                    due_dt = due_dt.astimezone(tz)
                    if now_kst <= due_dt <= horizon_48h:
                        due_soon_assignments.append((row, format_due_kst(due_raw, tz_name)))
                except ValueError:
                    continue

            unread_emails = self.db.get_unnotified_unread_emails(limit=20)

            if (
                not urgent_announcements
                and not due_soon_assignments
                and not unread_emails
            ):
                if not dry_run and run_id is not None:
                    self.db.finish_sync_run(run_id, "SUCCESS", "nothing_to_notify")
                return summary

            if not dry_run:
                self._ensure_configured()

            # 1. Urgent announcements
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

                summary.messages_sent += self.send_text(msg)
                self.db.mark_announcement_notified(ann_id, now_iso)
                summary.urgent_announcements_sent += 1

            # 2. Unsubmitted assignments due within 48h
            for row, due_kst in due_soon_assignments:
                aid = str(row["id"])  # type: ignore[index]
                course = str(row["course_name"] or row["course_id"])  # type: ignore[index]
                title = str(row["title"] or "")  # type: ignore[index]
                desc_sum = str(row["description_summary"] or "").strip()  # type: ignore[index]
                html_url = str(row["html_url"] or "").strip()  # type: ignore[index]
                msg = f"⏰ SẮP ĐẾN HẠN (<48h) — {course}\n{title}\nHạn chót: {due_kst}"
                if desc_sum:
                    msg += f"\n{desc_sum}"
                elif html_url:
                    msg += f"\nLink: {html_url}"

                if dry_run:
                    summary.due_soon_assignments_sent += 1
                    summary.planned_actions.append(f"[NOTIFY] Assignment due soon: {title}")
                    continue

                summary.messages_sent += self.send_text(msg)
                self.db.mark_assignment_notified(aid, now_iso)
                summary.due_soon_assignments_sent += 1

            # 3. New unread important emails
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

                summary.messages_sent += self.send_text(msg)
                self.db.mark_email_notified(eid, now_iso)
                summary.unread_emails_sent += 1

            if not dry_run and run_id is not None:
                status_msg = (
                    f"urgent_announcements={summary.urgent_announcements_sent}, "
                    f"due_soon={summary.due_soon_assignments_sent}, "
                    f"emails={summary.unread_emails_sent}"
                )
                self.db.finish_sync_run(run_id, "SUCCESS", status_msg)

            return summary

        except Exception as exc:
            summary.status = "FAILED"
            summary.errors.append(str(exc))
            if not dry_run and run_id is not None:
                self.db.finish_sync_run(run_id, "FAILED", str(exc))
            raise
