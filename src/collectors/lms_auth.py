"""Token-only Canvas LMS authentication manager."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import requests

from src.config import Settings, get_lms_access_token

logger = logging.getLogger(__name__)

_TOKEN_HEADER_INDICATORS = (
    "invalid_token",
    "invalid access token",
    "expired",
)

_TOKEN_BODY_INDICATORS = (
    "invalid access token",
    "expired access token",
    "token has expired",
    "invalid_token",
    "unauthenticated",
    "user authorisation required",
    "user authorization required",
)


class AuthExpiredError(Exception):
    """Raised when LMS_ACCESS_TOKEN is missing, expired, or rejected."""

    code = "AUTH_EXPIRED"


@dataclass
class LMSAuthSession:
    """Authenticated HTTP session for Canvas LMS API requests."""

    session: requests.Session


def extract_canvas_error_message(response: Any) -> str:
    """Safely extract a concise error message from a Canvas HTTP response."""
    parts: list[str] = []

    try:
        payload = response.json()
    except (ValueError, TypeError, AttributeError):
        payload = None

    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list):
            for err in errors:
                if isinstance(err, dict) and err.get("message"):
                    parts.append(str(err["message"]).strip())
                elif isinstance(err, str) and err.strip():
                    parts.append(err.strip())

        for key in ("message", "error", "status"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                text = val.strip()
                if text not in parts:
                    parts.append(text)

    if parts:
        return "; ".join(parts)

    raw_text = getattr(response, "text", None)
    if isinstance(raw_text, str) and raw_text.strip():
        return raw_text.strip()[:200]

    return ""


def is_invalid_token_response(response: Any) -> bool:
    """Return True if an HTTP 401/403 response explicitly indicates a bad/expired token."""
    headers = getattr(response, "headers", None) or {}
    www_auth = str(headers.get("WWW-Authenticate") or headers.get("www-authenticate") or "").lower()
    if any(indicator in www_auth for indicator in _TOKEN_HEADER_INDICATORS):
        return True

    detail = extract_canvas_error_message(response).lower()
    if any(indicator in detail for indicator in _TOKEN_BODY_INDICATORS):
        return True

    return False


class LMSAuthManager:
    """Manages Canvas LMS authentication via Bearer token from config/.env."""

    def __init__(self, settings: Settings, token_override: str | None = None) -> None:
        self.settings = settings
        self.token_override = token_override

    def build_session(self) -> LMSAuthSession:
        """Construct an authenticated requests.Session using LMS_ACCESS_TOKEN."""
        token = (self.token_override or get_lms_access_token() or "").strip()
        if not token:
            raise AuthExpiredError(
                "AUTH_EXPIRED: LMS_ACCESS_TOKEN is not set in config/.env."
            )

        session = requests.Session()
        session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "PersonalAIManager/1.0",
            }
        )
        return LMSAuthSession(session=session)

    def verify_session(self, auth_session: LMSAuthSession) -> dict[str, Any]:
        """Verify that the Bearer token can call Canvas /api/v1/users/self."""
        url = f"{self.settings.lms.base_url}/api/v1/users/self"
        response = auth_session.session.get(
            url,
            timeout=self.settings.lms.request_timeout_seconds,
        )

        if response.status_code in (401, 403):
            detail = extract_canvas_error_message(response)
            if hasattr(response, "close"):
                response.close()
            suffix = f" ({detail})" if detail else ""
            msg = f"AUTH_EXPIRED: LMS rejected credentials with HTTP {response.status_code}{suffix}."
            logger.error(msg)
            raise AuthExpiredError(msg)

        content_type = response.headers.get("Content-Type", "").lower()
        if "text/html" in content_type:
            if hasattr(response, "close"):
                response.close()
            msg = "AUTH_EXPIRED: LMS returned HTML login page instead of JSON."
            logger.error(msg)
            raise AuthExpiredError(msg)

        response.raise_for_status()

        try:
            data = response.json()
        except ValueError as exc:
            msg = "AUTH_EXPIRED: LMS returned non-JSON response on session check."
            logger.error(msg)
            raise AuthExpiredError(msg) from exc

        if not isinstance(data, dict) or "id" not in data:
            msg = "AUTH_EXPIRED: Unexpected /api/v1/users/self response payload."
            logger.error(msg)
            raise AuthExpiredError(msg)
        return data
