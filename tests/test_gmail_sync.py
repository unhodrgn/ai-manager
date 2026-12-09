"""Unit tests for read-only Gmail synchronization."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.collectors.gmail_sync import GmailSyncer, build_gmail_query
from src.config import AppSettings, GoogleSettings, LMSSettings, PathsSettings, Settings
from src.storage.db import Database


class _Exec:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def execute(self) -> Any:
        return self._payload


class FakeGmailService:
    """In-memory mock of Gmail v1 API."""

    def __init__(self, messages: dict[str, dict[str, Any]]) -> None:
        self.messages = messages
        self.last_query: str | None = None

    def users(self) -> Any:
        parent = self

        class _Users:
            def messages(self) -> Any:
                class _Messages:
                    def list(
                        self,
                        userId: str,
                        q: str = "",
                        maxResults: int = 50,
                        pageToken: str | None = None,
                    ) -> _Exec:
                        parent.last_query = q
                        refs = [{"id": mid} for mid in parent.messages]
                        return _Exec({"messages": refs[:maxResults]})

                    def get(
                        self,
                        userId: str,
                        id: str,
                        format: str = "metadata",
                        metadataHeaders: list[str] | None = None,
                    ) -> _Exec:
                        return _Exec(parent.messages[id])

                return _Messages()

        return _Users()


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        app=AppSettings(
            timezone="Asia/Seoul",
            log_level="INFO",
            log_file=tmp_path / "logs" / "app.log",
            log_max_bytes=1024 * 1024,
            log_backup_count=2,
        ),
        paths=PathsSettings(
            obsidian_vault=tmp_path / "SecondBrain",
            obsidian_areas_dir="02-Areas",
            obsidian_dashboard_file="LMS_Dashboard.md",
            database=tmp_path / "data" / "state.db",
            google_credentials=tmp_path / "config" / "google_credentials.json",
            google_token=tmp_path / "config" / "google_token.json",
        ),
        lms=LMSSettings(
            base_url="https://canvas.ssu.ac.kr",
            request_timeout_seconds=10,
            per_page=100,
            announcements_lookback_days=180,
            download_materials=True,
            max_file_size_mb=50,
            allowed_extensions=(".pdf",),
        ),
        google=GoogleSettings(
            gmail_sender_domains=("ssu.ac.kr",),
            gmail_keywords=("과제", "exam"),
            gmail_lookback_days=30,
            gmail_max_results=50,
        ),
    )


def test_build_gmail_query_format() -> None:
    query = build_gmail_query(["ssu.ac.kr"], ["과제", "midterm exam"], lookback_days=14)
    assert "newer_than:14d" in query
    assert "(is:unread OR is:important)" in query
    assert "from:ssu.ac.kr" in query
    assert "과제" in query
    assert '"midterm exam"' in query


def test_gmail_sync_fetches_and_upserts_idempotently(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake_messages = {
        "m1": {
            "id": "m1",
            "internalDate": "1796803200000",  # UTC ms
            "snippet": "Please submit your report",
            "labelIds": ["INBOX", "UNREAD"],
            "payload": {
                "headers": [
                    {"name": "From", "value": "Prof Kim <kim@ssu.ac.kr>"},
                    {"name": "Subject", "value": "[과제] Final Report"},
                    {"name": "Date", "value": "Wed, 09 Dec 2026 08:00:00 +0000"},
                ]
            },
        }
    }
    fake_service = FakeGmailService(fake_messages)

    with Database(settings.paths.database) as db:
        syncer = GmailSyncer(settings, db=db, service=fake_service)

        s1 = syncer.sync(dry_run=False)
        assert s1.messages_seen == 1
        assert s1.emails_upserted == 1
        assert fake_service.last_query is not None
        assert "from:ssu.ac.kr" in fake_service.last_query

        row = db.get_email("m1")
        assert row is not None
        assert row["sender"] == "Prof Kim <kim@ssu.ac.kr>"
        assert row["subject"] == "[과제] Final Report"
        assert row["is_unread"] == 1
        assert row["received_at"].endswith("+09:00")

        # Re-run unchanged -> skipped
        s2 = syncer.sync(dry_run=False)
        assert s2.emails_upserted == 0
        assert s2.emails_skipped == 1

        # Mark read on server -> updates DB row
        fake_messages["m1"]["labelIds"] = ["INBOX"]
        s3 = syncer.sync(dry_run=False)
        assert s3.emails_upserted == 1
        assert db.get_email("m1")["is_unread"] == 0
