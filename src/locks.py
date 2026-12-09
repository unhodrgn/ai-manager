"""Cross-process PID lock files with atomic creation and Windows PID-reuse protection."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import psutil

logger = logging.getLogger(__name__)


class ProcessAlreadyRunningError(Exception):
    """Raised when another active process already holds the requested PID lock."""


class BotAlreadyRunningError(ProcessAlreadyRunningError):
    """Raised when another instance of run_bot.py holds the active bot PID lock."""


class SyncAlreadyRunningError(ProcessAlreadyRunningError):
    """Raised when another sync process (run_sync.py or Telegram /sync) holds the sync PID lock."""


def _is_live_lock_holder(pid: int, lock_mtime: float) -> bool:
    """Return True if pid is currently alive and was not recycled after lock_mtime."""
    if pid <= 0 or not psutil.pid_exists(pid):
        return False
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        # A genuine lock holder must have started at or before the lock file was written.
        # If create_time is significantly newer than lock_mtime, Windows recycled the PID.
        if proc.create_time() > lock_mtime + 2.0:
            return False
        return True
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except psutil.AccessDenied:
        # Process exists in a restricted security context; treat conservatively as live.
        return True


class ProcessPidLock:
    """Atomic singleton PID lock file guard resilient to stale locks and PID reuse."""

    def __init__(
        self,
        lock_path: Path,
        *,
        error_cls: type[ProcessAlreadyRunningError] = ProcessAlreadyRunningError,
        label: str = "process",
    ) -> None:
        self.lock_path = Path(lock_path)
        self._error_cls = error_cls
        self._label = label
        self._acquired = False

    def acquire(self) -> None:
        """Acquire the PID lock atomically, recovering cleanly from stale or recycled locks."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        current_pid = os.getpid()

        for _ in range(3):
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
            except FileExistsError:
                raw = ""
                lock_mtime = 0.0
                try:
                    stat_res = self.lock_path.stat()
                    lock_mtime = stat_res.st_mtime
                    raw = self.lock_path.read_text(encoding="utf-8").strip()
                except FileNotFoundError:
                    continue

                existing_pid: int | None = None
                try:
                    existing_pid = int(raw)
                except ValueError:
                    existing_pid = None

                if (
                    existing_pid is not None
                    and existing_pid != current_pid
                    and _is_live_lock_holder(existing_pid, lock_mtime)
                ):
                    raise self._error_cls(
                        f"{self._label} is already running (PID {existing_pid}, lock '{self.lock_path}')."
                    )

                logger.warning(
                    "Removing stale %s lock file '%s' (pid=%s).",
                    self._label.lower(),
                    self.lock_path,
                    raw,
                )
                self.lock_path.unlink(missing_ok=True)
                continue

            try:
                os.write(fd, str(current_pid).encode("utf-8"))
            finally:
                os.close(fd)
            self._acquired = True
            return

        raise self._error_cls(
            f"Could not acquire {self._label.lower()} lock '{self.lock_path}' due to contention."
        )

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

    def __enter__(self) -> ProcessPidLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


class BotPidLock(ProcessPidLock):
    """Singleton PID lock file guard preventing Telegram 409 getUpdates conflicts."""

    def __init__(self, lock_path: Path) -> None:
        super().__init__(
            lock_path,
            error_cls=BotAlreadyRunningError,
            label="Telegram bot",
        )


class SyncPidLock(ProcessPidLock):
    """Cross-process PID lock preventing overlapping scheduled and /sync pipeline runs."""

    def __init__(self, lock_path: Path) -> None:
        super().__init__(
            lock_path,
            error_cls=SyncAlreadyRunningError,
            label="Sync pipeline",
        )
