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


def test_notifier_excludes_overdue_and_stale_items_and_sends_urgent_deadlines_first(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    now_kst = datetime(2026, 12, 10, 12, 0, tzinfo=tz)
    sent_messages: list[str] = []

    def fake_send(msg: str) -> int:
        sent_messages.append(msg)
        return 1

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Cloud Computing", "2026-2", tmp_path / "Cloud")

        # Overdue assignment -> MUST NOT alert
        db.upsert_assignment(
            assignment_id="a_past",
            course_id="101",
            title="Overdue HW",
            due_at=(now_kst - timedelta(hours=3)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Due in 27h (còn 1d 3h)
        db.upsert_assignment(
            assignment_id="a_27h",
            course_id="101",
            title="HW Due 27h",
            due_at=(now_kst + timedelta(hours=27)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Due in 5h (còn 5h) -> MUST be sent BEFORE HW Due 27h and BEFORE announcements
        db.upsert_assignment(
            assignment_id="a_5h",
            course_id="101",
            title="HW Due 5h",
            due_at=(now_kst + timedelta(hours=5)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Stale urgent announcement (>7 days) -> MUST NOT alert
        db.upsert_announcement(
            announcement_id="ann_stale",
            course_id="101",
            title="Stale Urgent Notice",
            posted_at=(now_kst - timedelta(days=14)).isoformat(),
            raw_text="old",
        )
        db.update_announcement_summary("ann_stale", "- old", True)
        # Recent urgent announcement -> sent AFTER due-soon assignments
        db.upsert_announcement(
            announcement_id="ann_recent",
            course_id="101",
            title="Fresh Urgent Notice",
            posted_at=(now_kst - timedelta(hours=6)).isoformat(),
            raw_text="fresh",
        )
        db.update_announcement_summary("ann_recent", "- fresh", True)
        # Stale unread email (>7 days) -> MUST NOT alert
        db.upsert_email(
            email_id="mail_stale",
            sender="prof@ssu.ac.kr",
            subject="Old Email",
            received_at=(now_kst - timedelta(days=12)).isoformat(),
            snippet="old",
            is_unread=1,
            fetched_at=now_kst.isoformat(),
        )

        notifier = TelegramNotifier(settings=settings, db=db, send_fn=fake_send)
        summary = notifier.notify_pending(dry_run=False, now=now_kst)

        assert summary.due_soon_assignments_sent == 2
        assert summary.urgent_announcements_sent == 1
        assert summary.unread_emails_sent == 0
        assert len(sent_messages) == 3
        assert "HW Due 5h" in sent_messages[0] and "còn 5h" in sent_messages[0]
        assert "HW Due 27h" in sent_messages[1] and "còn 1d 3h" in sent_messages[1]
        assert "Fresh Urgent Notice" in sent_messages[2]
        assert all("Overdue HW" not in m for m in sent_messages)
        assert all("Stale Urgent Notice" not in m for m in sent_messages)
        assert all("Old Email" not in m for m in sent_messages)


def test_notify_system_alert_cooldown_and_run_sync_stage_isolation(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from scripts import run_sync
    from src.collectors.lms_auth import AuthExpiredError

    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    t0 = datetime(2026, 12, 10, 8, 0, tzinfo=tz)
    sent: list[str] = []

    def fake_send(text: str) -> int:
        sent.append(text)
        return 1

    with Database(settings.paths.database) as db:
        db.initialize()
        notifier = TelegramNotifier(settings=settings, db=db, send_fn=fake_send)
        assert notifier.notify_system_alert("lms_auth_expired", "Alert 1", cooldown_hours=12, now=t0) is True
        # Within 12h cooldown -> suppressed
        assert (
            notifier.notify_system_alert(
                "lms_auth_expired", "Alert 2", cooldown_hours=12, now=t0 + timedelta(hours=4)
            )
            is False
        )
        # After 12h cooldown -> allowed again
        assert (
            notifier.notify_system_alert(
                "lms_auth_expired", "Alert 3", cooldown_hours=12, now=t0 + timedelta(hours=13)
            )
            is True
        )
        assert sent == ["Alert 1", "Alert 3"]

    # End-to-end run_sync isolation: LMS fails with AUTH_EXPIRED -> Obsidian still runs,
    # Telegram system alert fires, and CLI exits with code 2.
    cfg_path = tmp_path / "settings.yaml"
    vault = tmp_path / "Vault"
    cfg_path.write_text(
        f"""
app:
  timezone: "Asia/Seoul"
  log_level: "INFO"
  log_file: '{tmp_path / "logs" / "app.log"}'
paths:
  obsidian_vault: '{vault}'
  database: '{tmp_path / "data" / "run_sync.db"}'
  google_credentials: '{tmp_path / "config" / "google_credentials.json"}'
  google_token: '{tmp_path / "config" / "google_token.json"}'
  sync_lock_file: '{tmp_path / "data" / "sync.lock"}'
lms:
  base_url: "https://canvas.ssu.ac.kr"
google:
  calendar_name: "LMS Deadlines"
""".strip(),
        encoding="utf-8",
    )

    alerts_pushed: list[str] = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_ID", "123456")
    monkeypatch.setattr(
        run_sync.LMSSyncer,
        "sync",
        lambda self, dry_run=False: (_ for _ in ()).throw(AuthExpiredError("AUTH_EXPIRED: token invalid")),
    )
    monkeypatch.setattr(
        run_sync.TelegramNotifier,
        "send_text",
        lambda self, text: (alerts_pushed.append(text), 1)[1],
    )

    exit_code = run_sync.main(["--only", "all", "--notify", "--config", str(cfg_path)])
    assert exit_code == 2
    assert (vault / "LMS_Dashboard.md").exists()
    assert any("AUTH_EXPIRED" in msg for msg in alerts_pushed)
    assert not (tmp_path / "data" / "sync.lock").exists()


def test_markdown_to_telegram_html_and_burst_digest_grouping(tmp_path: Path) -> None:
    from src.bot.notifier import markdown_to_telegram_html

    rendered = markdown_to_telegram_html(
        "## 🌅 Tổng quan (2026-12-10)\n"
        "- **Bài tập <48h>**: xem `run_sync.py` & [Canvas](https://canvas.ssu.ac.kr/1)"
    )
    assert "<b>🌅 Tổng quan (2026-12-10)</b>" in rendered
    assert "<b>Bài tập &lt;48h&gt;</b>" in rendered
    assert "<code>run_sync.py</code>" in rendered
    assert "&amp;" in rendered
    assert '<a href="https://canvas.ssu.ac.kr/1">Canvas</a>' in rendered

    # Burst of >= 4 unread items collapses into 1 digest message and marks all notified
    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    now_kst = datetime(2026, 12, 10, 12, 0, tzinfo=tz)
    sent: list[str] = []

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        for idx in range(1, 5):
            db.upsert_email(
                email_id=f"em_{idx}",
                sender="prof@ssu.ac.kr",
                subject=f"Notice #{idx}",
                received_at=(now_kst - timedelta(hours=idx)).isoformat(),
                snippet="Details",
                is_unread=1,
                fetched_at=now_kst.isoformat(),
            )

        notifier = TelegramNotifier(
            settings=settings, db=db, send_fn=lambda m: (sent.append(m), 1)[1]
        )
        res = notifier.notify_pending(dry_run=False, now=now_kst)
        assert res.messages_sent == 1
        assert res.unread_emails_sent == 4
        assert len(sent) == 1
        assert "TỔNG HỢP CẢNH BÁO MỚI (4 mục)" in sent[0]
        for idx in range(1, 5):
            assert db.get_email(f"em_{idx}")["notified_at"] is not None
