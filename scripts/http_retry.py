"""Shared HTTP retry, backoff, and request-timing logger for sync scripts."""

from __future__ import annotations

import datetime
import http.client
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable

TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_SECONDS = (5.0, 15.0, 30.0)
MAX_RETRY_AFTER_SECONDS = 60.0


def _default_log(message: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {message}", flush=True)


def _compute_backoff(
    attempt: int,
    backoff_seconds: tuple[float, ...],
    retry_after: float | None = None,
) -> float:
    """Return delay in seconds before retry after `attempt` (1-indexed)."""
    if backoff_seconds:
        idx = attempt - 1
        if idx < len(backoff_seconds):
            delay = float(backoff_seconds[idx])
        else:
            delay = float(backoff_seconds[-1]) * (2 ** (idx - len(backoff_seconds) + 1))
    else:
        delay = float(5.0 * (2 ** (attempt - 1)))

    if retry_after is not None and retry_after > delay:
        delay = min(retry_after, MAX_RETRY_AFTER_SECONDS)
    return max(0.0, delay)


def _parse_retry_after(headers: Any) -> float | None:
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
    except ValueError:
        return None
    return val if val >= 0 else None


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(
        exc.reason, (TimeoutError, socket.timeout)
    ):
        return True
    return "timed out" in str(exc).lower()


def urlopen_with_retry(
    req: urllib.request.Request,
    *,
    service: str,
    operation: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_seconds: tuple[float, ...] = DEFAULT_BACKOFF_SECONDS,
    opener: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    log_fn: Callable[[str], None] | None = None,
) -> tuple[int, bytes]:
    """Execute a urllib Request with timeout, retry + backoff, and timing logs.

    Performs 1 initial attempt plus up to `max_retries` retries on transient
    failures (timeouts, connection/socket errors, and HTTP 408/429/5xx).
    Logs every attempt's duration, status, and retry backoff in key=value form.
    """
    open_fn = opener or urllib.request.urlopen
    log = log_fn or _default_log
    total_attempts = 1 + max(0, int(max_retries))

    for attempt in range(1, total_attempts + 1):
        start = monotonic_fn()
        try:
            with open_fn(req, timeout=timeout) as resp:
                status_raw = getattr(resp, "status", None)
                if status_raw is None and hasattr(resp, "getcode"):
                    status_raw = resp.getcode()
                status = int(status_raw) if status_raw is not None else 200
                body = resp.read()
            elapsed = max(0.0, monotonic_fn() - start)
            log(
                f"[http] service={service} op={operation!r} "
                f"attempt={attempt}/{total_attempts} status={status} "
                f"duration_s={elapsed:.2f} bytes={len(body)} "
                f"retries={attempt - 1} outcome=ok"
            )
            return status, body
        except urllib.error.HTTPError as exc:
            elapsed = max(0.0, monotonic_fn() - start)
            status = int(exc.code)
            err_desc = f"HTTPError({status}): {exc.reason}"
            retryable = status in TRANSIENT_HTTP_CODES
            if retryable and attempt < total_attempts:
                retry_after = _parse_retry_after(exc.headers)
                delay = _compute_backoff(attempt, backoff_seconds, retry_after=retry_after)
                log(
                    f"[http] service={service} op={operation!r} "
                    f"attempt={attempt}/{total_attempts} status={status} "
                    f"duration_s={elapsed:.2f} error={err_desc!r} "
                    f"retry_in_s={delay:.1f} outcome=retry"
                )
                try:
                    exc.close()
                except Exception:
                    pass
                sleep_fn(delay)
                continue
            log(
                f"[http] service={service} op={operation!r} "
                f"attempt={attempt}/{total_attempts} status={status} "
                f"duration_s={elapsed:.2f} error={err_desc!r} "
                f"retries={attempt - 1} outcome=failed"
            )
            raise
        except (
            TimeoutError,
            socket.timeout,
            urllib.error.URLError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            elapsed = max(0.0, monotonic_fn() - start)
            status_label = "timeout" if _is_timeout_error(exc) else "network_error"
            err_desc = f"{type(exc).__name__}: {exc}"
            if attempt < total_attempts:
                delay = _compute_backoff(attempt, backoff_seconds)
                log(
                    f"[http] service={service} op={operation!r} "
                    f"attempt={attempt}/{total_attempts} status={status_label} "
                    f"duration_s={elapsed:.2f} error={err_desc!r} "
                    f"retry_in_s={delay:.1f} outcome=retry"
                )
                sleep_fn(delay)
                continue
            log(
                f"[http] service={service} op={operation!r} "
                f"attempt={attempt}/{total_attempts} status={status_label} "
                f"duration_s={elapsed:.2f} error={err_desc!r} "
                f"retries={attempt - 1} outcome=failed"
            )
            raise

    raise RuntimeError(f"Unreachable retry loop exit for {service} {operation}")
