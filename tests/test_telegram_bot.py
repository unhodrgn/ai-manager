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
    build_application,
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
            sync_lock_file=tmp_path / "data" / "sync.lock",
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
    with BotPidLock(lock_file):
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


def test_telegram_bot_excludes_overdue_and_ended_events_and_orders_urgent_first(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    now_kst = datetime(2026, 12, 10, 12, 0, tzinfo=tz)

    class _MixedScheduleGCal:
        def get_events_for_date(self, target_date) -> list[dict[str, Any]]:
            return [
                {
                    "calendar_id": "primary",
                    "calendar_name": "Primary",
                    "event_id": "ended",
                    "summary": "Ended Morning Lecture",
                    "start": "2026-12-10T09:00:00+09:00",
                    "end": "2026-12-10T10:30:00+09:00",
                    "all_day": False,
                },
                {
                    "calendar_id": "primary",
                    "calendar_name": "Primary",
                    "event_id": "upcoming",
                    "summary": "Afternoon Seminar",
                    "start": "2026-12-10T15:00:00+09:00",
                    "end": "2026-12-10T16:30:00+09:00",
                    "all_day": False,
                },
                {
                    "calendar_id": "primary",
                    "calendar_name": "Primary",
                    "event_id": "ongoing",
                    "summary": "Ongoing Lab Session",
                    "start": "2026-12-10T11:30:00+09:00",
                    "end": "2026-12-10T13:00:00+09:00",
                    "all_day": False,
                },
            ]

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Cloud Computing", "2026-2", tmp_path / "Cloud")
        # Overdue -> MUST be excluded
        db.upsert_assignment(
            assignment_id="a_past",
            course_id="101",
            title="Past Overdue Assignment",
            due_at=(now_kst - timedelta(hours=2)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Submitted upcoming -> MUST be excluded
        db.upsert_assignment(
            assignment_id="a_done",
            course_id="101",
            title="Already Submitted HW",
            due_at=(now_kst + timedelta(hours=4)).isoformat(),
            submitted=1,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Urgent +27h (còn 1d 3h)
        db.upsert_assignment(
            assignment_id="a_u2",
            course_id="101",
            title="Urgent Task B",
            due_at=(now_kst + timedelta(hours=27)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Urgent +5h (còn 5h) — must appear BEFORE Urgent Task B
        db.upsert_assignment(
            assignment_id="a_u1",
            course_id="101",
            title="Urgent Task A",
            due_at=(now_kst + timedelta(hours=5)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Future >48h (+4 days)
        db.upsert_assignment(
            assignment_id="a_future",
            course_id="101",
            title="Future Project",
            due_at=(now_kst + timedelta(days=4)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        # Stale vs recent urgent announcements
        db.upsert_announcement(
            announcement_id="ann_stale",
            course_id="101",
            title="Old Month Announcement",
            posted_at=(now_kst - timedelta(days=20)).isoformat(),
            raw_text="old",
        )
        db.update_announcement_summary("ann_stale", "- old", True)
        db.upsert_announcement(
            announcement_id="ann_fresh",
            course_id="101",
            title="Recent Urgent Notice",
            posted_at=(now_kst - timedelta(days=1)).isoformat(),
            raw_text="fresh",
        )
        db.update_announcement_summary("ann_fresh", "- fresh", True)

    fake_gemini = _FakeGeminiClient()
    controller = TelegramBotController(
        settings=settings,
        allowed_chat_id="123456789",
        gcal_syncer=_MixedScheduleGCal(),  # type: ignore[arg-type]
        gemini_client=fake_gemini,
        now_fn=lambda: now_kst,
    )

    today_text = controller._build_today_text()
    assert "Past Overdue Assignment" not in today_text
    assert "Already Submitted HW" not in today_text
    assert "Ended Morning Lecture" not in today_text
    assert "Old Month Announcement" not in today_text
    assert "Ongoing Lab Session" in today_text
    assert "Afternoon Seminar" in today_text
    assert today_text.index("Ongoing Lab Session") < today_text.index("Afternoon Seminar")
    assert "còn 5h" in today_text
    assert "còn 1d 3h" in today_text
    assert "Recent Urgent Notice" in today_text
    assert (
        today_text.index("Urgent Task A")
        < today_text.index("Urgent Task B")
        < today_text.index("Ongoing Lab Session")
        < today_text.index("Future Project")
    )

    deadlines_text = controller._build_deadlines_text()
    assert "Past Overdue Assignment" not in deadlines_text
    assert "Already Submitted HW" not in deadlines_text
    assert (
        deadlines_text.index("Urgent Task A")
        < deadlines_text.index("Urgent Task B")
        < deadlines_text.index("Future Project")
    )
    assert "còn 5h" in deadlines_text
    assert "còn 1d 3h" in deadlines_text


def test_build_application_registers_voice_audio_handler_and_silences_httpx(
    tmp_path: Path,
) -> None:
    import logging

    from telegram import Audio, Chat, Message, Update, Voice
    from telegram.ext import MessageHandler

    logging.getLogger("httpx").setLevel(logging.INFO)
    settings = _make_settings(tmp_path)
    app = build_application(
        settings,
        bot_token="123456:TEST_BOT_TOKEN_NOT_REAL",
        allowed_chat_id="123456789",
    )

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
    handlers = app.handlers[0]
    voice_handlers = [
        h
        for h in handlers
        if isinstance(h, MessageHandler) and getattr(h.callback, "__name__", "") == "handle_voice"
    ]
    assert len(voice_handlers) == 1
    voice_handler = voice_handlers[0]

    chat = Chat(id=123456789, type="private")
    now_dt = datetime(2026, 12, 10, 12, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    voice_update = Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=now_dt,
            chat=chat,
            voice=Voice(file_id="v1", file_unique_id="vu1", duration=5),
        ),
    )
    audio_update = Update(
        update_id=2,
        message=Message(
            message_id=2,
            date=now_dt,
            chat=chat,
            audio=Audio(file_id="a1", file_unique_id="au1", duration=10),
        ),
    )
    text_update = Update(
        update_id=3,
        message=Message(message_id=3, date=now_dt, chat=chat, text="hello"),
    )

    assert voice_handler.check_update(voice_update)
    assert voice_handler.check_update(audio_update)
    assert not voice_handler.check_update(text_update)


def test_telegram_bot_voice_and_audio_handling_and_error_reporting(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    now_kst = datetime(2026, 12, 10, 12, 0, tzinfo=tz)

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Cloud Computing", "2026-2", tmp_path / "Cloud")
        db.upsert_assignment(
            assignment_id="a_past",
            course_id="101",
            title="Past Overdue HW",
            due_at=(now_kst - timedelta(days=2)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )
        db.upsert_assignment(
            assignment_id="a_urgent",
            course_id="101",
            title="Urgent Voice Check HW",
            due_at=(now_kst + timedelta(hours=5)).isoformat(),
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated=now_kst.isoformat(),
        )

    class _FakeTGFile:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        async def download_as_bytearray(self) -> bytearray:
            return bytearray(self._payload)

    class _FakeMedia:
        def __init__(
            self,
            *,
            file_id: str = "file_1",
            mime_type: str | None = None,
            duration: int = 12,
            file_size: int = 1024,
            payload: bytes = b"OggS-voice-bytes",
            fail_get_file: bool = False,
        ) -> None:
            self.file_id = file_id
            self.mime_type = mime_type
            self.duration = duration
            self.file_size = file_size
            self._payload = payload
            self._fail_get_file = fail_get_file
            self.get_file_calls = 0

        async def get_file(self) -> _FakeTGFile:
            self.get_file_calls += 1
            if self._fail_get_file:
                raise RuntimeError("Telegram getFile timeout")
            return _FakeTGFile(self._payload)

    class _VoiceGeminiClient:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            parent = self

            class _Models:
                def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
                    parent.calls.append({"model": model, "contents": contents})
                    return SimpleNamespace(text="Bạn có bài Urgent Voice Check HW (còn 5h).")

            self.models = _Models()

    fake_gemini = _VoiceGeminiClient()
    controller = TelegramBotController(
        settings=settings,
        allowed_chat_id="123456789",
        gcal_syncer=_FakeGCal(),  # type: ignore[arg-type]
        gemini_client=fake_gemini,
        now_fn=lambda: now_kst,
    )

    def _make_media_update(
        chat_id: int | str,
        *,
        voice: Any = None,
        audio: Any = None,
        caption: str | None = None,
    ) -> Any:
        msg = _FakeMessage()
        msg.voice = voice  # type: ignore[attr-defined]
        msg.audio = audio  # type: ignore[attr-defined]
        msg.caption = caption  # type: ignore[attr-defined]
        return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), message=msg)

    async def _run() -> None:
        # 1. Unauthorized voice message is ignored (no get_file, no Gemini call)
        unauth_media = _FakeMedia()
        u_bad = _make_media_update(999999, voice=unauth_media)
        await controller.handle_voice(u_bad, None)  # type: ignore[arg-type]
        assert unauth_media.get_file_calls == 0
        assert u_bad.message.replies == []
        assert fake_gemini.calls == []

        # 2. Authorized voice note (mime_type=None -> defaults to audio/ogg)
        voice_media = _FakeMedia(file_id="v_123", mime_type=None, payload=b"OggS-test")
        u_voice = _make_media_update(123456789, voice=voice_media)
        with caplog.at_level(logging.INFO):
            await controller.handle_voice(u_voice, None)  # type: ignore[arg-type]
        assert voice_media.get_file_calls == 1
        assert len(fake_gemini.calls) == 1
        call = fake_gemini.calls[0]
        assert call["model"] == "gemini-3.5-flash-lite"
        audio_part, prompt_text = call["contents"]
        assert audio_part.inline_data.mime_type == "audio/ogg"
        assert audio_part.inline_data.data == b"OggS-test"
        assert "Urgent Voice Check HW" in prompt_text
        assert "Past Overdue HW" not in prompt_text
        assert "Urgent Voice Check HW" in u_voice.message.replies[0]
        assert "Received Telegram voice message" in caplog.text

        # 3. Authorized audio attachment with explicit mime_type
        audio_media = _FakeMedia(file_id="a_456", mime_type="audio/mp4", payload=b"mp4-audio")
        u_audio = _make_media_update(123456789, audio=audio_media)
        await controller.handle_voice(u_audio, None)  # type: ignore[arg-type]
        assert audio_media.get_file_calls == 1
        assert len(fake_gemini.calls) == 2
        assert fake_gemini.calls[1]["contents"][0].inline_data.mime_type == "audio/mp4"

        # 4. Duration limit exceeded -> logs warning and replies clearly in Vietnamese
        long_voice = _FakeMedia(file_id="v_long", duration=600)
        u_long = _make_media_update(123456789, voice=long_voice)
        await controller.handle_voice(u_long, None)  # type: ignore[arg-type]
        assert long_voice.get_file_calls == 0
        assert "quá dài" in u_long.message.replies[0]

        # 5. get_file error -> logs error and replies clearly in Vietnamese (never silent)
        broken_voice = _FakeMedia(file_id="v_err", fail_get_file=True)
        u_err = _make_media_update(123456789, voice=broken_voice)
        with caplog.at_level(logging.ERROR):
            await controller.handle_voice(u_err, None)  # type: ignore[arg-type]
        assert "Không thể xử lý tin nhắn thoại" in u_err.message.replies[0]
        assert "Telegram getFile timeout" in u_err.message.replies[0]

    asyncio.run(_run())


def test_build_application_configures_generous_timeouts(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = build_application(
        settings,
        bot_token="123456:TEST_BOT_TOKEN_NOT_REAL",
        allowed_chat_id="123456789",
    )
    requests_tuple = app.bot._request
    assert len(requests_tuple) == 2
    get_updates_timeout = requests_tuple[0]._client_kwargs["timeout"]
    api_timeout = requests_tuple[1]._client_kwargs["timeout"]
    assert get_updates_timeout.connect >= 20.0
    assert get_updates_timeout.read >= 30.0
    assert api_timeout.connect >= 20.0
    assert api_timeout.read >= 45.0


def test_telegram_bot_retries_voice_timeout_and_gemini_transient_errors(
    tmp_path: Path,
) -> None:
    from telegram.error import TimedOut

    settings = _make_settings(tmp_path)
    tz = ZoneInfo("Asia/Seoul")
    now_kst = datetime(2026, 12, 10, 12, 0, tzinfo=tz)
    sleep_delays: list[float] = []

    class _FakeTGFileWithTimeout:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload
            self.received_timeouts: list[float | None] = []

        async def download_as_bytearray(
            self, *, read_timeout: float | None = None, connect_timeout: float | None = None
        ) -> bytearray:
            self.received_timeouts.append(read_timeout)
            return bytearray(self._payload)

    class _FlakyVoiceMedia:
        file_id = "v_retry"
        mime_type = "audio/ogg"
        duration = 8
        file_size = 2048

        def __init__(self) -> None:
            self.calls = 0
            self.tg_file = _FakeTGFileWithTimeout(b"OggS-recovered")

        async def get_file(
            self, *, read_timeout: float | None = None, connect_timeout: float | None = None
        ) -> _FakeTGFileWithTimeout:
            self.calls += 1
            if self.calls == 1:
                raise TimedOut("Timed out")
            return self.tg_file

    class _FlakyGemini:
        def __init__(self) -> None:
            self.calls = 0
            parent = self

            class _Models:
                def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
                    parent.calls += 1
                    if parent.calls == 1:
                        raise RuntimeError("503 UNAVAILABLE")
                    return SimpleNamespace(text="Đã nghe rõ và xử lý thành công.")

            self.models = _Models()

    class _Always429Gemini:
        def __init__(self) -> None:
            class _Models:
                def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
                    raise RuntimeError("429 RESOURCE_EXHAUSTED")

            self.models = _Models()

    flaky_media = _FlakyVoiceMedia()
    flaky_gemini = _FlakyGemini()
    controller = TelegramBotController(
        settings=settings,
        allowed_chat_id="123456789",
        gcal_syncer=_FakeGCal(),  # type: ignore[arg-type]
        gemini_client=flaky_gemini,
        now_fn=lambda: now_kst,
        sleep_fn=sleep_delays.append,
    )

    msg = _FakeMessage()
    msg.voice = flaky_media  # type: ignore[attr-defined]
    msg.audio = None  # type: ignore[attr-defined]
    msg.caption = None  # type: ignore[attr-defined]
    upd = SimpleNamespace(effective_chat=SimpleNamespace(id=123456789), message=msg)

    async def _run() -> None:
        await controller.handle_voice(upd, None)  # type: ignore[arg-type]
        assert flaky_media.calls == 2
        assert flaky_media.tg_file.received_timeouts == [60.0]
        assert flaky_gemini.calls == 2
        assert "Đã nghe rõ" in msg.replies[0]
        assert sleep_delays == [2.0]

        # Persistent 429 on text Q&A returns friendly Vietnamese message
        qa_delays: list[float] = []
        rate_limited_ctrl = TelegramBotController(
            settings=settings,
            allowed_chat_id="123456789",
            gcal_syncer=_FakeGCal(),  # type: ignore[arg-type]
            gemini_client=_Always429Gemini(),
            now_fn=lambda: now_kst,
            sleep_fn=qa_delays.append,
        )
        u_qa = _make_update(chat_id=123456789, text="Hôm nay có gì?")
        await rate_limited_ctrl.handle_question(u_qa, None)  # type: ignore[arg-type]
        assert "429" in u_qa.message.replies[0]
        assert qa_delays == [3.0, 6.0]

    asyncio.run(_run())


def test_pid_lock_recovers_recycled_pid_and_blocks_overlapping_sync(tmp_path: Path) -> None:
    import psutil

    settings = _make_settings(tmp_path)
    lock_file = settings.paths.bot_lock_file
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    # Simulate PID reuse: lock file is older than parent process create_time
    parent_pid = os.getppid()
    parent_start = psutil.Process(parent_pid).create_time()
    lock_file.write_text(str(parent_pid), encoding="utf-8")
    old_ts = max(1.0, parent_start - 3600.0)
    os.utime(lock_file, (old_ts, old_ts))

    with BotPidLock(lock_file):
        assert lock_file.read_text(encoding="utf-8") == str(os.getpid())
    assert not lock_file.exists()

    # Cross-process sync lock held by another live process prevents overlapping /sync
    sync_lock_file = settings.paths.sync_lock_file
    sync_lock_file.write_text(str(parent_pid), encoding="utf-8")
    controller = TelegramBotController(
        settings=settings,
        allowed_chat_id="123456789",
    )
    msg = controller._run_full_sync()
    assert "đồng bộ định kỳ ở nền" in msg
