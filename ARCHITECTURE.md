# Personal AI Manager — Architecture

## 1. Overview & Target Environment

**Personal AI Manager** is a production-grade personal productivity system built for **Windows 11**. It collects academic and personal context from Canvas LMS, Google Calendar, and Gmail, extracts course material text, summarizes updates and plans days with Gemini AI, serves a local read-only MCP server, delivers updates to Obsidian and Telegram, and runs unattended via Windows Task Scheduler.

### Core Constraints
- **Target OS:** Windows 11 only (PowerShell 5.1+, `pathlib.Path` everywhere, compatible with windowless `pythonw.exe` execution under Windows Task Scheduler where `sys.stdout` / `sys.stderr` may be `None`).
- **Obsidian PARA Isolation:** The Obsidian vault uses a PARA folder layout (`00-Inbox`, `02-Areas`, etc.). The system **only** writes to `LMS_Dashboard.md` (via atomic `os.replace`) and downloads course materials into `02-Areas/<CourseName>/materials/`. User-written notes are never modified.
- **SQLite Single Source of Truth (SSOT) & Idempotency:** `data/state.db` tracks all sync, parse, summary, calendar, and notification state. Re-running pipelines never duplicates DB rows, re-downloads unchanged files, creates duplicate Google Calendar events, re-summarizes unchanged text, or sends duplicate Telegram alerts.
- **Secret Isolation:** All secrets live in gitignored files (`config/.env`, `config/google_credentials.json`, `config/google_token.json`) and never in source code or tracked templates.
- **Resilient LMS Auth, Google OAuth & Rate-Limit Handling:**
  - Upfront `/api/v1/users/self` check fails fast with `AUTH_EXPIRED` on invalid tokens (`401`/`403`), while per-course restricted `/files` tabs (`401`/`403` permission denied) log a `WARNING` and fall back to `/modules` and announcement attachments.
  - Background Google OAuth runs (`pythonw.exe` / non-TTY) never hang on browser login; expired/revoked tokens raise `GoogleAuthExpiredError` and emit a cooldown-throttled Telegram system alert.
  - Gemini calls share a common retry helper (`src/processors/gemini_client.py`) covering `429` (`15s -> 30s -> 60s`) and transient `500`/`502`/`503`/`504`/timeout errors (`5s -> 10s -> 20s`); summarization persists each item immediately and enforces a shared per-run budget.
  - Cross-process atomic PID locks (`src/locks.py`) prevent overlapping `run_sync.py` / `/sync` runs (`data/sync.lock`) and duplicate Telegram bot polling (`data/bot.lock`), with `create_time` checks protecting against Windows PID reuse after reboot.

---

## 2. Directory Layout

```text
ai-manager/
├── .github/workflows/ci.yml       # Windows CI (ruff + pytest + PowerShell syntax check)
├── .gitattributes                 # Normalized cross-platform line endings
├── ARCHITECTURE.md
├── CHANGELOG.md
├── LICENSE
├── README.md
├── SECURITY.md
├── pyproject.toml
├── requirements.txt
├── .gitignore
├── config/
│   ├── settings.example.yaml      # Public configuration template
│   ├── settings.yaml              # Local configuration (gitignored)
│   ├── .env.example               # Secret template (copy to config/.env)
│   ├── .env                       # Local secrets (gitignored)
│   ├── google_credentials.json    # Google OAuth2 Desktop client (gitignored)
│   └── google_token.json          # Google OAuth2 token cache (gitignored)
├── src/
│   ├── __init__.py
│   ├── config.py                  # Settings loader, dotenv integration, Path resolution
│   ├── locks.py                   # Atomic PID locks (bot.lock, sync.lock) with PID-reuse guard
│   ├── logger.py                  # Rotating file logger safe for pythonw.exe
│   ├── collectors/
│   │   ├── __init__.py
│   │   ├── lms_auth.py            # Canvas Bearer token auth & /users/self check
│   │   ├── lms_sync.py            # Canvas courses, assignments, announcements, files
│   │   ├── gcal_sync.py           # Batch "LMS Deadlines" calendar sync, orphan cleanup & date queries
│   │   └── gmail_sync.py          # Read-only Gmail academic email collector
│   ├── processors/
│   │   ├── __init__.py
│   │   ├── doc_parser.py          # PDF/DOCX/PPTX/XLSX/HWPX/CSV/IPYNB/Text extractor + SHA-256 cache
│   │   ├── gemini_client.py       # Shared Gemini client + 429/5xx exponential backoff helper
│   │   └── summarizer.py          # Gemini Vietnamese summarizer + shared run budget
│   ├── storage/
│   │   ├── __init__.py
│   │   ├── db.py                  # SQLite SSOT schema, migrations v1-v3, upserts
│   │   └── obsidian.py            # Atomic LMS_Dashboard.md generator
│   ├── agent/
│   │   ├── __init__.py
│   │   ├── mcp_server.py          # Local read-only MCP stdio server (7 tools + keyword search)
│   │   ├── planner.py             # KST free-block calculator (mid-day clamped) & Morning/Evening briefs
│   │   └── prompts/
│   │       ├── summarizer.md      # Vietnamese announcement/assignment summarizer prompt
│   │       ├── morning_brief.md   # Grounded Morning Brief prompt
│   │       ├── evening_review.md  # Grounded Evening Review prompt
│   │       └── telegram_qa.md     # Grounded Telegram text & voice Q&A prompt
│   └── bot/
│       ├── __init__.py
│       ├── notifier.py            # Proactive HTML Telegram push alerts, digests & system alerts
│       └── telegram_bot.py        # Whitelisted interactive bot (text + voice/audio)
├── scripts/
│   ├── run_sync.py                # CLI for lms, gcal, gmail, parse, summarize, obsidian, notify, brief
│   ├── run_bot.py                 # Entrypoint for Telegram bot with data/bot.lock
│   ├── install_tasks.ps1          # Register 4 Windows Scheduled Tasks (pythonw.exe)
│   └── uninstall_tasks.ps1        # Unregister all 4 Windows Scheduled Tasks
├── data/                          # SQLite DB, extracted text cache, bot.lock (gitignored)
├── logs/                          # Rotating logs (logs/app.log, gitignored)
└── tests/                         # Pytest unit and integration test suite
```

