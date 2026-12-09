"""Interactive Telegram bot with strict chat-ID whitelist, PID lock, and grounded Q&A."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from src.agent.mcp_server import MCPService
from src.agent.planner import DailyPlanner
from src.bot.notifier import markdown_to_telegram_html, split_telegram_message
from src.collectors.gcal_sync import (
    GCalSyncer,
    GoogleAuthExpiredError,
    GoogleCredentialsMissingError,
)
from src.collectors.gmail_sync import GmailSyncer
from src.collectors.lms_auth import AuthExpiredError, LMSAuthManager
from src.collectors.lms_sync import LMSSyncer
from src.config import (
    Settings,
    get_telegram_allowed_chat_id,
    get_telegram_bot_token,
)
from src.locks import (
    BotAlreadyRunningError as BotAlreadyRunningError,
)
from src.locks import (
    BotPidLock as BotPidLock,
)
from src.locks import (
    SyncAlreadyRunningError,
    SyncPidLock,
)
from src.processors.doc_parser import DocParser
from src.processors.gemini_client import (
    GeminiAPIKeyMissingError,
    RateLimitExhaustedError,
    build_genai_client,
    generate_content_with_retry,
)
from src.processors.summarizer import (
    GeminiSummarizer,
    format_due_kst,
    load_prompt,
)
from src.storage.db import (
    Database,
    filter_active_calendar_events,
    format_remaining_time,
    parse_iso_in_tz,
)
from src.storage.obsidian import ObsidianDashboardGenerator

logger = logging.getLogger(__name__)

MAX_VOICE_DURATION_SECONDS = 300
MAX_VOICE_SIZE_BYTES = 20 * 1024 * 1024

TELEGRAM_CONNECT_TIMEOUT_SECONDS = 20.0
TELEGRAM_READ_TIMEOUT_SECONDS = 45.0
TELEGRAM_WRITE_TIMEOUT_SECONDS = 30.0
TELEGRAM_POOL_TIMEOUT_SECONDS = 20.0
TELEGRAM_GET_UPDATES_READ_TIMEOUT_SECONDS = 30.0
TELEGRAM_MEDIA_DOWNLOAD_TIMEOUT_SECONDS = 60.0
TELEGRAM_VOICE_DOWNLOAD_MAX_ATTEMPTS = 2
TELEGRAM_VOICE_RETRY_DELAY_SECONDS = 1.5

BOT_GEMINI_MAX_RETRIES = 2
BOT_GEMINI_RATE_LIMIT_BACKOFF_SECONDS = 3.0
BOT_GEMINI_TRANSIENT_BACKOFF_SECONDS = 2.0


def _accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if kwarg_name in sig.parameters:
        return True
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


async def _download_telegram_media_bytes(
    media: Any,
    media_kind: str,
    *,
    max_attempts: int = TELEGRAM_VOICE_DOWNLOAD_MAX_ATTEMPTS,
    retry_delay: float = TELEGRAM_VOICE_RETRY_DELAY_SECONDS,
) -> bytes:
    """Download Telegram voice/audio bytes with extended timeout and retry on transient network timeout."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            get_file_kwargs: dict[str, Any] = {}
            if _accepts_kwarg(media.get_file, "read_timeout"):
                get_file_kwargs["read_timeout"] = TELEGRAM_MEDIA_DOWNLOAD_TIMEOUT_SECONDS
            if _accepts_kwarg(media.get_file, "connect_timeout"):
                get_file_kwargs["connect_timeout"] = TELEGRAM_CONNECT_TIMEOUT_SECONDS

            tg_file = await media.get_file(**get_file_kwargs)

            dl_kwargs: dict[str, Any] = {}
            if _accepts_kwarg(tg_file.download_as_bytearray, "read_timeout"):
                dl_kwargs["read_timeout"] = TELEGRAM_MEDIA_DOWNLOAD_TIMEOUT_SECONDS
            if _accepts_kwarg(tg_file.download_as_bytearray, "connect_timeout"):
                dl_kwargs["connect_timeout"] = TELEGRAM_CONNECT_TIMEOUT_SECONDS

            return bytes(await tg_file.download_as_bytearray(**dl_kwargs))
        except (TimedOut, NetworkError, TimeoutError) as exc:
            if attempt + 1 >= attempts:
                raise
            logger.warning(
                "Telegram %s download attempt %d/%d timed out/failed (%s); retrying in %.1fs...",
                media_kind,
                attempt + 1,
                attempts,
                exc,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)
    return b""


