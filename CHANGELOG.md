# Changelog

All notable changes to **Personal AI Manager** are documented in this file.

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
