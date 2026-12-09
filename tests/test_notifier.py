"""Unit tests for proactive Telegram alerts and message chunking."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from src.bot.notifier import TelegramNotifier, split_telegram_message
from src.config import (
    AISettings,
    AppSettings,
    GoogleSettings,
    LMSSettings,
    PathsSettings,
    Settings,
    SyncSettings,
)
from src.storage.db import Database


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        app=AppSettings(
            timezone="Asia/Seoul",
            log_level="INFO",
            log_file=tmp_path / "logs" / "app.log",
            log_max_bytes=1024 * 1024,
            log_backup_count=2,
        ),
        paths=PathsSettings(
            obsidian_vault=tmp_path / "SecondBrain",
            obsidian_areas_dir="02-Areas",
            obsidian_dashboard_file="LMS_Dashboard.md",
            database=tmp_path / "data" / "state.db",
            extracted_text_dir=tmp_path / "data" / "extracted_text",
            bot_lock_file=tmp_path / "data" / "bot.lock",
        ),
        lms=LMSSettings(
            base_url="https://canvas.ssu.ac.kr",
            request_timeout_seconds=10,
            per_page=100,
            announcements_lookback_days=180,
            download_materials=True,
            max_file_size_mb=50,
            allowed_extensions=(".pdf",),
        ),
        google=GoogleSettings(),
        sync=SyncSettings(),
        ai=AISettings(),
    )


def test_split_telegram_message_respects_4096_limit() -> None:
    long_text = ("Line of text\n" * 600).strip()
    chunks = split_telegram_message(long_text, max_length=4096)
    assert len(chunks) >= 2
    assert all(len(c) <= 4096 for c in chunks)
    assert "".join(c.replace("\n", "") for c in chunks) == long_text.replace("\n", "")


def test_notifier_pushes_alerts_once_and_is_idempotent(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    now_kst = datetime(2026, 12, 9, 12, 0, tzinfo=tz)
    sent_messages: list[str] = []

    def fake_send(msg: str) -> int:
        sent_messages.append(msg)
        return 1

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Cloud Computing", "2026-2", tmp_path / "Cloud")

        # 1. Urgent unnotified announcement (should notify)
        db.upsert_announcement(
            announcement_id="ann_urgent",
            course_id="101",
            title="[휴강] 내일 수업 휴강",
            posted_at=now_kst.isoformat(),
            raw_text="휴강",
        )
        db.update_announcement_summary("ann_urgent", "- Yêu cầu cốt lõi: Nghỉ học ngày mai", True)

        # 2. Assignment due in 24h (should notify)
        db.upsert_assignment(
            assignment_id="asg_soon",
            course_id="101",
            title="Lab 5",
            due_at=(now_kst + timedelta(hours=24)).isoformat(),
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/5",
            description_raw="Build Docker image",
            last_updated=now_kst.isoformat(),
        )
        # Assignment due in 5 days (>48h -> should NOT notify)
        db.upsert_assignment(
            assignment_id="asg_later",
            course_id="101",
            title="Final Report",
            due_at=(now_kst + timedelta(days=5)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )

        # 3. Unread email (should notify)
        db.upsert_email(
            email_id="mail_1",
            sender="prof@ssu.ac.kr",
            subject="[공지] 기말고사 일정",
            received_at=now_kst.isoformat(),
            snippet="Room 101",
            is_unread=1,
            fetched_at=now_kst.isoformat(),
        )

        notifier = TelegramNotifier(settings=settings, db=db, send_fn=fake_send)

        # Run 1: sends 3 alerts and sets notified_at on each
        s1 = notifier.notify_pending(dry_run=False, now=now_kst)
        assert s1.urgent_announcements_sent == 1
        assert s1.due_soon_assignments_sent == 1
        assert s1.unread_emails_sent == 1
        assert s1.messages_sent == 3
        assert len(sent_messages) == 3
        assert db.get_announcement("ann_urgent")["notified_at"] is not None
        assert db.get_assignment("asg_soon")["notified_at"] is not None
        assert db.get_assignment("asg_later")["notified_at"] is None
        assert db.get_email("mail_1")["notified_at"] is not None

        # Run 2: completely idempotent — zero duplicate alerts
        s2 = notifier.notify_pending(dry_run=False, now=now_kst)
        assert s2.messages_sent == 0
        assert s2.urgent_announcements_sent == 0
        assert s2.due_soon_assignments_sent == 0
        assert s2.unread_emails_sent == 0
        assert len(sent_messages) == 3
