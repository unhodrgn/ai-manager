# Personal AI Manager

[![Windows CI](https://github.com/unhodrgn/ai-manager/actions/workflows/ci.yml/badge.svg)](https://github.com/unhodrgn/ai-manager/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform: Windows 11](https://img.shields.io/badge/Platform-Windows%2011-0078D4?logo=windows11&logoColor=white)](https://www.microsoft.com/windows)
[![Storage: SQLite](https://img.shields.io/badge/Storage-SQLite%20SSOT-003B57?logo=sqlite&logoColor=white)](https://sqlite.org/)
[![AI: Gemini](https://img.shields.io/badge/AI-Gemini%203.5%20Flash--Lite-8E75B2?logo=googlegemini&logoColor=white)](https://ai.google.dev/)
[![MCP: Ready](https://img.shields.io/badge/MCP-Stdio%20Server-111111)](https://modelcontextprotocol.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

A production-grade, Windows 11 personal academic productivity system that unifies **Canvas LMS**, **Google Calendar**, **Gmail**, **Obsidian**, **Gemini AI**, **Model Context Protocol (MCP)**, and **Telegram** around an idempotent SQLite Single Source of Truth (`data/state.db`).

---

## Key Features

- **Canvas LMS Collector (Token Auth):**
  - Syncs favorite/active semester courses, online assignments (filtering out `none`/`not_graded`/`on_paper` placeholders and converting to `Asia/Seoul`), announcements, and course files from `/files`, `/modules`, and announcement attachments.
  - Handles per-course restricted `/files` tabs (`HTTP 401`/`403` permission denied) gracefully via fallback discovery while failing fast with `AUTH_EXPIRED` on invalid tokens.
  - Sanitizes Windows NTFS folder/file names (stripping emojis and illegal characters), enforces streaming size limits, and downloads materials idempotently into `<ObsidianVault>/02-Areas/<Course>/materials/`.
- **Google Calendar & Gmail Sync:**
  - Batch-syncs assignment deadlines into a dedicated secondary calendar (`"LMS Deadlines"`) without N+1 API calls, prefixing completed items with `[DONE]`, updating moved deadlines, and cleaning up orphan LMS-managed events.
  - Reads busy blocks across selected calendars for daily time-blocking, and guards background `pythonw.exe` runs against hanging on expired OAuth tokens (re-authorize explicitly via `--auth-google`).
  - Syncs unread/important university emails in read-only mode (`gmail.readonly`) into SQLite.
- **Obsidian PARA Isolation:**
  - Atomically generates/updates **only** `<ObsidianVault>/LMS_Dashboard.md` in an urgency-first, present/future view (`show_overdue: false`, `urgent_within_hours: 48`, `recent_items_days: 7`) with remaining-time tags, recent announcements & emails, Obsidian wikilinks to downloaded materials, and sync metadata. User notes are never modified.
- **Document Parser & Gemini AI Summarizer:**
  - Extracts text from `.pdf` (capped at `max_pdf_pages_for_ai`), `.docx`, `.pptx`, `.xlsx`, `.hwpx`, `.csv`, `.ipynb`, `.txt`, `.md`, and `.py` into `data/extracted_text/` with SHA-256 hash delta caching (gracefully skipping legacy binary `.hwp`/`.zip`).
  - Summarizes Korean/English announcements and open assignments into structured Vietnamese summaries (`Yêu cầu cốt lõi`, grounded `Hạn chót` from SQLite, `Việc cần làm tiếp theo`) using `gemini-3.5-flash-lite` with a shared per-run budget, configurable inter-request delay, and exponential backoff for both `429` and transient `5xx`/timeout errors.
- **KST Daily Planner & Local MCP Server:**
  - Computes real remaining KST free time blocks between calendar events (`09:00`–`22:00`, clamped to current time mid-day) and generates grounded **Morning Briefs** and **Evening Reviews** stored in `daily_briefs`.
  - Exposes 7 strictly read-only, grounded tools over stdio via `src/agent/mcp_server.py` with keyword-scored material search.
- **Telegram Bot, Voice Q&A, Proactive Alerts & Windows 11 Automation:**
  - Standalone `--notify` alerts with HTML formatting, burst digest grouping (4+ items), per-item fault isolation, `notified_at` idempotency, and cooldown-throttled system alerts when Canvas or Google OAuth tokens expire.
  - Whitelisted Telegram bot (`TELEGRAM_ALLOWED_CHAT_ID`) with `/today`, `/deadlines`, `/brief`, `/sync`, grounded Vietnamese text & **voice/audio** Q&A, generous timeouts + `bootstrap_retries=-1`, and atomic PID-reuse-safe locks (`data/bot.lock`, `data/sync.lock`).
  - Windowless `pythonw.exe` background scheduling via Windows Task Scheduler (`scripts/install_tasks.ps1`) synced 15 minutes before Morning Brief (`07:15`) and Evening Review (`21:15`).

---

## Architecture

```mermaid
flowchart LR
    LMS["Canvas LMS API"] -->|lms_sync| DB[("SQLite SSOT\ndata/state.db")]
    GCal["Google Calendar"] <-->|gcal_sync| DB
    Gmail["Gmail (read-only)"] -->|gmail_sync| DB

    LMS -->|Materials| VaultFiles["Obsidian Vault\n02-Areas/<Course>/materials/"]
    VaultFiles -->|doc_parser| Cache["Extracted Text\ndata/extracted_text/"]
    Cache --> MCP["Local MCP Server\nstdio"]
    DB <-->|Summarizer & Planner| Gemini["Gemini API\ngemini-3.5-flash-lite"]

    DB -->|Atomic Write| Dashboard["Obsidian Vault\nLMS_Dashboard.md"]
    DB -->|Proactive & Interactive| Telegram["Telegram Bot\n+ Notifier"]
    Scheduler["Windows Task Scheduler\npythonw.exe"] -->|Triggers| CLI["scripts/run_sync.py\nscripts/run_bot.py"]
    CLI --> DB
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for the complete schema, migrations, and module details.

---

## Tech Stack

| Layer | Technology |
| --- | --- |
| Language & OS | Python 3.10+ on Windows 11 (`pathlib.Path`, `zoneinfo`, `pythonw.exe`) |
| Persistence | SQLite 3 (WAL mode, versioned migrations) |
| LMS & Documents | `requests`, `PyMuPDF` (`pymupdf`), `python-docx`, `python-pptx` |
| Google Workspace | `google-api-python-client`, `google-auth-oauthlib`, `google-auth-httplib2` |
| AI & Agent | `google-genai`, `mcp` (`MCPServer` stdio) |
| Messaging & Tests | `python-telegram-bot` (v21+), `psutil`, `pytest` |

---

## Project Structure

```text
ai-manager/
├── .github/workflows/ci.yml       # Windows CI (pytest + PowerShell syntax check)
├── config/
│   ├── .env.example               # Secret template -> copy to config/.env
│   ├── settings.example.yaml      # Config template -> copy to config/settings.yaml
│   └── settings.yaml              # Local runtime configuration (gitignored)
├── scripts/
│   ├── run_sync.py                # Main CLI for sync, parse, summarize, brief, notify
│   ├── run_bot.py                 # Interactive Telegram bot entrypoint (PID-locked)
│   ├── install_tasks.ps1          # Register 4 Windows Scheduled Tasks
│   └── uninstall_tasks.ps1        # Remove all Windows Scheduled Tasks
├── src/
│   ├── config.py                  # Typed YAML + dotenv configuration loader
│   ├── locks.py                   # Atomic cross-process PID locks (PID-reuse safe)
│   ├── logger.py                  # Rotating file logger safe for pythonw.exe
│   ├── collectors/
│   │   ├── lms_auth.py            # Canvas Bearer token auth & 401/403 verification
│   │   ├── lms_sync.py            # Canvas courses, assignments, announcements, files
│   │   ├── gcal_sync.py           # Batch Google Calendar deadline upsert & orphan cleanup
│   │   └── gmail_sync.py          # Read-only Gmail academic email collector
│   ├── processors/
│   │   ├── doc_parser.py          # PDF/DOCX/PPTX/XLSX/HWPX/CSV/IPYNB/Text extractor + SHA-256 cache
│   │   ├── gemini_client.py       # Shared Gemini client + 429/5xx exponential backoff
│   │   └── summarizer.py          # Gemini Vietnamese summarizer with shared run budget
│   ├── storage/
│   │   ├── db.py                  # SQLite SSOT schema, migrations v1-v3, upserts
│   │   └── obsidian.py            # Atomic LMS_Dashboard.md generator
│   ├── agent/
│   │   ├── prompts/               # System prompts (.md) for summarizer, planner, Q&A
│   │   ├── planner.py             # KST free-block calculation + Morning/Evening briefs
│   │   └── mcp_server.py          # Local read-only MCP stdio server (7 tools)
│   └── bot/
│       ├── notifier.py            # Proactive HTML Telegram alerts, digests & system alerts
│       └── telegram_bot.py        # Whitelisted bot handlers (text + voice/audio)
└── tests/                         # Pytest unit & integration suite (65 tests)
```

---

## Quick Start (Windows 11)

### 1. Create Virtual Environment & Install Dependencies
```powershell
git clone https://github.com/unhodrgn/ai-manager.git
Set-Location ai-manager

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. Configure Secrets (`config/.env`)
```powershell
Copy-Item .\config\.env.example .\config\.env
notepad .\config\.env
```
Fill in:
- `LMS_ACCESS_TOKEN` — Canvas LMS Personal Access Token (`Account -> Settings -> New Access Token`).
- `GEMINI_API_KEY` — Google AI Studio API key.
- `TELEGRAM_BOT_TOKEN` — Token from `@BotFather`.
- `TELEGRAM_ALLOWED_CHAT_ID` — Your numeric Telegram user/chat ID (from `@userinfobot`).

### 3. Configure Paths & Preferences (`config/settings.yaml`)
Copy from the tracked template and update `paths.obsidian_vault` (note: `config/settings.yaml` is gitignored so your local filesystem paths stay private):
```powershell
Copy-Item .\config\settings.example.yaml .\config\settings.yaml
notepad .\config\settings.yaml
```
Set `paths.obsidian_vault` to your Windows Obsidian vault path using single quotes (e.g., `'D:\SecondBrain'`).

### 4. (Optional) Enable Google Calendar & Gmail OAuth2
1. In Google Cloud Console, enable **Google Calendar API** and **Gmail API**.
2. Create an OAuth 2.0 **Desktop app** client and save the JSON to `config/google_credentials.json`.
3. Run once interactively to authorize and cache `config/google_token.json`:
   ```powershell
   .\.venv\Scripts\python.exe scripts\run_sync.py --only gcal --auth-google
   .\.venv\Scripts\python.exe scripts\run_sync.py --only gmail --auth-google
   ```

### 5. Run Dry-Run & First Sync
```powershell
# Preview LMS sync without writing files or DB
.\.venv\Scripts\python.exe scripts\run_sync.py --only lms --dry-run

# Run full pipeline + Telegram alerts
.\.venv\Scripts\python.exe scripts\run_sync.py --notify
```

---

## CLI Reference

| Command | Description |
| --- | --- |
| `python scripts/run_sync.py` | Run full pipeline (`lms -> gcal -> gmail -> parse -> summarize -> obsidian`) |
| `python scripts/run_sync.py --notify` | Full pipeline + push proactive Telegram alerts |
| `python scripts/run_sync.py --only <step>` | Run one stage: `lms`, `gcal`, `gmail`, `parse`, `summarize`, `obsidian`, `notify` |
| `python scripts/run_sync.py --only gcal --auth-google` | Interactively authorize or refresh Google Calendar/Gmail OAuth2 token |
| `python scripts/run_sync.py --brief morning [--send-telegram]` | Generate (and optionally push) today's Morning Brief |
| `python scripts/run_sync.py --brief evening [--send-telegram]` | Generate (and optionally push) today's Evening Review |
| `python scripts/run_bot.py` | Start interactive Telegram bot (PID-locked via `data/bot.lock`) |

---

## Telegram Bot Commands

| Command / Input | Behavior |
| --- | --- |
| `/start`, `/help` | Display command menu |
| `/today` | Urgent `<48h` items, ongoing/upcoming KST calendar events, and future deadlines |
| `/deadlines` | Present & upcoming unsubmitted assignments sorted urgency-first |
| `/brief` | Morning Brief (before 17:00 KST) or Evening Review (from 17:00 KST) |
| `/sync` | Trigger full background sync pipeline (cross-process locked) and report per-stage summary |
| *Plain text / Voice / Audio* | Grounded Vietnamese Q&A over SQLite deadlines, announcements, emails, schedule, and course materials |

---

## Local MCP Server Setup

Connect `src.agent.mcp_server` to Claude Desktop, Cursor, or Antigravity via `stdio`:

```json
{
  "mcpServers": {
    "personal-ai-manager": {
      "command": "D:\\dev\\project\\ai-manager\\.venv\\Scripts\\python.exe",
      "args": ["-m", "src.agent.mcp_server"],
      "cwd": "D:\\dev\\project\\ai-manager",
      "env": {
        "PYTHONPATH": "D:\\dev\\project\\ai-manager",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

Exposed read-only tools: `get_deadlines`, `get_today_schedule`, `get_recent_announcements`, `get_recent_emails`, `search_and_read_material`, `get_morning_brief`, `get_evening_review`.

---

## Windows 11 Background Automation

Register all 4 windowless `pythonw.exe` tasks under your Windows user account (no admin privileges required):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_tasks.ps1
```

| Task Name | Schedule | Action |
| --- | --- | --- |
| `AIManager_Sync` | Every 2 hours (`07:15`–`21:15` daily, 15m before briefs) | `scripts\run_sync.py --notify` |
| `AIManager_MorningBrief` | Daily at `07:30` | `scripts\run_sync.py --brief morning --send-telegram` |
| `AIManager_EveningReview` | Daily at `21:30` | `scripts\run_sync.py --brief evening --send-telegram` |
| `AIManager_TelegramBot` | At user logon | `scripts\run_bot.py` |

To stop and unregister all tasks:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall_tasks.ps1
```

---

## Testing

```powershell
.\.venv\Scripts\pytest.exe -v
```

All external services (Canvas LMS, Google Calendar, Gmail, Gemini API, Telegram Bot API) are fully mocked in `tests/`.

---

## License

Released under the [MIT License](LICENSE). See [SECURITY.md](SECURITY.md) for credential handling practices.
