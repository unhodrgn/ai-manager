# Security & Privacy Policy

## Secret Management
- All credentials and API tokens **must** reside exclusively in local, gitignored files:
  - `config/.env` (`LMS_ACCESS_TOKEN`, `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`)
  - `config/google_credentials.json` (Google OAuth2 Desktop client configuration)
  - `config/google_token.json` (OAuth2 user refresh/access token)
- Local configuration (`config/settings.yaml`, which stores personal filesystem paths such as `paths.obsidian_vault`), runtime data (`data/state.db*`, `data/extracted_text/`, `data/bot.lock`), and log files (`logs/*.log*`) are excluded via `.gitignore`.
- Before pushing to a public GitHub repository, always run `git status` and verify only `config/.env.example` and `config/settings.example.yaml` are tracked under `config/`.

## Access Control & Isolation
- **Telegram Bot Whitelist:** Every incoming Telegram command and free-text message is checked against `TELEGRAM_ALLOWED_CHAT_ID`. Unauthorized chat IDs are logged and ignored without invoking Gemini or reading SQLite.
- **Obsidian Vault Safety:** The system writes only to `02-Areas/<CourseName>/materials/` and `LMS_Dashboard.md` (via atomic `os.replace`). Existing user notes are never modified or deleted.
- **Google Scopes:** Gmail integration requests read-only scope (`https://www.googleapis.com/auth/gmail.readonly`), and Calendar deadlines are isolated in a secondary `"LMS Deadlines"` calendar.

## Reporting a Vulnerability
If you discover a security issue, please open a private security advisory on the repository rather than posting credentials or logs in public issues.
