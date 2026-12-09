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
  - Syncs favorite/active semester courses, assignments (converted to `Asia/Seoul`), announcements, and course files from `/files`, `/modules`, and announcement attachments.
  - Handles per-course restricted `/files` tabs (`HTTP 401`/`403` permission denied) gracefully via fallback discovery while failing fast with `AUTH_EXPIRED` on invalid tokens.
  - Sanitizes Windows NTFS folder/file names (stripping emojis and illegal characters) and downloads materials idempotently into `<ObsidianVault>/02-Areas/<Course>/materials/`.
- **Google Calendar & Gmail Sync:**
  - Upserts assignment deadlines into a dedicated secondary calendar (`"LMS Deadlines"`), prefixing completed items with `[DONE]` and updating moved deadlines without creating duplicates.
  - Reads busy blocks across selected calendars for daily time-blocking.
  - Syncs unread/important university emails in read-only mode (`gmail.readonly`) into SQLite.
- **Obsidian PARA Isolation:**
  - Atomically generates/updates **only** `<ObsidianVault>/LMS_Dashboard.md` with overdue/upcoming deadlines, top 20 announcements (with urgent flags and AI summaries), Obsidian wikilinks to downloaded materials, and sync metadata. User notes are never modified.
- **Document Parser & Gemini AI Summarizer:**
  - Extracts text from `.pdf` (capped at `max_pdf_pages_for_ai`), `.docx`, and `.pptx` into `data/extracted_text/` with SHA-256 hash delta caching (gracefully skipping `.hwp`/`.hwpx`/`.xlsx`/`.zip`).
  - Summarizes Korean/English announcements and assignment descriptions into structured Vietnamese summaries (`Yêu cầu cốt lõi`, grounded `Hạn chót` from SQLite, `Việc cần làm tiếp theo`) using `gemini-3.5-flash-lite` with configurable inter-request delay and resumable `429` exponential backoff.
- **KST Daily Planner & Local MCP Server:**
  - Computes real KST free time blocks between calendar events (`09:00`–`22:00`) and generates grounded **Morning Briefs** and **Evening Reviews** stored in `daily_briefs`.
  - Exposes 7 strictly read-only, grounded tools over stdio via `src/agent/mcp_server.py`.
- **Telegram Bot, Proactive Alerts & Windows 11 Automation:**
  - Standalone `--notify` alerts for new urgent announcements, `<48h` pending assignments, and unread important emails (`notified_at` guarantees zero duplicate alerts).
  - Whitelisted Telegram bot (`TELEGRAM_ALLOWED_CHAT_ID`) with `/today`, `/deadlines`, `/brief`, `/sync`, grounded Vietnamese Q&A, and a PID lock (`data/bot.lock`) preventing `409 Conflict`.
  - Windowless `pythonw.exe` background scheduling via Windows Task Scheduler (`scripts/install_tasks.ps1`).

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
│   ├── logger.py                  # Rotating file logger safe for pythonw.exe
│   ├── collectors/
│   │   ├── lms_auth.py            # Canvas Bearer token auth & 401/403 verification
│   │   ├── lms_sync.py            # Canvas courses, assignments, announcements, files
│   │   ├── gcal_sync.py           # Google Calendar deadline upsert & date lookup
│   │   └── gmail_sync.py          # Read-only Gmail academic email collector
│   ├── processors/
│   │   ├── doc_parser.py          # PDF/DOCX/PPTX text extractor + SHA-256 cache
│   │   └── summarizer.py          # Gemini Vietnamese summarizer with 429 backoff
│   ├── storage/
│   │   ├── db.py                  # SQLite SSOT schema, migrations v1-v3, upserts
│   │   └── obsidian.py            # Atomic LMS_Dashboard.md generator
│   ├── agent/
│   │   ├── prompts/               # System prompts (.md) for summarizer, planner, Q&A
│   │   ├── planner.py             # KST free-block calculation + Morning/Evening briefs
│   │   └── mcp_server.py          # Local read-only MCP stdio server (7 tools)
│   └── bot/
│       ├── notifier.py            # Standalone proactive Telegram alerts
│       └── telegram_bot.py        # Whitelisted bot handlers & PID lock
└── tests/                         # Pytest unit & integration suite (45 tests)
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
   .\.venv\Scripts\python.exe scripts\run_sync.py --only gcal
   .\.venv\Scripts\python.exe scripts\run_sync.py --only gmail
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
| `python scripts/run_sync.py --brief morning [--send-telegram]` | Generate (and optionally push) today's Morning Brief |
| `python scripts/run_sync.py --brief evening [--send-telegram]` | Generate (and optionally push) today's Evening Review |
| `python scripts/run_bot.py` | Start interactive Telegram bot (PID-locked via `data/bot.lock`) |

---

## Telegram Bot Commands

| Command / Input | Behavior |
| --- | --- |
| `/start`, `/help` | Display command menu |
| `/today` | Today's KST calendar events + overdue/due-today deadlines |
| `/deadlines` | Overdue and next 7 days assignments |
| `/brief` | Morning Brief (before 17:00 KST) or Evening Review (from 17:00 KST) |
| `/sync` | Trigger full background sync pipeline and report summary |
| *Plain text* | Grounded Q&A over SQLite deadlines, announcements, emails, schedule, and course materials |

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
| `AIManager_Sync` | Every 2 hours (`08:00`–`22:00` daily) | `scripts\run_sync.py --notify` |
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
