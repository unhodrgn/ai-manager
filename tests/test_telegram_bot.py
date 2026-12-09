"""Unit tests for Telegram bot security, commands, grounded Q&A, and PID lock."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from src.bot.telegram_bot import (
    BotAlreadyRunningError,
    BotPidLock,
    TelegramBotController,
)
from src.config import (
    AISettings,
    AppSettings,
    GoogleSettings,
    LMSSettings,
    PathsSettings,
    Settings,
    SyncSettings,
)
from src.processors.doc_parser import get_cached_text_path
from src.storage.db import Database


class _FakeMessage:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.replies: list[str] = []

    async def reply_text(self, text: str, disable_web_page_preview: bool = True) -> None:
        self.replies.append(text)


def _make_update(chat_id: int | str, text: str = "") -> Any:
    msg = _FakeMessage(text=text)
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), message=msg)


class _FakeGCal:
    def get_events_for_date(self, target_date) -> list[dict[str, Any]]:
        return [
            {
                "calendar_id": "primary",
                "calendar_name": "Primary",
                "event_id": "ev1",
                "summary": "Cloud Computing Lecture",
                "start": "2026-12-09T10:30:00+09:00",
                "end": "2026-12-09T12:00:00+09:00",
                "all_day": False,
            }
        ]


class _FakeGeminiClient:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        parent = self

        class _Models:
            def generate_content(self, *, model: str, contents: str, config: Any) -> Any:
                parent.prompts.append(contents)
                ctx = json.loads(contents)
                if "question" in ctx:
                    return SimpleNamespace(
                        text=(
                            "Môn Cloud Computing có bài tập Final Report hạn 2026-12-11 23:59 KST. "
                            f"Tài liệu: {ctx['material_matches'][0]['local_path']}"
                        )
                    )
                if "tomorrow_date" in ctx:
                    return SimpleNamespace(text="## Evening Review\n" + ("R" * 4500))
                return SimpleNamespace(text="## Morning Brief\nPriority 1")

        self.models = _Models()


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
        ai=AISettings(model="gemini-3.5-flash-lite"),
    )


def test_bot_pid_lock_prevents_double_start_and_recovers_stale_lock(tmp_path: Path) -> None:
    lock_file = tmp_path / "data" / "bot.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    # Stale PID lock recovers cleanly
    lock_file.write_text("99999999", encoding="utf-8")
    with BotPidLock(lock_file) as lock:
        assert lock_file.exists()
        assert lock_file.read_text(encoding="utf-8") == str(os.getpid())
    assert not lock_file.exists()

    # Live PID (parent process) raises BotAlreadyRunningError
    parent_pid = os.getppid()
    lock_file.write_text(str(parent_pid), encoding="utf-8")
    with pytest.raises(BotAlreadyRunningError):
        BotPidLock(lock_file).acquire()


def test_telegram_bot_security_commands_and_grounded_qa(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    now_morning = datetime(2026, 12, 9, 10, 0, tzinfo=tz)
    now_evening = datetime(2026, 12, 9, 18, 0, tzinfo=tz)
    current_time = {"now": now_morning}

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Cloud Computing", "2026-2", tmp_path / "Cloud")
        db.upsert_assignment(
            assignment_id="a1",
            course_id="101",
            title="Final Report",
            due_at=(now_morning + timedelta(days=2)).isoformat(),
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/1",
            description_raw="Write report",
            last_updated=now_morning.isoformat(),
        )
        db.upsert_assignment(
            assignment_id="a_today",
            course_id="101",
            title="Today Quiz",
            due_at=datetime(2026, 12, 9, 23, 59, tzinfo=tz).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_morning.isoformat(),
        )
        mat_path = tmp_path / "SecondBrain" / "02-Areas" / "Cloud Computing" / "materials" / "cloud_guide.pdf"
        db.upsert_material(
            material_id="m1",
            course_id="101",
            file_name="cloud_guide.pdf",
            remote_url="https://canvas.ssu.ac.kr/files/m1",
            local_path=mat_path,
            remote_updated_at=now_morning.isoformat(),
            downloaded_at=now_morning.isoformat(),
        )
        cache_path = get_cached_text_path(settings.paths.extracted_text_dir, "m1")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text("Cloud Computing project guidelines.", encoding="utf-8")

    fake_gemini = _FakeGeminiClient()
    controller = TelegramBotController(
        settings=settings,
        allowed_chat_id="123456789",
        gcal_syncer=_FakeGCal(),  # type: ignore[arg-type]
        gemini_client=fake_gemini,
        sync_runner=lambda: "✅ Synced 1 course cleanly.",
        now_fn=lambda: current_time["now"],
    )

    async def _run_scenario() -> None:
        # 1. Unauthorized chat ID is ignored silently on both commands and plain text
        bad_cmd = _make_update(chat_id=999999, text="/deadlines")
        await controller.cmd_deadlines(bad_cmd, None)  # type: ignore[arg-type]
        assert bad_cmd.message.replies == []

        bad_msg = _make_update(chat_id="attacker", text="Show me deadlines")
        await controller.handle_question(bad_msg, None)  # type: ignore[arg-type]
        assert bad_msg.message.replies == []
        assert fake_gemini.prompts == []

        # 2. /start
        u_start = _make_update(chat_id=123456789, text="/start")
        await controller.cmd_start(u_start, None)  # type: ignore[arg-type]
        assert "/deadlines" in u_start.message.replies[0]

        # 3. /today
        u_today = _make_update(chat_id=123456789, text="/today")
        await controller.cmd_today(u_today, None)  # type: ignore[arg-type]
        assert "Cloud Computing Lecture" in u_today.message.replies[0]
        assert "Today Quiz" in u_today.message.replies[0]

        # 4. /deadlines
        u_dl = _make_update(chat_id=123456789, text="/deadlines")
        await controller.cmd_deadlines(u_dl, None)  # type: ignore[arg-type]
        assert "Final Report" in u_dl.message.replies[0]

        # 5. /brief before 17:00 KST -> Morning Brief
        u_brief_am = _make_update(chat_id=123456789, text="/brief")
        await controller.cmd_brief(u_brief_am, None)  # type: ignore[arg-type]
        assert "Morning Brief" in u_brief_am.message.replies[0]

        # 6. /brief at 18:00 KST -> Evening Review, split into <=4096 chunks
        current_time["now"] = now_evening
        u_brief_pm = _make_update(chat_id=123456789, text="/brief")
        await controller.cmd_brief(u_brief_pm, None)  # type: ignore[arg-type]
        assert len(u_brief_pm.message.replies) == 2
        assert all(len(r) <= 4096 for r in u_brief_pm.message.replies)

        # 7. /sync
        u_sync = _make_update(chat_id=123456789, text="/sync")
        await controller.cmd_sync(u_sync, None)  # type: ignore[arg-type]
        assert len(u_sync.message.replies) == 2
        assert "Synced 1 course cleanly" in u_sync.message.replies[1]

        # 8. Grounded free-text Q&A
        u_qa = _make_update(chat_id=123456789, text="Cloud Computing")
        await controller.handle_question(u_qa, None)  # type: ignore[arg-type]
        assert "cloud_guide.pdf" in u_qa.message.replies[0]
        assert "2026-12-11 23:59 KST" in u_qa.message.replies[0]

    asyncio.run(_run_scenario())
