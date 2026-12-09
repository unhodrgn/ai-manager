# Changelog

All notable changes to **Personal AI Manager** are documented in this file.

## [1.1.0] - 2026-12-10

### Added
- **Telegram Voice & Audio Q&A:** Support for Telegram `voice` and `audio` attachments with duration/size guardrails, extended 60s download timeout + retry, and `available_materials` grounding context.
- **Urgency-First Present/Future View:** Configurable `lms.show_overdue`, `lms.urgent_within_hours`, and `lms.recent_items_days` across Obsidian Dashboard, Planner, MCP Server, Notifier, and Telegram Bot; excludes non-online Canvas placeholders (`none`/`not_graded`/`on_paper`).
- **Shared Gemini Retry Helper (`src/processors/gemini_client.py`):** Exponential backoff for both HTTP `429` and transient `500`/`502`/`503`/`504`/network timeouts across Summarizer, Planner, and Telegram Bot.
- **Cross-Process Atomic PID Locks (`src/locks.py`):** Atomic `O_CREAT | O_EXCL` locking with Windows PID-reuse protection (`create_time` check) for both `data/bot.lock` and `data/sync.lock`.
- **Expanded Zero-Dependency Document Parser:** Added stdlib extractors for `.xlsx`, `.hwpx`, `.csv`, `.ipynb`, `.txt`, `.md`, and `.py` alongside `.pdf`, `.docx`, and `.pptx`.
- **Telegram UX & Operational Alerts:** Markdown-to-Telegram-HTML conversion with plain-text fallback, automatic burst digest grouping (`>= 4` items), per-stage error isolation in `run_sync.py` & `/sync`, and cooldown-throttled Telegram alerts for expired Canvas/Google tokens (`--auth-google`).
- **CI Lint Gate:** Added `ruff check src scripts tests` to `.github/workflows/ci.yml` and `.gitattributes` for line-ending consistency.

### Changed
- **Google Calendar Batch Sync:** Replaced N+1 per-assignment `events().get()` calls with a single paginated `events().list()` pass and automatic cleanup of orphan LMS-managed events.
- **Mid-Day Planner Free Blocks:** Clamped `compute_free_blocks()` with `not_before` so elapsed morning hours are never suggested when generating a Morning Brief mid-day.
- **Windows Task Scheduler Schedule:** Shifted `AIManager_Sync` to `07:15–21:15` (15 minutes before `07:30` Morning Brief and `21:30` Evening Review) and increased `AIManager_TelegramBot` restart resilience (`RestartCount 999`, `bootstrap_retries=-1`).
- **Strictly Read-Only MCP & Keyword Material Search:** Natural-language keyword scoring in `search_and_read_material`, injected `now_fn` consistency, and no implicit DB creation when database is absent.
- **Summarizer Quota Optimization:** Shared `max_summarize_per_run` budget across announcements and unsubmitted assignments, plus accurate `PARTIAL_SUCCESS` status reporting in `sync_runs`.

### Security
- Ignored `data/*.db.*`, `data/*.bak`, and `data/sync.lock` in `.gitignore`, silenced `httpx`/`httpcore` token URL logging, and prevented background `pythonw.exe` runs from hanging on interactive Google OAuth browser prompts.

## [1.0.0] - 2026-12-09

### Added
- **Milestone 1 — Foundation & Canvas LMS Collector:**
  - Typed YAML + `.env` loader (`src/config.py`) with Windows 11 `pathlib.Path` support and `pythonw.exe`-safe rotating logging (`src/logger.py`).
  - SQLite Single Source of Truth (`src/storage/db.py`) with versioned migrations and idempotent upserts.
  - Canvas Personal Access Token authentication (`src/collectors/lms_auth.py`) with upfront `/api/v1/users/self` validation (`AUTH_EXPIRED`) and graceful per-course `401`/`403` permission handling.
  - Course collector (`src/collectors/lms_sync.py`) supporting `only_favorites`, `exclude_name_prefixes`, emoji stripping, Windows filename sanitization, and fallback file discovery via modules and announcement attachments.
- **Milestone 2 — Google Workspace & Obsidian Dashboard:**
  - Google Calendar sync (`src/collectors/gcal_sync.py`) to a dedicated `"LMS Deadlines"` secondary calendar with `[DONE]` status updates and daily busy-block retrieval.
  - Read-only Gmail academic email collector (`src/collectors/gmail_sync.py`) backed by SQLite `emails` (migration v2).
  - Atomic Obsidian `LMS_Dashboard.md` generator (`src/storage/obsidian.py`) preserving all user notes.
- **Milestone 3 — Document Parser, Gemini Summarizer, Planner & MCP Server:**
  - Multi-format extractor (`src/processors/doc_parser.py`) for `.pdf`, `.docx`, and `.pptx` with SHA-256 text caching and graceful `.hwp`/`.xlsx`/`.zip` skipping.
  - Gemini Vietnamese summarizer (`src/processors/summarizer.py`) using `gemini-3.5-flash-lite` with configurable `4.5s` inter-request delay and resumable `429` exponential backoff (`15s -> 30s -> 60s`).
  - KST Daily Planner (`src/agent/planner.py`) and Markdown system prompts (`src/agent/prompts/`).
  - Local read-only stdio MCP server (`src/agent/mcp_server.py`) exposing 7 grounded tools.
- **Milestone 4 — Telegram Bot, Proactive Alerts & Windows Automation:**
  - Whitelisted Telegram bot (`src/bot/telegram_bot.py`, `scripts/run_bot.py`) with `/today`, `/deadlines`, `/brief`, `/sync`, grounded Q&A, and PID lock (`data/bot.lock`).
  - Standalone proactive notifier (`src/bot/notifier.py`) using `notified_at` (migration v3) for idempotent alerts.
  - Windows Task Scheduler scripts (`scripts/install_tasks.ps1`, `scripts/uninstall_tasks.ps1`) using `pythonw.exe`.
