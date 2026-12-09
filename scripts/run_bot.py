"""Entry point for running the Personal AI Manager Telegram bot with PID lock."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.bot.telegram_bot import BotAlreadyRunningError, BotPidLock, build_application
from src.config import load_settings
from src.logger import setup_logging

logger = logging.getLogger(__name__)


def _safe_print(text: str) -> None:
    if sys.stdout is not None:
        print(text)


def main() -> int:
    settings = load_settings()
    setup_logging(
        log_file=settings.app.log_file,
        level=settings.app.log_level,
        max_bytes=settings.app.log_max_bytes,
        backup_count=settings.app.log_backup_count,
    )
    # Prevent Telegram Bot Token in HTTP request URLs from being logged in plaintext.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    try:
        with BotPidLock(settings.paths.bot_lock_file):
            app = build_application(settings)
            logger.info("Starting Personal AI Manager Telegram bot polling...")
            app.run_polling(drop_pending_updates=True, bootstrap_retries=-1)
        return 0
    except BotAlreadyRunningError as exc:
        logger.warning("%s", exc)
        _safe_print(f"WARNING: {exc}")
        return 1
    except ValueError as exc:
        logger.error("Telegram bot configuration error: %s", exc)
        _safe_print(f"ERROR: {exc}")
        return 1
    except Exception as exc:
        logger.exception("Telegram bot terminated unexpectedly: %s", exc)
        _safe_print(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
