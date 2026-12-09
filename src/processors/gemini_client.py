"""Shared Gemini client builder and retry/backoff helper for 429 and transient errors."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from src.config import get_gemini_api_key

logger = logging.getLogger(__name__)

_RATE_LIMIT_TOKENS = (
    "429",
    "RESOURCE_EXHAUSTED",
    "RATE LIMIT",
    "RATE_LIMIT",
    "TOO MANY REQUESTS",
)

_TRANSIENT_HTTP_CODES = frozenset({500, 502, 503, 504})

_TRANSIENT_ERROR_TOKENS = (
    "503 UNAVAILABLE",
    "500 INTERNAL",
    "502 BAD GATEWAY",
    "504 DEADLINE",
    "504 GATEWAY",
    "SERVICE_UNAVAILABLE",
    "SERVICE UNAVAILABLE",
    "UNAVAILABLE",
    "DEADLINE_EXCEEDED",
    "OVERLOADED",
    "HIGH DEMAND",
    "TIMED OUT",
    "TIMEOUT",
    "CONNECTION RESET",
    "CONNECTION ABORTED",
    "TEMPORARILY UNAVAILABLE",
)


class GeminiAPIKeyMissingError(Exception):
    """Raised when GEMINI_API_KEY is not configured in config/.env."""


class RateLimitExhaustedError(Exception):
    """Raised when HTTP 429 rate limits persist after exponential backoff retries."""


def _extract_status_code(exc: Exception) -> int | None:
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    resp = getattr(exc, "response", None)
    if resp is not None:
        val = getattr(resp, "status_code", None)
        if isinstance(val, int):
            return val
    return None


def is_rate_limit_error(exc: Exception) -> bool:
    """Return True if exc represents an HTTP 429 / RESOURCE_EXHAUSTED rate-limit error."""
    if _extract_status_code(exc) == 429:
        return True
    msg = str(exc).upper()
    return any(token in msg for token in _RATE_LIMIT_TOKENS)


def is_transient_gemini_error(exc: Exception) -> bool:
    """Return True if exc is a retryable transient Gemini/network error (500/502/503/504/timeout)."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True

    status_code = _extract_status_code(exc)
    if status_code in _TRANSIENT_HTTP_CODES:
        return True

    exc_type_name = type(exc).__name__.upper()
    if any(tok in exc_type_name for tok in ("TIMEOUT", "CONNECTERROR", "REMOTEPROTOCOLERROR")):
        return True

    msg = str(exc).upper()
    return any(token in msg for token in _TRANSIENT_ERROR_TOKENS)


def build_genai_client(api_key: str | None = None) -> Any:
    """Create an official google-genai Client from GEMINI_API_KEY."""
    resolved_key = (api_key or get_gemini_api_key() or "").strip()
    if not resolved_key:
        raise GeminiAPIKeyMissingError(
            "GEMINI_API_KEY is not set in config/.env. "
            "Add GEMINI_API_KEY=... to config/.env to enable AI summarization and planning."
        )
    from google import genai

    return genai.Client(api_key=resolved_key)


def generate_content_with_retry(
    client: Any,
    *,
    model: str,
    contents: Any,
    config: Any,
    max_retries: int = 3,
    base_backoff_seconds: float = 15.0,
    transient_base_backoff_seconds: float | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    operation_label: str = "Gemini",
) -> Any:
    """Invoke client.models.generate_content with exponential backoff for 429 and transient 5xx/timeouts."""
    retries = max(0, int(max_retries))
    rate_limit_base = max(0.0, float(base_backoff_seconds))
    transient_base = (
        max(0.0, float(transient_base_backoff_seconds))
        if transient_base_backoff_seconds is not None
        else min(rate_limit_base, 5.0)
    )

    for attempt in range(retries + 1):
        try:
            return client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
        except Exception as exc:
            if is_rate_limit_error(exc):
                if attempt >= retries:
                    raise RateLimitExhaustedError(
                        f"HTTP 429 rate limit persisted after {retries} retries: {exc}"
                    ) from exc
                delay = rate_limit_base * (2**attempt)
                logger.warning(
                    "%s rate limit (429) hit (attempt %d/%d); retrying in %.1fs...",
                    operation_label,
                    attempt + 1,
                    retries,
                    delay,
                )
                sleep_fn(delay)
                continue

            if is_transient_gemini_error(exc):
                if attempt >= retries:
                    logger.warning(
                        "%s transient error persisted after %d retries: %s",
                        operation_label,
                        retries,
                        exc,
                    )
                    raise
                delay = transient_base * (2**attempt)
                logger.warning(
                    "%s transient error (attempt %d/%d: %s); retrying in %.1fs...",
                    operation_label,
                    attempt + 1,
                    retries,
                    exc,
                    delay,
                )
                sleep_fn(delay)
                continue

            raise

    raise RateLimitExhaustedError("Gemini retry loop exhausted unexpectedly.")
