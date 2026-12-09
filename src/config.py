"""Configuration loader for Personal AI Manager."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "settings.yaml"
DEFAULT_ENV_PATH = PROJECT_ROOT / "config" / ".env"


@dataclass(frozen=True)
class AppSettings:
    """Application-level runtime and logging settings."""

    timezone: str
    log_level: str
    log_file: Path
    log_max_bytes: int
    log_backup_count: int


@dataclass(frozen=True)
class PathsSettings:
    """Resolved filesystem paths for storage and Obsidian vault."""

    obsidian_vault: Path
    obsidian_areas_dir: str
    obsidian_dashboard_file: str
    database: Path
    google_credentials: Path = PROJECT_ROOT / "config" / "google_credentials.json"
    google_token: Path = PROJECT_ROOT / "config" / "google_token.json"
    extracted_text_dir: Path = PROJECT_ROOT / "data" / "extracted_text"
    bot_lock_file: Path = PROJECT_ROOT / "data" / "bot.lock"
    sync_lock_file: Path = PROJECT_ROOT / "data" / "sync.lock"


@dataclass(frozen=True)
class SyncSettings:
    """Document parsing and sync limit settings."""

    max_pdf_pages_for_ai: int = 15


@dataclass(frozen=True)
class AISettings:
    """Gemini AI summarization and daily planning settings."""

    model: str = "gemini-3.5-flash-lite"
    temperature: float = 0.2
    max_summarize_per_run: int = 100
    request_delay_seconds: float = 4.5
    rate_limit_max_retries: int = 3
    rate_limit_base_backoff_seconds: float = 15.0
    workday_start_hour: int = 9
    workday_end_hour: int = 22
    min_free_block_minutes: int = 30


@dataclass(frozen=True)
class GoogleSettings:
    """Google Calendar and Gmail integration settings."""

    calendar_name: str = "LMS Deadlines"
    default_event_duration_minutes: int = 60
    gmail_sender_domains: tuple[str, ...] = ("ssu.ac.kr",)
    gmail_keywords: tuple[str, ...] = ()
    gmail_lookback_days: int = 30
    gmail_max_results: int = 50


@dataclass(frozen=True)
class LMSSettings:
    """LMS API, filtering, and material download settings."""

    base_url: str
    request_timeout_seconds: int
    per_page: int
    announcements_lookback_days: int
    download_materials: bool
    max_file_size_mb: int
    only_favorites: bool = True
    exclude_name_prefixes: tuple[str, ...] = field(default_factory=tuple)
    include_course_ids: tuple[str, ...] = field(default_factory=tuple)
    exclude_course_ids: tuple[str, ...] = field(default_factory=tuple)
    allowed_extensions: tuple[str, ...] = field(default_factory=tuple)
    show_overdue: bool = False
    urgent_within_hours: int = 48
    recent_items_days: int = 7


@dataclass(frozen=True)
class Settings:
    """Top-level configuration container."""

    app: AppSettings
    paths: PathsSettings
    lms: LMSSettings
    google: GoogleSettings = field(default_factory=GoogleSettings)
    sync: SyncSettings = field(default_factory=SyncSettings)
    ai: AISettings = field(default_factory=AISettings)


def _resolve_path(raw_path: str | Path, base_dir: Path = PROJECT_ROOT) -> Path:
    """Resolve a relative path against PROJECT_ROOT while preserving absolute paths."""
    path = Path(raw_path).expanduser()
    if path.is_absolute():
        return path
    return (base_dir / path).resolve()


def _normalize_extensions(extensions: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """Normalize allowed extensions to lowercase strings with a leading dot."""
    if not extensions:
        return ()
    normalized: list[str] = []
    for ext in extensions:
        cleaned = str(ext).strip().lower()
        if not cleaned:
            continue
        if not cleaned.startswith("."):
            cleaned = f".{cleaned}"
        if cleaned not in normalized:
            normalized.append(cleaned)
    return tuple(normalized)


def _require_mapping(data: Any, section: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping for config section '{section}'.")
    return data


def load_settings(
    config_path: Path | None = None,
    env_path: Path | None = None,
) -> Settings:
    """Load config/settings.yaml and config/.env into validated Settings."""
    resolved_env_path = DEFAULT_ENV_PATH if env_path is None else Path(env_path)
    if resolved_env_path.exists():
        load_dotenv(dotenv_path=resolved_env_path, override=False)

    resolved_config_path = DEFAULT_CONFIG_PATH if config_path is None else Path(config_path)
    if not resolved_config_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {resolved_config_path}")

    with resolved_config_path.open("r", encoding="utf-8") as fh:
        raw_cfg = yaml.safe_load(fh) or {}

    if not isinstance(raw_cfg, dict):
        raise ValueError("Top-level configuration must be a YAML mapping.")

    app_raw = _require_mapping(raw_cfg.get("app", {}), "app")
    paths_raw = _require_mapping(raw_cfg.get("paths", {}), "paths")
    lms_raw = _require_mapping(raw_cfg.get("lms", {}), "lms")
    sync_raw = _require_mapping(raw_cfg.get("sync", {}), "sync")
    google_raw = _require_mapping(raw_cfg.get("google", {}), "google")
    ai_raw = _require_mapping(raw_cfg.get("ai", {}), "ai")

    app_settings = AppSettings(
        timezone=str(app_raw.get("timezone", "Asia/Seoul")),
        log_level=str(app_raw.get("log_level", "INFO")).upper(),
        log_file=_resolve_path(app_raw.get("log_file", r"logs\app.log")),
        log_max_bytes=int(app_raw.get("log_max_bytes", 5_242_880)),
        log_backup_count=int(app_raw.get("log_backup_count", 5)),
    )

    obsidian_vault_raw = paths_raw.get("obsidian_vault")
    if not obsidian_vault_raw:
        raise ValueError("Missing required config setting: paths.obsidian_vault")

    paths_settings = PathsSettings(
        obsidian_vault=_resolve_path(str(obsidian_vault_raw)),
        obsidian_areas_dir=str(paths_raw.get("obsidian_areas_dir", "02-Areas")),
        obsidian_dashboard_file=str(paths_raw.get("obsidian_dashboard_file", "LMS_Dashboard.md")),
        database=_resolve_path(paths_raw.get("database", r"data\state.db")),
        google_credentials=_resolve_path(
            paths_raw.get("google_credentials", r"config\google_credentials.json")
        ),
        google_token=_resolve_path(
            paths_raw.get("google_token", r"config\google_token.json")
        ),
        extracted_text_dir=_resolve_path(
            paths_raw.get("extracted_text_dir", r"data\extracted_text")
        ),
        bot_lock_file=_resolve_path(
            paths_raw.get("bot_lock_file", r"data\bot.lock")
        ),
        sync_lock_file=_resolve_path(
            paths_raw.get("sync_lock_file", r"data\sync.lock")
        ),
    )

    base_url = str(lms_raw.get("base_url", "")).strip().rstrip("/")
    if not base_url:
        raise ValueError("Missing required config setting: lms.base_url")

    exclude_prefixes_raw = lms_raw.get("exclude_name_prefixes") or []
    exclude_name_prefixes = tuple(
        str(item).strip() for item in exclude_prefixes_raw if str(item).strip()
    )

    include_raw = lms_raw.get("include_course_ids") or []
    include_course_ids = tuple(str(item).strip() for item in include_raw if str(item).strip())

    excluded_raw = (
        lms_raw.get("exclude_course_ids")
        if "exclude_course_ids" in lms_raw
        else lms_raw.get("excluded_course_ids")
    ) or []
    exclude_course_ids = tuple(str(item).strip() for item in excluded_raw if str(item).strip())

    raw_extensions = (
        sync_raw.get("download_extensions")
        if "download_extensions" in sync_raw
        else lms_raw.get("allowed_extensions")
    )

    lms_settings = LMSSettings(
        base_url=base_url,
        request_timeout_seconds=int(lms_raw.get("request_timeout_seconds", 30)),
        per_page=int(lms_raw.get("per_page", 100)),
        announcements_lookback_days=int(lms_raw.get("announcements_lookback_days", 180)),
        download_materials=bool(lms_raw.get("download_materials", True)),
        max_file_size_mb=int(lms_raw.get("max_file_size_mb", 100)),
        only_favorites=bool(lms_raw.get("only_favorites", True)),
        exclude_name_prefixes=exclude_name_prefixes,
        include_course_ids=include_course_ids,
        exclude_course_ids=exclude_course_ids,
        allowed_extensions=_normalize_extensions(raw_extensions),
        show_overdue=bool(lms_raw.get("show_overdue", False)),
        urgent_within_hours=max(1, int(lms_raw.get("urgent_within_hours", 48))),
        recent_items_days=max(1, int(lms_raw.get("recent_items_days", 7))),
    )

    raw_domains = google_raw.get("gmail_sender_domains")
    if raw_domains is None:
        gmail_sender_domains: tuple[str, ...] = ("ssu.ac.kr",)
    else:
        gmail_sender_domains = tuple(
            str(item).strip().lower() for item in raw_domains if str(item).strip()
        )

    raw_keywords = google_raw.get("gmail_keywords") or []
    gmail_keywords = tuple(str(item).strip() for item in raw_keywords if str(item).strip())

    google_settings = GoogleSettings(
        calendar_name=str(google_raw.get("calendar_name", "LMS Deadlines")).strip()
        or "LMS Deadlines",
        default_event_duration_minutes=int(
            google_raw.get("default_event_duration_minutes", 60)
        ),
        gmail_sender_domains=gmail_sender_domains,
        gmail_keywords=gmail_keywords,
        gmail_lookback_days=int(google_raw.get("gmail_lookback_days", 30)),
        gmail_max_results=int(google_raw.get("gmail_max_results", 50)),
    )

    sync_settings = SyncSettings(
        max_pdf_pages_for_ai=int(sync_raw.get("max_pdf_pages_for_ai", 15)),
    )

    ai_settings = AISettings(
        model=str(ai_raw.get("model", "gemini-3.5-flash-lite")).strip()
        or "gemini-3.5-flash-lite",
        temperature=float(ai_raw.get("temperature", 0.2)),
        max_summarize_per_run=int(ai_raw.get("max_summarize_per_run", 100)),
        request_delay_seconds=float(ai_raw.get("request_delay_seconds", 4.5)),
        rate_limit_max_retries=int(ai_raw.get("rate_limit_max_retries", 3)),
        rate_limit_base_backoff_seconds=float(
            ai_raw.get("rate_limit_base_backoff_seconds", 15.0)
        ),
        workday_start_hour=int(ai_raw.get("workday_start_hour", 9)),
        workday_end_hour=int(ai_raw.get("workday_end_hour", 22)),
        min_free_block_minutes=int(ai_raw.get("min_free_block_minutes", 30)),
    )

    return Settings(
        app=app_settings,
        paths=paths_settings,
        lms=lms_settings,
        google=google_settings,
        sync=sync_settings,
        ai=ai_settings,
    )


def get_lms_access_token() -> str | None:
    """Return LMS_ACCESS_TOKEN from environment if non-empty."""
    token = os.getenv("LMS_ACCESS_TOKEN", "").strip()
    return token or None


def get_gemini_api_key() -> str | None:
    """Return GEMINI_API_KEY from environment if non-empty."""
    key = os.getenv("GEMINI_API_KEY", "").strip()
    return key or None


def get_telegram_bot_token() -> str | None:
    """Return TELEGRAM_BOT_TOKEN from environment if non-empty."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    return token or None


def get_telegram_allowed_chat_id() -> str | None:
    """Return TELEGRAM_ALLOWED_CHAT_ID from environment if non-empty."""
    chat_id = os.getenv("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    return chat_id or None
