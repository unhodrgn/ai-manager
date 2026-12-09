"""Unit tests for LMS collector: sanitization, pagination, 401/403, idempotency, dry-run."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
import requests

from src.collectors.lms_auth import AuthExpiredError, LMSAuthManager, LMSAuthSession
from src.collectors.lms_sync import (
    LMSSyncer,
    convert_to_timezone,
    is_non_online_assignment,
    is_submission_completed,
    parse_next_link,
    sanitize_windows_name,
    strip_emojis,
)
from src.config import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    AppSettings,
    LMSSettings,
    PathsSettings,
    Settings,
    load_settings,
)
from src.storage.db import Database


class FakeResponse:
    """Minimal mock of requests.Response for deterministic collector testing."""

    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self._content = content
        self.headers = headers or {"Content-Type": "application/json"}
        self.text = text
        self.closed = False

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("No JSON payload")
        return self._json_data

    def iter_content(self, chunk_size: int = 65536):
        if self._content:
            yield self._content

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def close(self) -> None:
        self.closed = True


class FakeSession:
    """Callable-backed fake requests.Session tracking exact request count."""

    def __init__(self, responder) -> None:
        self.responder = responder
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.headers: dict[str, str] = {}

    def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        timeout: int = 30,
        stream: bool = False,
    ) -> FakeResponse:
        return self.request("GET", url, params=params, timeout=timeout, stream=stream)

    def request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        timeout: int = 30,
        stream: bool = False,
    ) -> FakeResponse:
        self.calls.append((method, url, params))
        return self.responder(method, url, params, stream)


def _make_settings(
    tmp_path: Path,
    *,
    only_favorites: bool = False,
    exclude_name_prefixes: tuple[str, ...] = (),
    include_course_ids: tuple[str, ...] = (),
    exclude_course_ids: tuple[str, ...] = (),
) -> Settings:
    return Settings(
        app=AppSettings(
            timezone="Asia/Seoul",
            log_level="INFO",
            log_file=tmp_path / "logs" / "app.log",
            log_max_bytes=1024 * 1024,
            log_backup_count=2,
        ),
        paths=PathsSettings(
            obsidian_vault=tmp_path / "ObsidianVault",
            obsidian_areas_dir="02-Areas",
            obsidian_dashboard_file="LMS_Dashboard.md",
            database=tmp_path / "data" / "state.db",
        ),
        lms=LMSSettings(
            base_url="https://canvas.ssu.ac.kr",
            request_timeout_seconds=10,
            per_page=100,
            announcements_lookback_days=180,
            download_materials=True,
            max_file_size_mb=50,
            only_favorites=only_favorites,
            exclude_name_prefixes=exclude_name_prefixes,
            include_course_ids=include_course_ids,
            exclude_course_ids=exclude_course_ids,
            allowed_extensions=(".pdf", ".pptx", ".txt"),
        ),
    )


def _make_auth_manager(settings: Settings, fake_session: FakeSession) -> LMSAuthManager:
    manager = LMSAuthManager(settings, token_override="test-token")
    manager.build_session = lambda: LMSAuthSession(  # type: ignore[method-assign]
        session=fake_session,  # type: ignore[arg-type]
    )
    return manager


def test_sanitize_windows_name_rules() -> None:
    assert sanitize_windows_name('CS:101 <Intro> / "AI"?*|') == "CS_101 _Intro_ _ _AI_"
    assert sanitize_windows_name("Lecture\x00\x1f01.pdf", is_file=True) == "Lecture_01.pdf"
    assert sanitize_windows_name("folder...   ", is_file=False) == "folder"
    assert sanitize_windows_name("CON", is_file=False) == "_CON"
    assert sanitize_windows_name("NUL.pdf", is_file=True) == "_NUL.pdf"
    assert sanitize_windows_name("com1.txt", is_file=True) == "_com1.txt"
    assert sanitize_windows_name("운영체제 [01반]: 강의자료.pdf", is_file=True) == "운영체제 [01반]_ 강의자료.pdf"
    assert sanitize_windows_name("///...", is_file=False) == "untitled"

    long_pdf = sanitize_windows_name("A" * 200 + ".pdf", max_length=30, is_file=True)
    assert len(long_pdf) <= 30
    assert long_pdf.endswith(".pdf")


def test_parse_next_link_variants() -> None:
    header = (
        '<https://canvas.ssu.ac.kr/api/v1/courses?page=1&per_page=50>; rel="current", '
        '<https://canvas.ssu.ac.kr/api/v1/courses?page=2&per_page=50>; rel="next", '
        '<https://canvas.ssu.ac.kr/api/v1/courses?page=5&per_page=50>; rel="last"'
    )
    assert (
        parse_next_link(header)
        == "https://canvas.ssu.ac.kr/api/v1/courses?page=2&per_page=50"
    )
    assert (
        parse_next_link("<https://canvas.ssu.ac.kr/api/v1/courses?page=3>; rel=next")
        == "https://canvas.ssu.ac.kr/api/v1/courses?page=3"
    )
    assert parse_next_link('<https://canvas.ssu.ac.kr/api/v1/courses?page=1>; rel="prev"') is None
    assert parse_next_link(None) is None


def test_convert_to_timezone_seoul() -> None:
    assert convert_to_timezone("2026-12-09T00:00:00Z", "Asia/Seoul") == "2026-12-09T09:00:00+09:00"
    assert convert_to_timezone(None, "Asia/Seoul") is None


def test_paginated_fetching_across_three_pages(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    def responder(method: str, url: str, params: dict | None, stream: bool) -> FakeResponse:
        if "page=2" in url:
            return FakeResponse(
                json_data=[{"id": 2}],
                headers={
                    "Content-Type": "application/json",
                    "Link": '<https://canvas.ssu.ac.kr/api/v1/courses?page=3>; rel="next"',
                },
            )
        if "page=3" in url:
            return FakeResponse(json_data=[{"id": 3}])
        return FakeResponse(
            json_data=[{"id": 1}],
            headers={
                "Content-Type": "application/json",
                "Link": '<https://canvas.ssu.ac.kr/api/v1/courses?page=2>; rel="next"',
            },
        )

    fake_session = FakeSession(responder)
    syncer = LMSSyncer(settings, db=None, auth_manager=_make_auth_manager(settings, fake_session))
    syncer._auth_session = syncer.auth_manager.build_session()

    rows = syncer._get_paginated("/api/v1/courses", params={"enrollment_state": "active"})
    assert [r["id"] for r in rows] == [1, 2, 3]
    assert len(fake_session.calls) == 3
    # Query params only sent on page 1; subsequent pages use full Link URL
    assert fake_session.calls[0][2] == {"enrollment_state": "active"}
    assert fake_session.calls[1][2] is None
    assert fake_session.calls[2][2] is None


@pytest.mark.parametrize("status_code", [401, 403])
def test_auth_error_on_users_self_aborts_immediately_without_retries(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, status_code: int
) -> None:
    settings = _make_settings(tmp_path)
    fake_session = FakeSession(
        lambda m, u, p, s: FakeResponse(
            status_code=status_code,
            json_data={"errors": [{"message": "Invalid access token."}]},
        )
    )

    with Database(settings.paths.database) as db:
        syncer = LMSSyncer(settings, db=db, auth_manager=_make_auth_manager(settings, fake_session))
        with caplog.at_level(logging.ERROR):
            with pytest.raises(AuthExpiredError):
                syncer.sync(dry_run=False)

        assert len(fake_session.calls) == 1
        assert fake_session.calls[0][1].endswith("/api/v1/users/self")
        assert "AUTH_EXPIRED" in caplog.text
        latest = db.get_latest_sync_run("lms")
        assert latest is not None
        assert latest["status"] == "AUTH_EXPIRED"


def test_invalid_token_mid_sync_still_raises_auth_expired(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _make_settings(tmp_path)

    def responder(method: str, url: str, params: dict | None, stream: bool) -> FakeResponse:
        if url.endswith("/api/v1/users/self"):
            return FakeResponse(json_data={"id": 1, "name": "Test Student"})
        if url.endswith("/api/v1/courses"):
            return FakeResponse(json_data=[{"id": 42793, "name": "Course A"}])
        if url.endswith("/api/v1/courses/42793/files"):
            return FakeResponse(
                status_code=401,
                json_data={"errors": [{"message": "Invalid access token."}]},
                headers={
                    "Content-Type": "application/json",
                    "WWW-Authenticate": 'Bearer realm="canvas-lms", error="invalid_token"',
                },
            )
        return FakeResponse(json_data=[])

    fake_session = FakeSession(responder)
    with Database(settings.paths.database) as db:
        syncer = LMSSyncer(settings, db=db, auth_manager=_make_auth_manager(settings, fake_session))
        with caplog.at_level(logging.ERROR):
            with pytest.raises(AuthExpiredError):
                syncer.sync(dry_run=False)

        assert "AUTH_EXPIRED" in caplog.text
        latest = db.get_latest_sync_run("lms")
        assert latest is not None
        assert latest["status"] == "AUTH_EXPIRED"


def test_course_files_401_permission_denied_logs_warning_and_falls_back(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _make_settings(tmp_path)

    def responder(method: str, url: str, params: dict | None, stream: bool) -> FakeResponse:
        if url.endswith("/api/v1/users/self"):
            return FakeResponse(json_data={"id": 1, "name": "Test Student"})
        if url.endswith("/api/v1/courses"):
            return FakeResponse(
                json_data=[
                    {"id": 42793, "name": "Restricted Files Course"},
                    {"id": 42794, "name": "Open Course"},
                ]
            )
        if url.endswith("/api/v1/courses/42793/files"):
            return FakeResponse(
                status_code=401,
                json_data={
                    "status": "unauthorized",
                    "errors": [{"message": "user not authorized to perform that action"}],
                },
                headers={
                    "Content-Type": "application/json",
                    "WWW-Authenticate": 'Bearer realm="canvas-lms"',
                },
            )
        if url.endswith("/api/v1/courses/42793/modules"):
            return FakeResponse(
                json_data=[
                    {
                        "id": 1001,
                        "items": [
                            {
                                "type": "File",
                                "content_id": 8801,
                                "url": "https://canvas.ssu.ac.kr/api/v1/files/8801",
                            }
                        ],
                    }
                ]
            )
        if url.endswith("/api/v1/files/8801"):
            return FakeResponse(
                json_data={
                    "id": 8801,
                    "display_name": "ModuleSlides.pdf",
                    "url": "https://canvas.ssu.ac.kr/files/8801/download",
                    "updated_at": "2026-12-01T00:00:00Z",
                    "size": 256,
                }
            )
        if url.endswith("/api/v1/announcements"):
            context = (params or {}).get("context_codes[]")
            if context == "course_42793":
                return FakeResponse(
                    json_data=[
                        {
                            "id": 9901,
                            "title": "Syllabus Attachment",
                            "posted_at": "2026-12-01T02:00:00Z",
                            "message": "See attached file",
                            "attachments": [
                                {
                                    "id": 8802,
                                    "display_name": "NoticeAttachment.pdf",
                                    "url": "https://canvas.ssu.ac.kr/files/8802/download",
                                    "updated_at": "2026-12-01T02:00:00Z",
                                    "size": 128,
                                }
                            ],
                        }
                    ]
                )
            return FakeResponse(json_data=[])
        if url.endswith("/api/v1/courses/42794/files"):
            return FakeResponse(
                json_data=[
                    {
                        "id": 8803,
                        "display_name": "OpenNotes.pdf",
                        "url": "https://canvas.ssu.ac.kr/files/8803/download",
                        "updated_at": "2026-12-01T03:00:00Z",
                        "size": 512,
                    }
                ]
            )
        if url.endswith("/files/8801/download"):
            return FakeResponse(content=b"module-pdf")
        if url.endswith("/files/8802/download"):
            return FakeResponse(content=b"announcement-pdf")
        if url.endswith("/files/8803/download"):
            return FakeResponse(content=b"open-pdf")
        return FakeResponse(json_data=[])

    fake_session = FakeSession(responder)
    with Database(settings.paths.database) as db:
        syncer = LMSSyncer(settings, db=db, auth_manager=_make_auth_manager(settings, fake_session))
        with caplog.at_level(logging.WARNING):
            summary = syncer.sync(dry_run=False)

        assert summary.status == "SUCCESS"
        assert summary.courses_seen == 2
        assert summary.announcements_seen == 1
        assert summary.materials_downloaded == 3
        assert "Course 42793: /files" in caplog.text
        assert "user not authorized to perform that action" in caplog.text

        restricted_dir = (
            settings.paths.obsidian_vault / "02-Areas" / "Restricted Files Course" / "materials"
        )
        open_dir = settings.paths.obsidian_vault / "02-Areas" / "Open Course" / "materials"
        assert (restricted_dir / "ModuleSlides.pdf").read_bytes() == b"module-pdf"
        assert (restricted_dir / "NoticeAttachment.pdf").read_bytes() == b"announcement-pdf"
        assert (open_dir / "OpenNotes.pdf").read_bytes() == b"open-pdf"

        latest = db.get_latest_sync_run("lms")
        assert latest is not None
        assert latest["status"] == "SUCCESS"


def test_end_to_end_sync_idempotency_modules_and_updates(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    state = {
        "file_10_updated": "2026-12-01T00:00:00Z",
        "file_10_bytes": b"pdf-v1",
    }

    def responder(method: str, url: str, params: dict | None, stream: bool) -> FakeResponse:
        if url.endswith("/api/v1/users/self"):
            return FakeResponse(json_data={"id": 1, "name": "Test Student"})
        if url.endswith("/api/v1/courses"):
            return FakeResponse(
                json_data=[
                    {
                        "id": 101,
                        "name": "OS: Operating Systems",
                        "course_code": "CSE301",
                        "term": {"name": "2026-2"},
                    }
                ]
            )
        if url.endswith("/api/v1/courses/101/assignments"):
            return FakeResponse(
                json_data=[
                    {
                        "id": 501,
                        "name": "Lab 1",
                        "due_at": "2026-12-15T14:59:00Z",
                        "updated_at": "2026-12-01T01:00:00Z",
                        "html_url": "https://canvas.ssu.ac.kr/courses/101/assignments/501",
                        "description": "<p>Build a scheduler</p>",
                        "submission": {"workflow_state": "submitted"},
                    }
                ]
            )
        if url.endswith("/api/v1/announcements"):
            return FakeResponse(
                json_data=[
                    {
                        "id": 701,
                        "title": "Lab 1 Deadline",
                        "posted_at": "2026-12-01T02:00:00Z",
                        "message": "Submit on Canvas",
                    }
                ]
            )
        if url.endswith("/api/v1/courses/101/files"):
            return FakeResponse(
                json_data=[
                    {
                        "id": 10,
                        "display_name": "Week01: Intro.pdf",
                        "url": "https://canvas.ssu.ac.kr/files/10/download",
                        "updated_at": state["file_10_updated"],
                        "size": 1024,
                    },
                    {
                        "id": 11,
                        "display_name": "Video.mp4",
                        "url": "https://canvas.ssu.ac.kr/files/11/download",
                        "updated_at": "2026-12-01T00:00:00Z",
                        "size": 1024,
                    },
                    {
                        "id": 12,
                        "display_name": "Duplicate.pdf",
                        "url": "https://canvas.ssu.ac.kr/files/12/download",
                        "updated_at": "2026-12-01T00:00:00Z",
                        "size": 1024,
                    },
                ]
            )
        if url.endswith("/api/v1/courses/101/modules"):
            return FakeResponse(
                json_data=[
                    {
                        "id": 900,
                        "items": [
                            {
                                "type": "File",
                                "content_id": 13,
                                "url": "https://canvas.ssu.ac.kr/api/v1/files/13",
                            }
                        ],
                    }
                ]
            )
        if url.endswith("/api/v1/files/13"):
            return FakeResponse(
                json_data={
                    "id": 13,
                    "display_name": "Duplicate.pdf",
                    "url": "https://canvas.ssu.ac.kr/files/13/download",
                    "updated_at": "2026-12-01T00:00:00Z",
                    "size": 512,
                }
            )
        if url.endswith("/files/10/download"):
            return FakeResponse(content=state["file_10_bytes"])
        if url.endswith("/files/12/download"):
            return FakeResponse(content=b"dup-12")
        if url.endswith("/files/13/download"):
            return FakeResponse(content=b"dup-13")
        raise AssertionError(f"Unexpected URL requested: {url}")

    fake_session = FakeSession(responder)
    with Database(settings.paths.database) as db:
        syncer = LMSSyncer(settings, db=db, auth_manager=_make_auth_manager(settings, fake_session))

        # Run 1: downloads 3 allowed files (10, 12, 13); ignores Video.mp4
        first = syncer.sync(dry_run=False)
        assert first.courses_seen == 1
        assert first.assignments_seen == 1
        assert first.announcements_seen == 1
        assert first.materials_downloaded == 3
        assert first.materials_skipped == 0

        materials_dir = settings.paths.obsidian_vault / "02-Areas" / "OS_ Operating Systems" / "materials"
        assert (materials_dir / "Week01_ Intro.pdf").read_bytes() == b"pdf-v1"
        assert (materials_dir / "Duplicate.pdf").read_bytes() == b"dup-12"
        assert (materials_dir / "Duplicate_13.pdf").read_bytes() == b"dup-13"
        assert not (materials_dir / "Video.mp4").exists()

        assignment_row = db.get_assignment("501")
        assert assignment_row is not None
        assert assignment_row["due_at"] == "2026-12-15T23:59:00+09:00"
        assert assignment_row["submitted"] == 1

        # Run 2: completely idempotent — zero downloads, zero duplicate rows
        second = syncer.sync(dry_run=False)
        assert second.materials_downloaded == 0
        assert second.materials_skipped == 3
        assert db.conn.execute("SELECT COUNT(*) FROM courses").fetchone()[0] == 1
        assert db.conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0] == 1
        assert db.conn.execute("SELECT COUNT(*) FROM announcements").fetchone()[0] == 1
        assert db.conn.execute("SELECT COUNT(*) FROM materials").fetchone()[0] == 3

        # Run 3: file 10 updated remotely -> only file 10 re-downloaded
        state["file_10_updated"] = "2026-12-02T00:00:00Z"
        state["file_10_bytes"] = b"pdf-v2"
        third = syncer.sync(dry_run=False)
        assert third.materials_downloaded == 1
        assert third.materials_skipped == 2
        assert (materials_dir / "Week01_ Intro.pdf").read_bytes() == b"pdf-v2"


def test_dry_run_creates_no_files_folders_or_db(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    def responder(method: str, url: str, params: dict | None, stream: bool) -> FakeResponse:
        if url.endswith("/api/v1/users/self"):
            return FakeResponse(json_data={"id": 1, "name": "Test Student"})
        if url.endswith("/api/v1/courses"):
            return FakeResponse(json_data=[{"id": 101, "name": "Algorithms"}])
        if url.endswith("/api/v1/courses/101/files"):
            return FakeResponse(
                json_data=[
                    {
                        "id": 10,
                        "display_name": "Notes.pdf",
                        "url": "https://canvas.ssu.ac.kr/files/10/download",
                        "updated_at": "2026-12-01T00:00:00Z",
                    }
                ]
            )
        return FakeResponse(json_data=[])

    fake_session = FakeSession(responder)
    syncer = LMSSyncer(settings, db=None, auth_manager=_make_auth_manager(settings, fake_session))

    summary = syncer.sync(dry_run=True)
    assert summary.dry_run is True
    assert summary.courses_seen == 1
    assert summary.materials_would_download == 1
    assert summary.materials_downloaded == 0
    assert not settings.paths.database.exists()
    assert not settings.paths.obsidian_vault.exists()


def test_strip_emojis_and_clean_folder_names() -> None:
    assert strip_emojis("📗비교과_안전교육") == "비교과_안전교육"
    assert sanitize_windows_name("📘 자료구조 (01반) - 2026_1", is_file=False) == "자료구조 (01반) - 2026_1"
    assert sanitize_windows_name("  ⚠️ 운영체제 🚀  ", is_file=False) == "운영체제"
    assert sanitize_windows_name("🚀🔥", is_file=False) == "untitled"


def test_only_favorites_fetches_favorites_endpoint_and_excludes_prefixes(
    tmp_path: Path,
) -> None:
    settings = _make_settings(
        tmp_path,
        only_favorites=True,
        exclude_name_prefixes=("비교과", "비정규"),
    )

    def responder(method: str, url: str, params: dict | None, stream: bool) -> FakeResponse:
        if url.endswith("/api/v1/users/self"):
            return FakeResponse(json_data={"id": 1, "name": "Test Student"})
        if url.endswith("/api/v1/users/self/favorites/courses"):
            return FakeResponse(
                json_data=[
                    {"id": 100, "name": "📗비교과_안전교육"},
                    {"id": 101, "name": "📗비정규_특강"},
                    {"id": 102, "name": "📘 자료구조 (01반)"},
                ]
            )
        if url.endswith("/api/v1/courses"):
            raise AssertionError("Should not call /api/v1/courses when only_favorites=True")
        return FakeResponse(json_data=[])

    fake_session = FakeSession(responder)
    with Database(settings.paths.database) as db:
        syncer = LMSSyncer(settings, db=db, auth_manager=_make_auth_manager(settings, fake_session))
        summary = syncer.sync(dry_run=False)

        assert summary.courses_seen == 1
        active_courses = db.get_active_courses()
        assert [c["id"] for c in active_courses] == ["102"]
        assert active_courses[0]["local_folder_path"].endswith(str(Path("02-Areas") / "자료구조 (01반)"))
        assert any(
            call[1].endswith("/api/v1/users/self/favorites/courses")
            for call in fake_session.calls
        )


def test_include_and_exclude_course_ids_overrides(tmp_path: Path) -> None:
    settings = _make_settings(
        tmp_path,
        only_favorites=True,
        exclude_name_prefixes=("비교과", "비정규"),
        include_course_ids=("300",),
        exclude_course_ids=("201",),
    )

    def responder(method: str, url: str, params: dict | None, stream: bool) -> FakeResponse:
        if url.endswith("/api/v1/users/self"):
            return FakeResponse(json_data={"id": 1, "name": "Test Student"})
        if url.endswith("/api/v1/users/self/favorites/courses"):
            return FakeResponse(
                json_data=[
                    {"id": 200, "name": "Algorithms"},
                    {"id": 201, "name": "Old Starred Course"},
                ]
            )
        if url.endswith("/api/v1/courses/300"):
            return FakeResponse(json_data={"id": 300, "name": "📗비교과_필수특강"})
        return FakeResponse(json_data=[])

    fake_session = FakeSession(responder)
    with Database(settings.paths.database) as db:
        syncer = LMSSyncer(settings, db=db, auth_manager=_make_auth_manager(settings, fake_session))
        summary = syncer.sync(dry_run=False)

        assert summary.courses_seen == 2
        active_ids = {c["id"] for c in db.get_active_courses()}
        assert active_ids == {"200", "300"}


def test_load_settings_reads_sync_download_extensions_and_filters() -> None:
    cfg_path = (
        DEFAULT_CONFIG_PATH
        if DEFAULT_CONFIG_PATH.exists()
        else PROJECT_ROOT / "config" / "settings.example.yaml"
    )
    settings = load_settings(config_path=cfg_path)
    assert settings.lms.only_favorites is True
    assert settings.lms.exclude_name_prefixes == ("비교과", "비정규")
    assert settings.lms.include_course_ids == ()
    assert settings.lms.exclude_course_ids == ()
    assert settings.lms.show_overdue is False
    assert settings.lms.urgent_within_hours == 48
    assert settings.lms.recent_items_days == 7
    for ext in (".pdf", ".pptx", ".docx", ".xlsx", ".zip", ".hwp", ".hwpx"):
        assert ext in settings.lms.allowed_extensions


def test_completion_detection_and_non_online_assignment_exclusion(tmp_path: Path) -> None:
    # Completion detection rules
    assert is_submission_completed({"submission": {"workflow_state": "submitted"}}) == 1
    assert is_submission_completed({"submission": {"workflow_state": "graded"}}) == 1
    assert is_submission_completed({"submission": {"workflow_state": "pending_review"}}) == 1
    assert is_submission_completed({"submission": {"workflow_state": "unsubmitted", "submitted_at": "2026-12-09T10:00:00Z"}}) == 1
    assert is_submission_completed({"submission": {"workflow_state": "unsubmitted", "score": 0}}) == 1
    assert is_submission_completed({"submission": {"workflow_state": "unsubmitted", "score": 18.5}}) == 1
    assert is_submission_completed({"submission": {"workflow_state": "unsubmitted", "excused": True}}) == 1
    # Course-wide has_submitted_submissions must NOT mark an unsubmitted user assignment completed
    assert (
        is_submission_completed(
            {
                "has_submitted_submissions": True,
                "submission": {
                    "workflow_state": "unsubmitted",
                    "submitted_at": None,
                    "score": None,
                    "excused": False,
                },
            }
        )
        == 0
    )

    # Non-online submission_types rules
    assert is_non_online_assignment({"submission_types": ["on_paper"]}) is True
    assert is_non_online_assignment({"submission_types": ["none"]}) is True
    assert is_non_online_assignment({"submission_types": ["not_graded"]}) is True
    assert is_non_online_assignment({"submission_types": ["none", "on_paper"]}) is True
    assert is_non_online_assignment({"submission_types": ["online_upload", "on_paper"]}) is False
    assert is_non_online_assignment({"submission_types": ["online_upload"]}) is False
    assert is_non_online_assignment({}) is False

    # End-to-end sync excludes on_paper/none/not_graded (and deletes any stale row)
    # while marking graded/score!=None/excused as submitted=1
    settings = _make_settings(tmp_path)

    def responder(method: str, url: str, params: dict | None, stream: bool) -> FakeResponse:
        if url.endswith("/api/v1/users/self"):
            return FakeResponse(json_data={"id": 1, "name": "Test Student"})
        if url.endswith("/api/v1/courses"):
            return FakeResponse(json_data=[{"id": 101, "name": "Algorithms"}])
        if url.endswith("/api/v1/courses/101/assignments"):
            return FakeResponse(
                json_data=[
                    {
                        "id": 601,
                        "name": "In-Class Paper Quiz",
                        "due_at": "2026-12-12T10:00:00Z",
                        "updated_at": "2026-12-09T00:00:00Z",
                        "submission_types": ["on_paper"],
                        "submission": {"workflow_state": "unsubmitted"},
                    },
                    {
                        "id": 602,
                        "name": "Placeholder Attendance",
                        "due_at": "2026-12-12T10:00:00Z",
                        "updated_at": "2026-12-09T00:00:00Z",
                        "submission_types": ["none", "not_graded"],
                        "submission": {"workflow_state": "unsubmitted"},
                    },
                    {
                        "id": 603,
                        "name": "Scored Midterm",
                        "due_at": "2026-12-12T10:00:00Z",
                        "updated_at": "2026-12-09T00:00:00Z",
                        "submission_types": ["online_quiz"],
                        "submission": {"workflow_state": "unsubmitted", "score": 95.0},
                    },
                    {
                        "id": 604,
                        "name": "Excused Lab",
                        "due_at": "2026-12-12T10:00:00Z",
                        "updated_at": "2026-12-09T00:00:00Z",
                        "submission_types": ["online_upload"],
                        "submission": {"workflow_state": "unsubmitted", "excused": True},
                    },
                    {
                        "id": 605,
                        "name": "Active Online HW",
                        "due_at": "2026-12-12T10:00:00Z",
                        "updated_at": "2026-12-09T00:00:00Z",
                        "submission_types": ["online_upload"],
                        "submission": {"workflow_state": "unsubmitted", "score": None, "excused": False},
                    },
                ]
            )
        return FakeResponse(json_data=[])

    fake_session = FakeSession(responder)
    with Database(settings.paths.database) as db:
        db.initialize()
        # Seed a stale on_paper row to ensure re-sync cleans it up
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        db.upsert_assignment(
            assignment_id="601",
            course_id="101",
            title="In-Class Paper Quiz",
            due_at="2026-12-12T19:00:00+09:00",
            submitted=0,
            html_url=None,
            description_raw="",
            last_updated="2026-12-08T00:00:00+09:00",
        )

        syncer = LMSSyncer(settings, db=db, auth_manager=_make_auth_manager(settings, fake_session))
        summary = syncer.sync(dry_run=False)
        assert summary.assignments_seen == 3
        assert db.get_assignment("601") is None
        assert db.get_assignment("602") is None
        assert db.get_assignment("603")["submitted"] == 1
        assert db.get_assignment("604")["submitted"] == 1
        assert db.get_assignment("605")["submitted"] == 0