---

## 3. Data Flow Architecture

```mermaid
flowchart LR
    LMS["Canvas LMS API"] -->|lms_auth + lms_sync| DB[("SQLite SSOT\ndata/state.db")]
    GCal["Google Calendar"] <-->|gcal_sync| DB
    Gmail["Gmail (read-only)"] -->|gmail_sync| DB

    LMS -->|New/Updated Materials| VaultFiles["Obsidian Vault\n02-Areas/<Course>/materials/"]
    VaultFiles -->|doc_parser| TextCache["Text Cache\ndata/extracted_text/"]
    TextCache --> MCP["Local MCP Server\nstdio"]
    DB <-->|Summarizer & Planner| Gemini["Gemini API\ngemini-3.5-flash-lite"]

    DB -->|Atomic Write| Dashboard["Obsidian Vault\nLMS_Dashboard.md"]
    DB -->|Proactive & Interactive| Telegram["Telegram Bot\n+ Notifier"]
    Scheduler["Windows Task Scheduler\npythonw.exe"] -->|Triggers| Scripts["scripts/run_sync.py\nscripts/run_bot.py"]
    Scripts --> DB
```

---

## 4. SQLite Schema (`data/state.db`)

All tables and columns are managed via versioned migrations (`schema_migrations` v1–v3) in `src/storage/db.py`:

- **`courses`**:
  `id TEXT PRIMARY KEY, code TEXT, name TEXT, term TEXT, local_folder_path TEXT, is_active INTEGER`
- **`assignments`**:
  `id TEXT PRIMARY KEY, course_id TEXT, title TEXT, due_at TEXT, submitted INTEGER, html_url TEXT, gcal_event_id TEXT, description_raw TEXT, description_summary TEXT, last_updated TEXT, notified_at TEXT`
- **`announcements`**:
  `id TEXT PRIMARY KEY, course_id TEXT, title TEXT, posted_at TEXT, raw_text TEXT, ai_summary TEXT, is_urgent INTEGER, notified INTEGER, notified_at TEXT`
- **`materials`**:
  `id TEXT PRIMARY KEY, course_id TEXT, file_name TEXT, remote_url TEXT, local_path TEXT, remote_updated_at TEXT, extracted_text_hash TEXT, downloaded_at TEXT`
- **`emails`** *(v2)*:
  `id TEXT PRIMARY KEY, sender TEXT, subject TEXT, received_at TEXT, snippet TEXT, is_unread INTEGER, fetched_at TEXT, notified_at TEXT`
- **`daily_briefs`**:
  `date TEXT PRIMARY KEY, morning_plan_md TEXT, evening_review_md TEXT, created_at TEXT`
- **`sync_runs`**:
  `id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, status TEXT, message TEXT, started_at TEXT, finished_at TEXT`

### Key Indexes
- `idx_assignments_course_id` on `assignments(course_id)`
- `idx_assignments_due_at` on `assignments(due_at)`
- `idx_assignments_notified_at` on `assignments(notified_at)`
- `idx_announcements_course_id` on `announcements(course_id)`
- `idx_announcements_posted_at` on `announcements(posted_at)`
- `idx_announcements_notified_at` on `announcements(notified_at)`
- `idx_materials_course_id` on `materials(course_id)`
- `idx_emails_received_at` on `emails(received_at DESC)`
- `idx_emails_is_unread` on `emails(is_unread)`
- `idx_emails_notified_at` on `emails(notified_at)`
- `idx_sync_runs_source_started` on `sync_runs(source, started_at DESC)`

---

## 5. Completed Milestones

1. **Milestone 1 — Foundation & LMS Collector (Completed):**
   - Windows 11 `pathlib` config loader, `pythonw.exe`-safe rotating logger, SQLite SSOT schema/upserts, Canvas token auth, and idempotent LMS course/assignment/announcement/material sync.
2. **Milestone 2 — Google Workspace & Obsidian Dashboard (Completed):**
   - `gcal_sync.py` secondary calendar sync + daily schedule reader, `gmail_sync.py` read-only email collector, and atomic `obsidian.py` `LMS_Dashboard.md` generator.
3. **Milestone 3 — Document Parser, Gemini Intelligence & MCP Server (Completed):**
   - `doc_parser.py` (`.pdf`/`.docx`/`.pptx` + SHA-256 cache), `summarizer.py` (`gemini-3.5-flash-lite` Vietnamese summaries + `4.5s` pacing + `429` backoff), `planner.py` (KST free-block Morning Brief & Evening Review), and local read-only `mcp_server.py`.
4. **Milestone 4 — Telegram Interface & Windows Automation (Completed):**
   - Standalone proactive alerts (`notifier.py` + `notified_at` idempotency), whitelisted Telegram bot (`telegram_bot.py` + `run_bot.py` with `data/bot.lock`), and Windows Task Scheduler automation (`install_tasks.ps1` / `uninstall_tasks.ps1`).
