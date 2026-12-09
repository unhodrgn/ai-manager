"""Interactive Telegram bot with strict chat-ID whitelist, PID lock, and grounded Q&A."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import psutil
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from src.agent.mcp_server import MCPService
from src.agent.planner import DailyPlanner
from src.bot.notifier import split_telegram_message
from src.collectors.gcal_sync import GCalSyncer, GoogleCredentialsMissingError
from src.collectors.gmail_sync import GmailSyncer
from src.collectors.lms_auth import AuthExpiredError, LMSAuthManager
from src.collectors.lms_sync import LMSSyncer
from src.config import (
    Settings,
    get_telegram_allowed_chat_id,
    get_telegram_bot_token,
)
from src.processors.doc_parser import DocParser
from src.processors.summarizer import (
    GeminiAPIKeyMissingError,
    GeminiSummarizer,
    build_genai_client,
    format_due_kst,
    load_prompt,
)
from src.storage.db import Database
from src.storage.obsidian import ObsidianDashboardGenerator

logger = logging.getLogger(__name__)


class BotAlreadyRunningError(Exception):
    """Raised when another instance of run_bot.py holds the active PID lock."""


class BotPidLock:
    """Singleton PID lock file guard preventing Telegram 409 getUpdates conflicts."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._acquired = False

    def acquire(self) -> None:
        """Acquire the PID lock file, recovering cleanly from stale locks."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        current_pid = os.getpid()

        if self.lock_path.exists():
            raw = self.lock_path.read_text(encoding="utf-8").strip()
            existing_pid: int | None = None
            try:
                existing_pid = int(raw)
            except ValueError:
                existing_pid = None

            if (
                existing_pid is not None
                and existing_pid != current_pid
                and psutil.pid_exists(existing_pid)
            ):
                raise BotAlreadyRunningError(
                    f"Telegram bot is already running (PID {existing_pid}, lock '{self.lock_path}')."
                )
            logger.warning("Removing stale bot lock file '%s' (pid=%s).", self.lock_path, raw)
            self.lock_path.unlink(missing_ok=True)

        tmp_path = self.lock_path.with_name(f".{self.lock_path.name}.tmp")
        tmp_path.write_text(str(current_pid), encoding="utf-8")
        os.replace(tmp_path, self.lock_path)
        self._acquired = True

    def release(self) -> None:
        """Release the PID lock file if owned by the current process."""
        if not self._acquired:
            return
        try:
            if self.lock_path.exists():
                content = self.lock_path.read_text(encoding="utf-8").strip()
                if content == str(os.getpid()):
                    self.lock_path.unlink(missing_ok=True)
        finally:
            self._acquired = False

    def __enter__(self) -> BotPidLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def is_authorized_chat(chat_id: int | str | None, allowed_chat_id: str | None) -> bool:
    """Strictly verify update.effective_chat.id matches TELEGRAM_ALLOWED_CHAT_ID."""
    if chat_id is None or not allowed_chat_id:
        return False
    return str(chat_id).strip() == str(allowed_chat_id).strip()


async def _reply_chunked(update: Update, text: str) -> None:
    if update.message is None:
        return
    chunks = split_telegram_message(text)
    if not chunks:
        return
    for chunk in chunks:
        await update.message.reply_text(chunk, disable_web_page_preview=True)


class TelegramBotController:
    """Command and grounded Q&A handlers for Personal AI Manager Telegram bot."""

    def __init__(
        self,
        settings: Settings,
        allowed_chat_id: str,
        *,
        db_path: Path | None = None,
        gcal_syncer: GCalSyncer | None = None,
        gemini_client: Any | None = None,
        sync_runner: Callable[[], str] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.allowed_chat_id = str(allowed_chat_id).strip()
        self.db_path = db_path or settings.paths.database
        self._gcal_syncer = gcal_syncer
        self._gemini_client = gemini_client
        self._sync_runner = sync_runner
        self._now_fn = now_fn or (lambda: datetime.now(ZoneInfo(self.settings.app.timezone)))
        self._sync_lock = asyncio.Lock()

    def _open_db(self) -> Database:
        db = Database(self.db_path)
        db.initialize()
        return db

    def _is_authorized(self, update: Update) -> bool:
        chat = update.effective_chat
        chat_id = chat.id if chat is not None else None
        allowed = is_authorized_chat(chat_id, self.allowed_chat_id)
        if not allowed:
            logger.warning("Rejected unauthorized Telegram update from chat_id=%s", chat_id)
        return allowed

    async def cmd_start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update):
            return
        help_text = (
            "🤖 Personal AI Manager đã sẵn sàng!\n\n"
            "Các lệnh hỗ trợ:\n"
            "• /today — Lịch hôm nay (KST) & hạn chót quá hạn / hôm nay\n"
            "• /deadlines — Danh sách bài tập quá hạn & 7 ngày tới\n"
            "• /brief — Morning Brief (trước 17:00) hoặc Evening Review (từ 17:00 KST)\n"
            "• /sync — Đồng bộ LMS, Google Calendar, Gmail, tài liệu, AI & Obsidian\n"
            "• /help — Xem hướng dẫn lệnh\n\n"
            "💬 Bạn cũng có thể nhắn câu hỏi tự do bằng tiếng Việt để tra cứu bài tập, thông báo, email và tài liệu học tập."
        )
        await _reply_chunked(update, help_text)

    async def cmd_help(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self.cmd_start(update, context)

    async def cmd_today(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update):
            return
        text = await asyncio.to_thread(self._build_today_text)
        await _reply_chunked(update, text)

    def _build_today_text(self) -> str:
        tz_name = self.settings.app.timezone
        now_kst = self._now_fn().astimezone(ZoneInfo(tz_name))
        today_date = now_kst.date()
        date_str = today_date.isoformat()

        gcal = self._gcal_syncer or GCalSyncer(settings=self.settings, db=None)
        events: list[dict[str, Any]] = []
        cal_warning: str | None = None
        try:
            events = gcal.get_events_for_date(today_date)
        except GoogleCredentialsMissingError:
            cal_warning = "Chưa cấu hình Google Calendar token."
        except Exception as exc:
            cal_warning = f"Không tải được lịch Google Calendar ({exc})."

        lines = [f"📅 LỊCH & VIỆC CẦN LÀM HÔM NAY ({date_str} KST)", ""]
        lines.append("🗓 Lịch trình hôm nay:")
        if cal_warning:
            lines.append(f"- ⚠️ {cal_warning}")
        elif not events:
            lines.append("- Không có sự kiện nào trên lịch.")
        else:
            for ev in events:
                start_short = ev["start"][11:16] if len(ev["start"]) >= 16 else ev["start"]
                end_short = ev["end"][11:16] if len(ev["end"]) >= 16 else ev["end"]
                time_label = "Cả ngày" if ev.get("all_day") else f"{start_short}–{end_short}"
                lines.append(f"- {time_label} | {ev['summary']}")

        lines.extend(["", "⏰ Hạn chót quá hạn & trong ngày hôm nay:"])
        with self._open_db() as db:
            rows = db.get_assignments_with_due_dates(active_courses_only=True)
            due_items: list[str] = []
            for row in rows:
                if int(row["submitted"] or 0) == 1:
                    continue
                due_raw = str(row["due_at"])
                try:
                    due_dt = datetime.fromisoformat(due_raw)
                    if due_dt.tzinfo is None:
                        due_dt = due_dt.replace(tzinfo=ZoneInfo(tz_name))
                    due_dt = due_dt.astimezone(ZoneInfo(tz_name))
                except ValueError:
                    continue
                if due_dt.date() <= today_date:
                    badge = "🔴 Quá hạn" if due_dt < now_kst else "⏳ Hôm nay"
                    course = row["course_name"] or row["course_id"]
                    due_items.append(
                        f"- {badge} | [{course}] {row['title']} ({format_due_kst(due_raw, tz_name)})"
                    )

            if not due_items:
                lines.append("- Không có bài tập quá hạn hay đến hạn hôm nay.")
            else:
                lines.extend(due_items)

        return "\n".join(lines)

    async def cmd_deadlines(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update):
            return
        text = await asyncio.to_thread(self._build_deadlines_text)
        await _reply_chunked(update, text)

    def _build_deadlines_text(self) -> str:
        tz_name = self.settings.app.timezone
        now_kst = self._now_fn().astimezone(ZoneInfo(tz_name))
        with self._open_db() as db:
            svc = MCPService(settings=self.settings, db=db)
            data = svc.get_deadlines(days_ahead=7, include_overdue=True)

        items = data["deadlines"]
        if not items:
            return "✅ Không có bài tập quá hạn hoặc đến hạn trong 7 ngày tới."

        lines = ["⏰ DEADLINE QUÁ HẠN & 7 NGÀY TỚI (KST)", ""]
        for item in items:
            submitted = bool(item["submitted"])
            if submitted:
                status = "✅ Đã nộp"
            else:
                due_dt = datetime.fromisoformat(item["due_at"])
                if due_dt.tzinfo is None:
                    due_dt = due_dt.replace(tzinfo=ZoneInfo(tz_name))
                status = "🔴 Quá hạn" if due_dt < now_kst else "⏳ Chưa nộp"
            due_kst = format_due_kst(item["due_at"], tz_name)
            lines.append(f"- {status} | [{item['course']}] {item['title']} — {due_kst}")

        return "\n".join(lines)

    async def cmd_brief(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update):
            return
        try:
            brief_md = await asyncio.to_thread(self._get_or_generate_brief)
            await _reply_chunked(update, brief_md)
        except GeminiAPIKeyMissingError as exc:
            await _reply_chunked(update, f"⚠️ Chưa cấu hình GEMINI_API_KEY: {exc}")

    def _get_or_generate_brief(self) -> str:
        tz_name = self.settings.app.timezone
        now_kst = self._now_fn().astimezone(ZoneInfo(tz_name))
        today_date = now_kst.date()
        date_str = today_date.isoformat()
        is_evening = now_kst.hour >= 17

        with self._open_db() as db:
            cached = db.get_daily_brief(date_str)
            if not is_evening and cached and cached["morning_plan_md"]:
                return str(cached["morning_plan_md"])
            if is_evening and cached and cached["evening_review_md"]:
                return str(cached["evening_review_md"])

            planner = DailyPlanner(
                settings=self.settings,
                db=db,
                gcal_syncer=self._gcal_syncer,
                client=self._gemini_client,
            )
            if is_evening:
                return planner.generate_evening_review(today_date)
            return planner.generate_morning_brief(today_date)

    async def cmd_sync(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update):
            return
        if self._sync_lock.locked():
            await _reply_chunked(
                update, "⏳ Đang có tiến trình đồng bộ khác đang chạy, vui lòng đợi."
            )
            return

        async with self._sync_lock:
            await _reply_chunked(
                update,
                "⏳ Đang chạy đồng bộ (LMS, Google Calendar, Gmail, tài liệu, AI, Obsidian)...",
            )
            runner = self._sync_runner or self._run_full_sync
            result_text = await asyncio.to_thread(runner)
            await _reply_chunked(update, result_text)

    def _run_full_sync(self) -> str:
        lines: list[str] = ["✅ Kết quả đồng bộ:"]
        with self._open_db() as db:
            try:
                lms = LMSSyncer(
                    settings=self.settings,
                    db=db,
                    auth_manager=LMSAuthManager(self.settings),
                ).sync(dry_run=False)
                lines.append(
                    f"• LMS: {lms.courses_seen} môn, {lms.assignments_seen} bài tập, tải {lms.materials_downloaded} tệp"
                )
            except AuthExpiredError as exc:
                lines.append(f"• LMS: ❌ AUTH_EXPIRED ({exc})")

            try:
                gcal = GCalSyncer(
                    settings=self.settings, db=db, service=getattr(self._gcal_syncer, "_service", None)
                ).sync(dry_run=False)
                lines.append(
                    f"• GCal: +{gcal.events_created} tạo mới, {gcal.events_updated} cập nhật"
                )
            except GoogleCredentialsMissingError:
                lines.append("• GCal: ⚠️ Bỏ qua (chưa có google_credentials.json)")

            try:
                gmail = GmailSyncer(settings=self.settings, db=db).sync(dry_run=False)
                lines.append(f"• Gmail: {gmail.messages_seen} thư ({gmail.emails_upserted} mới/cập nhật)")
            except GoogleCredentialsMissingError:
                lines.append("• Gmail: ⚠️ Bỏ qua (chưa có google_credentials.json)")

            parsed = DocParser(settings=self.settings, db=db).parse_all(dry_run=False)
            lines.append(f"• Parse: {parsed.parsed} tệp mới ({parsed.skipped_unsupported} bỏ qua)")

            try:
                summarized = GeminiSummarizer(
                    settings=self.settings, db=db, client=self._gemini_client
                ).summarize_all(dry_run=False)
                rate_note = " (tạm dừng do 429)" if summarized.rate_limited else ""
                lines.append(
                    f"• AI Summarize: {summarized.announcements_summarized} thông báo, "
                    f"{summarized.assignments_summarized} bài tập{rate_note}"
                )
            except GeminiAPIKeyMissingError:
                lines.append("• AI Summarize: ⚠️ Bỏ qua (chưa có GEMINI_API_KEY)")

            obs = ObsidianDashboardGenerator(settings=self.settings, db=db).generate(
                dry_run=False
            )
            lines.append(f"• Obsidian: đã cập nhật {obs.output_path.name}")

        return "\n".join(lines)

    async def handle_question(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update):
            return
        if update.message is None or not update.message.text:
            return
        question = update.message.text.strip()
        if not question:
            return
        try:
            answer = await asyncio.to_thread(self._answer_grounded_question, question)
            await _reply_chunked(update, answer)
        except GeminiAPIKeyMissingError as exc:
            await _reply_chunked(update, f"⚠️ Chưa cấu hình GEMINI_API_KEY: {exc}")
        except Exception as exc:
            logger.exception("Failed to answer Telegram question: %s", exc)
            await _reply_chunked(update, f"⚠️ Không thể trả lời lúc này: {exc}")

    def _answer_grounded_question(self, question: str) -> str:
        from google.genai import types

        with self._open_db() as db:
            svc = MCPService(
                settings=self.settings,
                db=db,
                gcal_syncer=self._gcal_syncer,
            )
            deadlines = svc.get_deadlines(days_ahead=14, include_overdue=True)
            announcements = svc.get_recent_announcements(limit=15, urgent_only=False)
            emails = svc.get_recent_emails(limit=10)
            today_schedule = svc.get_today_schedule(
                self._now_fn().astimezone(ZoneInfo(self.settings.app.timezone)).date().isoformat()
            )
            material_matches = svc.search_and_read_material(question)

        grounded_context = {
            "question": question,
            "timezone": self.settings.app.timezone,
            "deadlines": deadlines.get("deadlines", []),
            "announcements": announcements.get("announcements", []),
            "emails": emails.get("emails", []),
            "today_schedule": today_schedule.get("events", []),
            "material_matches": material_matches.get("matches", []),
        }

        system_prompt = load_prompt("telegram_qa.md")
        client = self._gemini_client or build_genai_client()
        response = client.models.generate_content(
            model=self.settings.ai.model,
            contents=json.dumps(grounded_context, ensure_ascii=False, indent=2),
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=self.settings.ai.temperature,
            ),
        )
        return (getattr(response, "text", "") or "").strip() or (
            "Không tìm thấy dữ liệu phù hợp trong hệ thống."
        )


def build_application(
    settings: Settings,
    *,
    bot_token: str | None = None,
    allowed_chat_id: str | None = None,
) -> Application:
    """Construct python-telegram-bot Application with all handlers registered."""
    token = (bot_token or get_telegram_bot_token() or "").strip()
    chat_id = (allowed_chat_id or get_telegram_allowed_chat_id() or "").strip()
    if not token or not chat_id:
        raise ValueError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID must be set in config/.env."
        )

    controller = TelegramBotController(settings=settings, allowed_chat_id=chat_id)
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", controller.cmd_start))
    app.add_handler(CommandHandler("help", controller.cmd_help))
    app.add_handler(CommandHandler("today", controller.cmd_today))
    app.add_handler(CommandHandler("deadlines", controller.cmd_deadlines))
    app.add_handler(CommandHandler("brief", controller.cmd_brief))
    app.add_handler(CommandHandler("sync", controller.cmd_sync))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, controller.handle_question)
    )
    return app
