"""Shared sanitized HTTP error formatting, structured logging, and diagnostic retry client."""

from __future__ import annotations

import asyncio
import logging
import random
import time as time_mod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from httpx._client import USE_CLIENT_DEFAULT, UseClientDefault
from httpx._types import AuthTypes

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
_RETRY_AFTER_STATUS_CODES = frozenset({429, 503})


def sanitize_url(url: str) -> str:
    """Return scheme://host[:port]/path without query string, fragment, or userinfo."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    host = parts.hostname or ""
    if not host:
        return parts.path or "<invalid-url>"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    if not parts.scheme:
        return f"{netloc}{parts.path}"
    return f"{parts.scheme}://{netloc}{parts.path}"


def format_safe_error(exc: Exception) -> str:
    """Format an exception without leaking URL query parameters, tokens, or secrets."""
    if isinstance(exc, httpx.HTTPStatusError):
        return (
            f"HTTP {exc.response.status_code} ({type(exc).__name__}) "
            f"on {sanitize_url(str(exc.request.url))}"
        )
    if isinstance(exc, httpx.RequestError):
        try:
            target = sanitize_url(str(exc.request.url))
        except RuntimeError:
            return type(exc).__name__
        return f"{type(exc).__name__} on {target}"
    # Generic exception strings can contain payloads or credentials outside URLs.
    return type(exc).__name__


def log_http_failure(
    log: logging.Logger,
    *,
    source: str,
    operation: str,
    exc: Exception,
    duration_ms: float,
    attempt: int = 1,
) -> None:
    """Emit a structured warning for an HTTP/parse failure without leaking secrets or coords."""
    err_cls = type(exc).__name__
    elapsed = max(0, round(duration_ms))
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        target = sanitize_url(str(exc.request.url))
        log.warning(
            'source=%s operation=%s attempt=%d error=%s status=%d duration_ms=%d '
            'detail="HTTP %d on %s"',
            source,
            operation,
            attempt,
            err_cls,
            status_code,
            elapsed,
            status_code,
            target,
        )
        return
    log.warning(
        "source=%s operation=%s attempt=%d error=%s status=- duration_ms=%d",
        source,
        operation,
        attempt,
        err_cls,
        elapsed,
    )


def parse_retry_after(header_value: str | None, *, now_utc: datetime) -> float | None:
    """Parse RFC 9110 Retry-After (delta-seconds or HTTP-date) into non-negative seconds."""
    if not header_value:
        return None
    text = header_value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        seconds = -1.0
    else:
        if seconds >= 0.0 and seconds == seconds and seconds != float("inf"):
            return seconds
        return None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return max(0.0, (dt.astimezone(UTC) - now_utc.astimezone(UTC)).total_seconds())


@dataclass
class RetryEvent:
    """Sanitized record of a diagnostic retry attempt on a single GET request."""

    target: str
    attempts: int
    recovered: bool
    first_error: str
    final_status: str
    wait_s: float | None = None
    budget_exhausted: bool = False


class DiagnosticRetryAsyncClient(httpx.AsyncClient):
    """AsyncClient retrying transient GET errors (including body reads) at most once.

    Streaming calls (``stream=True``) are returned unbuffered so DPC streaming
    and response size caps remain intact.
    """

    def __init__(
        self,
        *,
        max_retries: int = 1,
        budget_s: float = 60.0,
        jitter_range: tuple[float, float] = (5.0, 15.0),
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
        monotonic_fn: Callable[[], float] = time_mod.monotonic,
        utc_now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._max_retries = min(1, max(0, max_retries))
        self._budget_s = max(0.0, budget_s)
        self._jitter_range = jitter_range
        self._sleep_fn = sleep_fn
        self._jitter_fn = jitter_fn
        self._monotonic_fn = monotonic_fn
        self._utc_now_fn = utc_now_fn
        self._start_mono = self._monotonic_fn()
        self.events: list[RetryEvent] = []

    def _remaining_budget(self) -> float:
        return max(0.0, self._budget_s - (self._monotonic_fn() - self._start_mono))

    def _compute_wait(self, response: httpx.Response | None) -> float:
        if response is not None and response.status_code in _RETRY_AFTER_STATUS_CODES:
            parsed = parse_retry_after(
                response.headers.get("Retry-After"),
                now_utc=self._utc_now_fn(),
            )
            if parsed is not None:
                return parsed
        return max(0.0, self._jitter_fn(self._jitter_range[0], self._jitter_range[1]))

    async def send(
        self,
        request: httpx.Request,
        *,
        stream: bool = False,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> httpx.Response:
        if request.method.upper() != "GET" or self._max_retries <= 0:
            return await super().send(
                request,
                stream=stream,
                auth=auth,
                follow_redirects=follow_redirects,
            )

        target = sanitize_url(str(request.url))
        attempt = 0
        first_error: str | None = None

        while True:
            attempt += 1
            t0 = self._monotonic_fn()
            response: httpx.Response | None = None
            network_error: httpx.TimeoutException | httpx.NetworkError | None = None
            try:
                response = await super().send(
                    request, stream=True, auth=auth, follow_redirects=follow_redirects
                )
                if response.is_success and not stream:
                    try:
                        await response.aread()
                    except BaseException:
                        await response.aclose()
                        raise
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                network_error = exc

            duration_ms = max(0, round((self._monotonic_fn() - t0) * 1000.0))
            if network_error is not None:
                result = type(network_error).__name__
                retryable = True
            else:
                assert response is not None
                result = f"HTTP {response.status_code}"
                retryable = response.status_code in _RETRYABLE_STATUS_CODES

            wait_s: float | None = None
            if retryable and attempt <= self._max_retries:
                wait_s = self._compute_wait(response)
                if wait_s < self._remaining_budget():
                    if response is not None:
                        await response.aclose()
                    first_error = result
                    logger.warning(
                        "source=diagnostic operation=retry target=%s attempt=%d "
                        "result=%s duration_ms=%d wait_s=%.1f",
                        target, attempt, result, duration_ms, wait_s,
                    )
                    await self._sleep_fn(wait_s)
                    continue

            # Commit the retry decision once. Reading an error body must never
            # convert a permanent status or an exhausted Retry-After into a retry.
            if first_error is not None or wait_s is not None:
                recovered = (
                    network_error is None and response is not None and response.is_success
                )
                self.events.append(
                    RetryEvent(
                        target=target,
                        attempts=attempt,
                        recovered=recovered,
                        first_error=first_error or result,
                        final_status=result,
                        wait_s=wait_s,
                        budget_exhausted=wait_s is not None,
                    )
                )
                logger.warning(
                    "source=diagnostic operation=retry_result target=%s attempt=%d "
                    "result=%s recovered=%s budget_exhausted=%s duration_ms=%d",
                    target, attempt, result, recovered, wait_s is not None, duration_ms,
                )

            if network_error is not None:
                raise network_error
            assert response is not None
            if not stream and not response.is_success:
                try:
                    await response.aread()
                except (httpx.TimeoutException, httpx.NetworkError):
                    # An HTTP response already determined the terminal failure.
                    await response.aclose()
                    response.raise_for_status()
                    raise
                except BaseException:
                    await response.aclose()
                    raise
            return response
