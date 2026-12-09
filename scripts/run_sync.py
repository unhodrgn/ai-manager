"""CLI entry point for Personal AI Manager synchronization and AI planning pipelines."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agent.planner import DailyPlanner
from src.bot.notifier import (
    NotificationSummary,
    TelegramConfigMissingError,
    TelegramNotifier,
)
from src.collectors.gcal_sync import (
    GCalSyncSummary,
    GCalSyncer,
    GoogleCredentialsMissingError,
)
from src.collectors.gmail_sync import GmailSyncSummary, GmailSyncer
from src.collectors.lms_auth import AuthExpiredError, LMSAuthManager
from src.collectors.lms_sync import LMSSyncer, SyncSummary
from src.config import load_settings
from src.logger import setup_logging
from src.processors.doc_parser import DocParseSummary, DocParser
from src.processors.summarizer import (
    GeminiAPIKeyMissingError,
    GeminiSummarizer,
    SummarizerSummary,
)
from src.storage.db import Database
from src.storage.obsidian import ObsidianDashboardGenerator, ObsidianSyncSummary

logger = logging.getLogger(__name__)


def _safe_print(text: str) -> None:
    if sys.stdout is not None:
        print(text)


def _print_lms_summary(summary: SyncSummary) -> None:
    mode_label = "DRY-RUN" if summary.dry_run else "SYNC"
    _safe_print(
        f"[{mode_label}] LMS status={summary.status} | "
        f"courses={summary.courses_seen} (upserted={summary.courses_upserted}, deactivated={summary.courses_deactivated}) | "
        f"assignments={summary.assignments_seen} (upserted={summary.assignments_upserted}) | "
        f"announcements={summary.announcements_seen} (upserted={summary.announcements_upserted}) | "
        f"materials_seen={summary.materials_seen} (downloaded={summary.materials_downloaded}, "
        f"would_download={summary.materials_would_download}, skipped={summary.materials_skipped})"
    )
    if summary.dry_run and summary.planned_actions:
        _safe_print("Planned LMS actions:")
        for action in summary.planned_actions:
            _safe_print(f"  - {action}")


def _print_gcal_summary(summary: GCalSyncSummary) -> None:
    mode_label = "DRY-RUN" if summary.dry_run else "SYNC"
    _safe_print(
        f"[{mode_label}] GCal status={summary.status} | "
        f"created={summary.events_created} | updated={summary.events_updated} | skipped={summary.events_skipped}"
    )


def _print_gmail_summary(summary: GmailSyncSummary) -> None:
    mode_label = "DRY-RUN" if summary.dry_run else "SYNC"
    _safe_print(
        f"[{mode_label}] Gmail status={summary.status} | "
        f"seen={summary.messages_seen} | upserted={summary.emails_upserted} | skipped={summary.emails_skipped}"
    )


def _print_parse_summary(summary: DocParseSummary) -> None:
    mode_label = "DRY-RUN" if summary.dry_run else "PARSE"
    _safe_print(
        f"[{mode_label}] DocParser status={summary.status} | "
        f"parsed={summary.parsed} | unchanged={summary.skipped_unchanged} | "
        f"unsupported={summary.skipped_unsupported} | missing={summary.skipped_missing} | failed={summary.failed}"
    )


def _print_summarizer_summary(summary: SummarizerSummary) -> None:
    mode_label = "DRY-RUN" if summary.dry_run else "SUMMARIZE"
    rate_suffix = " | rate_limited=True (re-run to resume)" if summary.rate_limited else ""
    _safe_print(
        f"[{mode_label}] Summarizer status={summary.status} | "
        f"announcements={summary.announcements_summarized} | "
        f"assignments={summary.assignments_summarized} | failed={summary.failed}{rate_suffix}"
    )


def _print_obsidian_summary(summary: ObsidianSyncSummary) -> None:
    mode_label = "DRY-RUN" if summary.dry_run else "SYNC"
    _safe_print(
        f"[{mode_label}] Obsidian status={summary.status} | "
        f"path={summary.output_path} | courses={summary.active_courses_count} | "
        f"deadlines={summary.deadlines_count} | announcements={summary.announcements_count} | "
        f"materials={summary.materials_count}"
    )


def _print_notify_summary(summary: NotificationSummary) -> None:
    mode_label = "DRY-RUN" if summary.dry_run else "NOTIFY"
    _safe_print(
        f"[{mode_label}] Telegram status={summary.status} | "
        f"urgent_announcements={summary.urgent_announcements_sent} | "
        f"due_soon={summary.due_soon_assignments_sent} | "
        f"emails={summary.unread_emails_sent} | messages={summary.messages_sent}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Personal AI Manager synchronization and AI planning pipelines."
    )
    parser.add_argument(
        "--only",
        choices=("lms", "gcal", "gmail", "parse", "summarize", "obsidian", "notify", "all"),
        default="all",
        help="Select which sync/processing step to run (default: all).",
    )
    parser.add_argument(
        "--brief",
        choices=("morning", "evening"),
        default=None,
        help="Generate and print a Morning Brief or Evening Review using Gemini.",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Optional target date (YYYY-MM-DD) for --brief (defaults to today in KST).",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Push proactive Telegram alerts for unnotified urgent items after syncing.",
    )
    parser.add_argument(
        "--send-telegram",
        action="store_true",
        help="Send the generated --brief output to TELEGRAM_ALLOWED_CHAT_ID.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview actions without modifying DB, Google Calendar, or vault files.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional path to settings.yaml.",
    )
    args = parser.parse_args(argv)

    settings = load_settings(config_path=args.config)
    setup_logging(
        log_file=settings.app.log_file,
        level=settings.app.log_level,
        max_bytes=settings.app.log_max_bytes,
        backup_count=settings.app.log_backup_count,
    )

    db: Database | None = None
    try:
        if args.dry_run:
            if settings.paths.database.exists():
                db = Database(settings.paths.database, read_only=True)
        else:
            db = Database(settings.paths.database)

        if args.brief is not None:
            if db is None:
                _safe_print("ERROR: Database not initialized yet. Run LMS sync first.")
                return 1
            planner = DailyPlanner(settings=settings, db=db)
            try:
                if args.brief == "morning":
                    brief_md = planner.generate_morning_brief(
                        target_date=args.date, dry_run=args.dry_run
                    )
                else:
                    brief_md = planner.generate_evening_review(
                        target_date=args.date, dry_run=args.dry_run
                    )
                _safe_print(brief_md)
                if args.send_telegram and not args.dry_run:
                    try:
                        TelegramNotifier(settings=settings, db=db).send_text(brief_md)
                    except TelegramConfigMissingError as exc:
                        logger.warning("Cannot send brief to Telegram: %s", exc)
                        _safe_print(f"WARNING: {exc}")
                return 0
            except GeminiAPIKeyMissingError as exc:
                logger.warning("Cannot generate brief: %s", exc)
                _safe_print(f"WARNING: {exc}")
                return 1

        if args.only in ("lms", "all"):
            auth_manager = LMSAuthManager(settings)
            syncer = LMSSyncer(settings=settings, db=db, auth_manager=auth_manager)
            summary = syncer.sync(dry_run=args.dry_run)
            _print_lms_summary(summary)

        if args.only in ("gcal", "all"):
            try:
                gcal_summary = GCalSyncer(settings=settings, db=db).sync(dry_run=args.dry_run)
                _print_gcal_summary(gcal_summary)
            except GoogleCredentialsMissingError as exc:
                logger.warning("Skipping Google Calendar sync: %s", exc)
                _safe_print(f"WARNING: Skipping Google Calendar sync — {exc}")

        if args.only in ("gmail", "all"):
            try:
                gmail_summary = GmailSyncer(settings=settings, db=db).sync(dry_run=args.dry_run)
                _print_gmail_summary(gmail_summary)
            except GoogleCredentialsMissingError as exc:
                logger.warning("Skipping Gmail sync: %s", exc)
                _safe_print(f"WARNING: Skipping Gmail sync — {exc}")

        if args.only in ("parse", "all"):
            parse_summary = DocParser(settings=settings, db=db).parse_all(dry_run=args.dry_run)
            _print_parse_summary(parse_summary)

        if args.only in ("summarize", "all"):
            try:
                sum_summary = GeminiSummarizer(settings=settings, db=db).summarize_all(
                    dry_run=args.dry_run
                )
                _print_summarizer_summary(sum_summary)
            except GeminiAPIKeyMissingError as exc:
                logger.warning("Skipping AI summarization: %s", exc)
                _safe_print(f"WARNING: Skipping AI summarization — {exc}")

        if args.only in ("obsidian", "all"):
            obs_summary = ObsidianDashboardGenerator(settings=settings, db=db).generate(
                dry_run=args.dry_run
            )
            _print_obsidian_summary(obs_summary)

        if args.notify or args.only == "notify":
            try:
                notify_summary = TelegramNotifier(settings=settings, db=db).notify_pending(
                    dry_run=args.dry_run
                )
                _print_notify_summary(notify_summary)
            except TelegramConfigMissingError as exc:
                logger.warning("Skipping Telegram notifications: %s", exc)
                _safe_print(f"WARNING: Skipping Telegram notifications — {exc}")

        return 0

    except AuthExpiredError as exc:
        logger.error("Aborted due to expired/missing LMS auth: %s", exc)
        _safe_print(f"ERROR: {exc}")
        return 2
    except Exception as exc:
        logger.exception("Sync failed unexpectedly: %s", exc)
        _safe_print(f"ERROR: Sync failed: {exc}")
        return 1
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    raise SystemExit(main())