def is_authorized_chat(chat_id: int | str | None, allowed_chat_id: str | None) -> bool:
    """Strictly verify update.effective_chat.id matches TELEGRAM_ALLOWED_CHAT_ID."""
    if chat_id is None or not allowed_chat_id:
        return False
    return str(chat_id).strip() == str(allowed_chat_id).strip()


async def _reply_chunked(update: Update, text: str) -> None:
    if update.message is None:
        return
    supports_parse_mode = _accepts_kwarg(update.message.reply_text, "parse_mode")
    chunk_budget = 3800 if supports_parse_mode else 4096
    chunks = split_telegram_message(text, max_length=chunk_budget)
    if not chunks:
        return
    for chunk in chunks:
        if supports_parse_mode:
            html_chunk = markdown_to_telegram_html(chunk)
            if len(html_chunk) <= 4096:
                try:
                    await update.message.reply_text(
                        html_chunk,
                        disable_web_page_preview=True,
                        parse_mode="HTML",
                    )
                    continue
                except BadRequest:
                    logger.warning("Telegram rejected HTML reply chunk; falling back to plain text.")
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
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.allowed_chat_id = str(allowed_chat_id).strip()
        self.db_path = db_path or settings.paths.database
        self._gcal_syncer = gcal_syncer
        self._gemini_client = gemini_client
        self._sync_runner = sync_runner
        self._now_fn = now_fn or (lambda: datetime.now(ZoneInfo(self.settings.app.timezone)))
        self._sleep = sleep_fn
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
            "Các lệnh hỗ trợ (chỉ hiển thị hiện tại & sắp tới, ưu tiên việc gấp nhất):\n"
            "• /today — Việc gấp, lịch đang diễn ra/sắp tới hôm nay & hạn chót sắp tới (KST)\n"
            "• /deadlines — Danh sách bài tập chưa nộp sắp tới (gấp <48h lên đầu)\n"
            "• /brief — Morning Brief (trước 17:00) hoặc Evening Review (từ 17:00 KST)\n"
            "• /sync — Đồng bộ LMS, Google Calendar, Gmail, tài liệu, AI & Obsidian\n"
            "• /help — Xem hướng dẫn lệnh\n\n"
            "💬 Bạn cũng có thể nhắn tin hoặc gửi tin nhắn thoại (voice/audio) bằng tiếng Việt để tra cứu bài tập, thông báo, email và tài liệu học tập."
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
        urgent_hours = self.settings.lms.urgent_within_hours
        recent_days = self.settings.lms.recent_items_days
        urgent_cutoff = now_kst + timedelta(hours=urgent_hours)

        gcal = self._gcal_syncer or GCalSyncer(
            settings=self.settings, db=None, interactive_auth=False
        )
        events: list[dict[str, Any]] = []
        cal_warning: str | None = None
        try:
            raw_events = gcal.get_events_for_date(today_date)
            events = filter_active_calendar_events(raw_events, now_kst, tz_name)
        except GoogleCredentialsMissingError:
            cal_warning = "Chưa cấu hình Google Calendar token."
        except GoogleAuthExpiredError:
            cal_warning = "Google Calendar token đã hết hạn (hãy chạy --only gcal --auth-google)."
        except Exception as exc:
            cal_warning = f"Không tải được lịch Google Calendar ({exc})."

        urgent_due_lines: list[str] = []
        upcoming_due_lines: list[str] = []
        urgent_ann_lines: list[str] = []
        unread_email_lines: list[str] = []

        with self._open_db() as db:
            upcoming_rows = db.get_upcoming_deadlines(
                now=now_kst,
                tz_name=tz_name,
                show_overdue=self.settings.lms.show_overdue,
                active_courses_only=True,
            )
            for row in upcoming_rows:
                due_raw = str(row["due_at"])
                due_dt = parse_iso_in_tz(due_raw, tz_name)
                if due_dt is None:
                    continue
                course = row["course_name"] or row["course_id"]
                rem = format_remaining_time(due_dt, now_kst)
                due_fmt = format_due_kst(due_raw, tz_name)
                if due_dt <= urgent_cutoff:
                    urgent_due_lines.append(
                        f"- 🔥 [{course}] {row['title']} — {due_fmt} ({rem})"
                    )
                else:
                    upcoming_due_lines.append(
                        f"- ⏳ [{course}] {row['title']} — {due_fmt} ({rem})"
                    )

            for row in db.get_latest_announcements(
                limit=10,
                active_courses_only=True,
                urgent_only=True,
                max_age_days=recent_days,
                now=now_kst,
                tz_name=tz_name,
            ):
                course = row["course_name"] or row["course_id"]
                urgent_ann_lines.append(f"- 🚨 [{course}] {row['title']}")

            for row in db.get_recent_emails(
                limit=5,
                unread_only=True,
                max_age_days=recent_days,
                now=now_kst,
                tz_name=tz_name,
            ):
                sender = row["sender"] or "Unknown"
                subject = row["subject"] or "(No subject)"
                unread_email_lines.append(f"- 📧 {subject} ({sender})")

        lines = [f"📅 TỔNG QUAN TỪ BÂY GIỜ ({date_str} KST)", ""]

        # 1. Gấp (Urgent)
        lines.append(f"🔥 GẤP (Trong {urgent_hours}h & Khẩn cấp):")
        if not urgent_due_lines and not urgent_ann_lines and not unread_email_lines:
            lines.append("- Không có hạn chót gấp hay thông báo/email khẩn cấp nào.")
        else:
            lines.extend(urgent_due_lines)
            lines.extend(urgent_ann_lines)
            lines.extend(unread_email_lines)

        # 2. Đang diễn ra & Sắp tới hôm nay
        lines.extend(["", "🗓 ĐANG DIỄN RA & SẮP TỚI HÔM NAY:"])
        if cal_warning:
            lines.append(f"- ⚠️ {cal_warning}")
        elif not events:
            lines.append("- Không còn sự kiện nào hôm nay.")
        else:
            for ev in events:
                start_short = ev["start"][11:16] if len(ev["start"]) >= 16 else ev["start"]
                end_short = ev["end"][11:16] if len(ev["end"]) >= 16 else ev["end"]
                time_label = "Cả ngày" if ev.get("all_day") else f"{start_short}–{end_short}"
                lines.append(f"- {time_label} | {ev['summary']}")

        # 3. Sắp tới (>48h)
        lines.extend(["", f"📌 SẮP TỚI (Sau {urgent_hours}h):"])
        if not upcoming_due_lines:
            lines.append("- Không có hạn chót sắp tới nào khác.")
        else:
            lines.extend(upcoming_due_lines)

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
        urgent_hours = self.settings.lms.urgent_within_hours
        with self._open_db() as db:
            svc = MCPService(settings=self.settings, db=db, now_fn=self._now_fn)
            data = svc.get_deadlines(
                days_ahead=None,
                include_overdue=self.settings.lms.show_overdue,
            )

        urgent_items = data["urgent_deadlines"]
        upcoming_items = data["upcoming_deadlines"]
        if not urgent_items and not upcoming_items:
            return "✅ Không có bài tập chưa nộp nào sắp tới."

        lines = ["⏰ DEADLINE SẮP TỚI — ƯU TIÊN GẤP NHẤT (KST)", ""]
        if urgent_items:
            lines.append(f"🔥 GẤP (Trong {urgent_hours}h):")
            for item in urgent_items:
                due_kst = format_due_kst(item["due_at"], tz_name)
                rem = item.get("remaining_time") or ""
                rem_suffix = f" ({rem})" if rem else ""
                lines.append(f"- 🔥 [{item['course']}] {item['title']} — {due_kst}{rem_suffix}")
            lines.append("")

        if upcoming_items:
            lines.append(f"📌 SẮP TỚI (Sau {urgent_hours}h):")
            for item in upcoming_items:
                due_kst = format_due_kst(item["due_at"], tz_name)
                rem = item.get("remaining_time") or ""
                rem_suffix = f" ({rem})" if rem else ""
                lines.append(f"- ⏳ [{item['course']}] {item['title']} — {due_kst}{rem_suffix}")

        return "\n".join(lines).rstrip()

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
        except RateLimitExhaustedError:
            await _reply_chunked(
                update,
                "⚠️ Gemini API đang chạm giới hạn tốc độ (429). Vui lòng thử lại sau ít phút.",
            )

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
                now_fn=self._now_fn,
                sleep_fn=self._sleep,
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
        try:
            lock_ctx = SyncPidLock(self.settings.paths.sync_lock_file)
            lock_ctx.acquire()
        except SyncAlreadyRunningError:
            return "⏳ Hệ thống đang chạy đồng bộ định kỳ ở nền, vui lòng đợi vài giây rồi thử lại."

        lines: list[str] = ["✅ Kết quả đồng bộ:"]
        try:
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
                except Exception as exc:
                    logger.exception("Telegram /sync LMS stage failed: %s", exc)
                    lines.append(f"• LMS: ❌ Lỗi ({exc})")

                try:
                    # Create a fresh GCalSyncer per thread; httplib2 service objects are not thread-safe.
                    gcal = GCalSyncer(
                        settings=self.settings,
                        db=db,
                        interactive_auth=False,
                    ).sync(dry_run=False)
                    deleted_note = (
                        f", xóa {gcal.events_deleted} cũ" if gcal.events_deleted else ""
                    )
                    lines.append(
                        f"• GCal: +{gcal.events_created} tạo mới, {gcal.events_updated} cập nhật{deleted_note}"
                    )
                except GoogleCredentialsMissingError:
                    lines.append("• GCal: ⚠️ Bỏ qua (chưa có google_credentials.json)")
                except GoogleAuthExpiredError:
                    lines.append("• GCal: ⚠️ Token Google hết hạn (chạy --only gcal --auth-google)")
                except Exception as exc:
                    logger.exception("Telegram /sync GCal stage failed: %s", exc)
                    lines.append(f"• GCal: ❌ Lỗi ({exc})")

                try:
                    gmail = GmailSyncer(
                        settings=self.settings, db=db, interactive_auth=False
                    ).sync(dry_run=False)
                    lines.append(
                        f"• Gmail: {gmail.messages_seen} thư ({gmail.emails_upserted} mới/cập nhật)"
                    )
                except GoogleCredentialsMissingError:
                    lines.append("• Gmail: ⚠️ Bỏ qua (chưa có google_credentials.json)")
                except GoogleAuthExpiredError:
                    lines.append("• Gmail: ⚠️ Token Google hết hạn (chạy --only gmail --auth-google)")
                except Exception as exc:
                    logger.exception("Telegram /sync Gmail stage failed: %s", exc)
                    lines.append(f"• Gmail: ❌ Lỗi ({exc})")

                try:
                    parsed = DocParser(settings=self.settings, db=db).parse_all(dry_run=False)
                    lines.append(
                        f"• Parse: {parsed.parsed} tệp mới ({parsed.skipped_unsupported} bỏ qua)"
                    )
                except Exception as exc:
                    logger.exception("Telegram /sync Parse stage failed: %s", exc)
                    lines.append(f"• Parse: ❌ Lỗi ({exc})")

                try:
                    summarized = GeminiSummarizer(
                        settings=self.settings, db=db, client=self._gemini_client
                    ).summarize_all(dry_run=False)
                    rate_note = " (tạm dừng do 429)" if summarized.rate_limited else ""
                    fail_note = f", {summarized.failed} lỗi" if summarized.failed else ""
                    lines.append(
                        f"• AI Summarize: {summarized.announcements_summarized} thông báo, "
                        f"{summarized.assignments_summarized} bài tập{fail_note}{rate_note}"
                    )
                except GeminiAPIKeyMissingError:
                    lines.append("• AI Summarize: ⚠️ Bỏ qua (chưa có GEMINI_API_KEY)")
                except Exception as exc:
                    logger.exception("Telegram /sync Summarize stage failed: %s", exc)
                    lines.append(f"• AI Summarize: ❌ Lỗi ({exc})")

                try:
                    obs = ObsidianDashboardGenerator(settings=self.settings, db=db).generate(
                        dry_run=False
                    )
                    lines.append(f"• Obsidian: đã cập nhật {obs.output_path.name}")
                except Exception as exc:
                    logger.exception("Telegram /sync Obsidian stage failed: %s", exc)
                    lines.append(f"• Obsidian: ❌ Lỗi ({exc})")
        finally:
            lock_ctx.release()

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
        except RateLimitExhaustedError:
            await _reply_chunked(
                update,
                "⚠️ Gemini API đang chạm giới hạn tốc độ (429). Vui lòng thử lại sau ít phút.",
            )
        except Exception as exc:
            logger.exception("Failed to answer Telegram question: %s", exc)
            await _reply_chunked(update, f"⚠️ Không thể trả lời lúc này: {exc}")

    def _build_grounded_context(self, question: str | None = None) -> dict[str, Any]:
        tz_name = self.settings.app.timezone
        now_kst = self._now_fn().astimezone(ZoneInfo(tz_name))
        with self._open_db() as db:
            svc = MCPService(
                settings=self.settings,
                db=db,
                gcal_syncer=self._gcal_syncer,
                now_fn=self._now_fn,
            )
            deadlines = svc.get_deadlines(
                days_ahead=30,
                include_overdue=self.settings.lms.show_overdue,
            )
            announcements = svc.get_recent_announcements(limit=15, urgent_only=False)
            emails = svc.get_recent_emails(limit=10)
            today_schedule = svc.get_today_schedule(now_kst.date().isoformat())
            material_matches = (
                svc.search_and_read_material(question)
                if question
                else {"matches": []}
            )
            available_materials = (
                svc.list_available_materials(limit=15, preview_chars=300)
                if not question
                else []
            )

        all_announcements = announcements.get("announcements", [])
        urgent_announcements = [a for a in all_announcements if a.get("is_urgent")]
        all_emails = emails.get("emails", [])
        urgent_unread_emails = [e for e in all_emails if e.get("is_unread")]

        context: dict[str, Any] = {
            "current_time_kst": now_kst.isoformat(),
            "timezone": tz_name,
            "urgent_within_hours": self.settings.lms.urgent_within_hours,
            "urgent_deadlines": deadlines.get("urgent_deadlines", []),
            "urgent_announcements": urgent_announcements,
            "urgent_unread_emails": urgent_unread_emails,
            "today_schedule": today_schedule.get("events", []),
            "upcoming_deadlines": deadlines.get("upcoming_deadlines", []),
            "deadlines": deadlines.get("deadlines", []),
            "announcements": all_announcements,
            "emails": all_emails,
            "material_matches": material_matches.get("matches", []),
        }
        if available_materials:
            context["available_materials"] = available_materials
        if question is not None:
            context["question"] = question
        return context

    def _answer_grounded_question(self, question: str) -> str:
        from google.genai import types

        grounded_context = self._build_grounded_context(question=question)
        system_prompt = load_prompt("telegram_qa.md")
        client = self._gemini_client or build_genai_client()
        response = generate_content_with_retry(
            client,
            model=self.settings.ai.model,
            contents=json.dumps(grounded_context, ensure_ascii=False, indent=2),
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=self.settings.ai.temperature,
            ),
            max_retries=BOT_GEMINI_MAX_RETRIES,
            base_backoff_seconds=BOT_GEMINI_RATE_LIMIT_BACKOFF_SECONDS,
            transient_base_backoff_seconds=BOT_GEMINI_TRANSIENT_BACKOFF_SECONDS,
            sleep_fn=self._sleep,
            operation_label="Telegram Q&A",
        )
        return (getattr(response, "text", "") or "").strip() or (
            "Không tìm thấy dữ liệu phù hợp trong hệ thống."
        )

    async def handle_voice(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update):
            return
        message = update.message
        if message is None:
            return

        voice = getattr(message, "voice", None)
        audio = getattr(message, "audio", None)
        media = voice if voice is not None else audio
        if media is None:
            logger.warning("handle_voice invoked without voice or audio attachment.")
            await _reply_chunked(update, "⚠️ Không tìm thấy tệp âm thanh trong tin nhắn.")
            return

        media_kind = "voice" if voice is not None else "audio"
        default_mime = "audio/ogg" if media_kind == "voice" else "audio/mpeg"
        mime_type = (str(getattr(media, "mime_type", "") or "").strip()) or default_mime
        duration = getattr(media, "duration", None)
        file_size = getattr(media, "file_size", None)
        file_id = getattr(media, "file_id", None)
        caption = (str(getattr(message, "caption", "") or "").strip()) or None
        chat_id = update.effective_chat.id if update.effective_chat is not None else None

        logger.info(
            "Received Telegram %s message (chat_id=%s, file_id=%s, duration=%ss, mime_type=%s, size=%s).",
            media_kind,
            chat_id,
            file_id,
            duration,
            mime_type,
            file_size,
        )

        if isinstance(duration, (int, float)) and duration > MAX_VOICE_DURATION_SECONDS:
            logger.warning(
                "Rejected %s message exceeding duration limit (%ss > %ss).",
                media_kind,
                duration,
                MAX_VOICE_DURATION_SECONDS,
            )
            await _reply_chunked(
                update,
                f"⚠️ Tin nhắn thoại quá dài ({int(duration)}s, tối đa {MAX_VOICE_DURATION_SECONDS}s). "
                "Vui lòng gửi đoạn ngắn hơn.",
            )
            return

        if isinstance(file_size, (int, float)) and file_size > MAX_VOICE_SIZE_BYTES:
            logger.warning(
                "Rejected %s message exceeding size limit (%s bytes > %s bytes).",
                media_kind,
                file_size,
                MAX_VOICE_SIZE_BYTES,
            )
            await _reply_chunked(
                update,
                "⚠️ Tệp âm thanh vượt quá giới hạn 20MB của Telegram.",
            )
            return

        try:
            raw_bytes = await _download_telegram_media_bytes(media, media_kind)
            if not raw_bytes:
                logger.error("Downloaded empty byte payload for Telegram %s file_id=%s.", media_kind, file_id)
                await _reply_chunked(
                    update,
                    "⚠️ Không thể tải dữ liệu âm thanh từ Telegram (tệp rỗng).",
                )
                return

            answer = await asyncio.to_thread(
                self._answer_grounded_voice, raw_bytes, mime_type, caption
            )
            await _reply_chunked(update, answer)
        except GeminiAPIKeyMissingError as exc:
            logger.error("Cannot process %s message (missing GEMINI_API_KEY): %s", media_kind, exc)
            await _reply_chunked(update, f"⚠️ Chưa cấu hình GEMINI_API_KEY: {exc}")
        except RateLimitExhaustedError:
            logger.warning("Gemini rate limit exhausted while processing Telegram %s.", media_kind)
            await _reply_chunked(
                update,
                "⚠️ Gemini API đang chạm giới hạn tốc độ (429). Vui lòng gửi lại sau ít phút.",
            )
        except Exception as exc:
            logger.exception("Failed to process Telegram %s message: %s", media_kind, exc)
            await _reply_chunked(
                update,
                f"⚠️ Không thể xử lý tin nhắn thoại lúc này: {exc}",
            )

    def _answer_grounded_voice(
        self,
        audio_bytes: bytes,
        mime_type: str,
        caption: str | None = None,
    ) -> str:
        from google.genai import types

        grounded_context = self._build_grounded_context(question=caption)
        grounded_context["input_type"] = "voice_audio"
        system_prompt = load_prompt("telegram_qa.md")
        client = self._gemini_client or build_genai_client()

        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
        context_prompt = (
            "Nghe kỹ tin nhắn thoại/âm thanh đính kèm của người dùng và trả lời câu hỏi ngắn gọn "
            "bằng tiếng Việt dựa hoàn toàn trên dữ liệu JSON dưới đây (ưu tiên việc gấp theo due_at tăng dần, "
            "không liệt kê bài quá hạn trừ khi người dùng hỏi rõ về quá khứ):\n"
            + json.dumps(grounded_context, ensure_ascii=False, indent=2)
        )

        response = generate_content_with_retry(
            client,
            model=self.settings.ai.model,
            contents=[audio_part, context_prompt],
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=self.settings.ai.temperature,
            ),
            max_retries=BOT_GEMINI_MAX_RETRIES,
            base_backoff_seconds=BOT_GEMINI_RATE_LIMIT_BACKOFF_SECONDS,
            transient_base_backoff_seconds=BOT_GEMINI_TRANSIENT_BACKOFF_SECONDS,
            sleep_fn=self._sleep,
            operation_label="Telegram voice Q&A",
        )
        logger.info(
            "Processed Telegram voice/audio message via Gemini (%d bytes, mime_type=%s).",
            len(audio_bytes),
            mime_type,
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
    # Prevent Telegram Bot Token in request URLs from being logged in plaintext.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    token = (bot_token or get_telegram_bot_token() or "").strip()
    chat_id = (allowed_chat_id or get_telegram_allowed_chat_id() or "").strip()
    if not token or not chat_id:
        raise ValueError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID must be set in config/.env."
        )

    controller = TelegramBotController(settings=settings, allowed_chat_id=chat_id)
    app = (
        Application.builder()
        .token(token)
        .connect_timeout(TELEGRAM_CONNECT_TIMEOUT_SECONDS)
        .read_timeout(TELEGRAM_READ_TIMEOUT_SECONDS)
        .write_timeout(TELEGRAM_WRITE_TIMEOUT_SECONDS)
        .pool_timeout(TELEGRAM_POOL_TIMEOUT_SECONDS)
        .media_write_timeout(TELEGRAM_MEDIA_DOWNLOAD_TIMEOUT_SECONDS)
        .get_updates_connect_timeout(TELEGRAM_CONNECT_TIMEOUT_SECONDS)
        .get_updates_read_timeout(TELEGRAM_GET_UPDATES_READ_TIMEOUT_SECONDS)
        .get_updates_write_timeout(TELEGRAM_WRITE_TIMEOUT_SECONDS)
        .get_updates_pool_timeout(TELEGRAM_POOL_TIMEOUT_SECONDS)
        .build()
    )
    app.add_handler(CommandHandler("start", controller.cmd_start))
    app.add_handler(CommandHandler("help", controller.cmd_help))
    app.add_handler(CommandHandler("today", controller.cmd_today))
    app.add_handler(CommandHandler("deadlines", controller.cmd_deadlines))
    app.add_handler(CommandHandler("brief", controller.cmd_brief))
    app.add_handler(CommandHandler("sync", controller.cmd_sync))
    app.add_handler(
        MessageHandler(filters.VOICE | filters.AUDIO, controller.handle_voice)
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, controller.handle_question)
    )
    return app
