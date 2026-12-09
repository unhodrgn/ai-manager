"""Unit tests for token-only Canvas LMS authentication."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.collectors.lms_auth import (
    AuthExpiredError,
    LMSAuthManager,
    is_invalid_token_response,
)
from src.config import AppSettings, LMSSettings, PathsSettings, Settings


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
            obsidian_vault=tmp_path / "Vault",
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
            allowed_extensions=(".pdf",),
            exclude_course_ids=(),
        ),
    )


def test_token_auth_sets_bearer_header_and_requires_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LMS_ACCESS_TOKEN", raising=False)
    settings = _make_settings(tmp_path)

    with pytest.raises(AuthExpiredError):
        LMSAuthManager(settings).build_session()

    monkeypatch.setenv("LMS_ACCESS_TOKEN", "secret-token-123")
    auth_session = LMSAuthManager(settings).build_session()
    assert auth_session.session.headers["Authorization"] == "Bearer secret-token-123"
    assert auth_session.session.headers["Accept"] == "application/json"


@pytest.mark.parametrize(
    ("status_code", "content_type", "json_body"),
    [
        (401, "application/json", None),
        (403, "application/json", None),
        (200, "text/html; charset=utf-8", None),
    ],
)
def test_verify_session_raises_auth_expired(
    tmp_path: Path, status_code: int, content_type: str, json_body: dict | None
) -> None:
    settings = _make_settings(tmp_path)
    manager = LMSAuthManager(settings, token_override="tok")
    auth_session = manager.build_session()

    mock_resp = MagicMock()
    mock_resp.status_code = status_code
    mock_resp.headers = {"Content-Type": content_type}
    if json_body is not None:
        mock_resp.json.return_value = json_body

    auth_session.session.get = MagicMock(return_value=mock_resp)  # type: ignore[method-assign]

    with pytest.raises(AuthExpiredError):
        manager.verify_session(auth_session)


def test_verify_session_returns_user_dict_on_200_json(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    manager = LMSAuthManager(settings, token_override="tok")
    auth_session = manager.build_session()

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.headers = {"Content-Type": "application/json"}
    mock_resp.json.return_value = {"id": 42, "name": "Test Student"}

    auth_session.session.get = MagicMock(return_value=mock_resp)  # type: ignore[method-assign]

    user = manager.verify_session(auth_session)
    assert user["id"] == 42
    assert user["name"] == "Test Student"


def test_is_invalid_token_response_distinguishes_token_vs_permission_error() -> None:
    invalid_body_resp = MagicMock()
    invalid_body_resp.headers = {"WWW-Authenticate": 'Bearer realm="canvas-lms"'}
    invalid_body_resp.json.return_value = {"errors": [{"message": "Invalid access token."}]}
    assert is_invalid_token_response(invalid_body_resp) is True

    invalid_header_resp = MagicMock()
    invalid_header_resp.headers = {
        "WWW-Authenticate": 'Bearer realm="canvas-lms", error="invalid_token"'
    }
    invalid_header_resp.json.return_value = {}
    assert is_invalid_token_response(invalid_header_resp) is True

    permission_denied_resp = MagicMock()
    permission_denied_resp.headers = {"WWW-Authenticate": 'Bearer realm="canvas-lms"'}
    permission_denied_resp.json.return_value = {
        "status": "unauthorized",
        "errors": [{"message": "user not authorized to perform that action"}],
    }
    assert is_invalid_token_response(permission_denied_resp) is False
