"""Read-only Gmail collector for university/academic announcements and updates."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

from src.collectors.gcal_sync import GOOGLE_SCOPES, load_google_credentials
from src.config import Settings
from src.storage.db import Database

logger = logging.getLogger(__name__)


@dataclass
class GmailSyncSummary:
    """Structured summary of a Gmail sync run."""

    status: str = "SUCCESS"
    dry_run: bool = False
    messages_seen: int = 0
    emails_upserted: int = 0
    emails_skipped: int = 0
    planned_actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def build_gmail_query(
    sender_domains: tuple[str, ...] | list[str],
    keywords: tuple[str, ...] | list[str],
    lookback_days: int = 30,
) -> str:
    """Build a Gmail search query for recent unread/important academic messages."""
    parts = [f"newer_than:{int(lookback_days)}d", "(is:unread OR is:important)"]

    or_clauses: list[str] = []
    for domain in sender_domains:
        cleaned = str(domain).strip().lstrip("@")
        if cleaned:
            or_clauses.append(f"from:{cleaned}")

    for kw in keywords:
        cleaned = str(kw).strip()
        if cleaned:
            or_clauses.append(f'"{cleaned}"' if " " in cleaned else cleaned)

    if or_clauses:
        parts.append(f"({' OR '.join(or_clauses)})")

    return " ".join(parts)


def _parse_received_at(
    internal_date_ms: str | int | None,
    date_header: str | None,
    tz_name: str,
) -> str | None:
    target_tz = ZoneInfo(tz_name)
    if internal_date_ms is not None and str(internal_date_ms).strip():
        try:
            ms = int(internal_date_ms)
            dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
            return dt.astimezone(target_tz).isoformat()
        except (TypeError, ValueError, OSError):
            pass

    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(target_tz).isoformat()
        except (TypeError, ValueError):
            pass

    return None


class GmailSyncer:
    """Fetches recent matching Gmail messages in read-only mode into SQLite."""

    def __init__(
        self,
        settings: Settings,
        db: Database | None,
        service: Any | None = None,
        interactive_auth: bool | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self._service = service
        self._interactive_auth = interactive_auth

    def _get_service(self) -> Any:
        if self._service is None:
            from googleapiclient.discovery import build

            creds = load_google_credentials(
                credentials_path=self.settings.paths.google_credentials,
                token_path=self.settings.paths.google_token,
                scopes=GOOGLE_SCOPES,
                interactive=self._interactive_auth,
            )
            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def sync(self, dry_run: bool = False) -> GmailSyncSummary:
        """Query Gmail for matching recent emails and upsert into SQLite."""
        summary = GmailSyncSummary(dry_run=dry_run)
        run_id: int | None = None

        if not dry_run:
            if self.db is None:
                raise ValueError("Database instance is required when dry_run=False.")
            self.db.initialize()
            run_id = self.db.start_sync_run("gmail")

        try:
            service = self._get_service()
            query = build_gmail_query(
                sender_domains=self.settings.google.gmail_sender_domains,
                keywords=self.settings.google.gmail_keywords,
                lookback_days=self.settings.google.gmail_lookback_days,
            )
            max_results = max(1, self.settings.google.gmail_max_results)

            message_refs: list[dict[str, Any]] = []
            page_token: str | None = None
            while len(message_refs) < max_results:
                remaining = max_results - len(message_refs)
                resp = (
                    service.users()
                    .messages()
                    .list(
                        userId="me",
                        q=query,
                        maxResults=min(remaining, 100),
                        pageToken=page_token,
                    )
                    .execute()
                )
                batch = resp.get("messages") or []
                message_refs.extend(batch)
                page_token = resp.get("nextPageToken")
                if not page_token or not batch:
                    break

            tz_name = self.settings.app.timezone
            fetched_at = datetime.now(ZoneInfo(tz_name)).isoformat()

            for ref in message_refs[:max_results]:
                msg_id = str(ref.get("id") or "").strip()
                if not msg_id:
                    continue

                msg = (
                    service.users()
                    .messages()
                    .get(
                        userId="me",
                        id=msg_id,
                        format="metadata",
                        metadataHeaders=["From", "Subject", "Date"],
                    )
                    .execute()
                )
                summary.messages_seen += 1

                payload = msg.get("payload") or {}
                headers_list = payload.get("headers") or []
                header_map = {
                    str(h.get("name") or "").lower(): str(h.get("value") or "").strip()
                    for h in headers_list
                    if isinstance(h, dict)
                }

                sender = header_map.get("from") or None
                subject = header_map.get("subject") or "(No subject)"
                received_at = _parse_received_at(
                    msg.get("internalDate"),
                    header_map.get("date"),
                    tz_name,
                )
                snippet = str(msg.get("snippet") or "").strip() or None
                labels = set(msg.get("labelIds") or [])
                is_unread = 1 if "UNREAD" in labels else 0

                if dry_run:
                    existing = self.db.get_email(msg_id) if self.db is not None else None
                    if existing is None or int(existing["is_unread"] or 0) != is_unread:
                        summary.emails_upserted += 1
                        summary.planned_actions.append(
                            f"[GMAIL] Sync '{subject}' from '{sender or 'unknown'}'"
                        )
                    else:
                        summary.emails_skipped += 1
                else:
                    assert self.db is not None
                    outcome = self.db.upsert_email(
                        email_id=msg_id,
                        sender=sender,
                        subject=subject,
                        received_at=received_at,
                        snippet=snippet,
                        is_unread=is_unread,
                        fetched_at=fetched_at,
                    )
                    if outcome in {"inserted", "updated"}:
                        summary.emails_upserted += 1
                    else:
                        summary.emails_skipped += 1

            if not dry_run and self.db is not None and run_id is not None:
                msg = (
                    f"seen={summary.messages_seen}, "
                    f"upserted={summary.emails_upserted}, "
                    f"skipped={summary.emails_skipped}"
                )
                self.db.finish_sync_run(run_id, "SUCCESS", msg)

            logger.info(
                "Gmail sync completed (dry_run=%s): seen=%d, upserted=%d, skipped=%d",
                dry_run,
                summary.messages_seen,
                summary.emails_upserted,
                summary.emails_skipped,
            )
            return summary

        except Exception as exc:
            summary.status = "FAILED"
            summary.errors.append(str(exc))
            if not dry_run and self.db is not None and run_id is not None:
                self.db.finish_sync_run(run_id, "FAILED", str(exc))
            raise
