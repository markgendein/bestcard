"""Lightweight Google Sheets API v4 client authenticated via a Service Account.

Used by GitHub Actions (and optional headless cron jobs) so scheduled syncs can
read and update the household spreadsheet without personal OAuth prompts or
Google Advanced Protection blocks.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import http_retry  # noqa: E402

SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
SHEETS_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"


def load_service_account_info(
    json_str: str | None = None,
    file_path: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Load Service Account JSON from string, env var, or file path."""
    raw = (json_str or os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "")).strip()
    if raw:
        return json.loads(raw)
    cred_path = file_path or (
        pathlib.Path(os.environ["GOOGLE_APPLICATION_CREDENTIALS"])
        if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        else None
    )
    if cred_path and cred_path.is_file():
        return json.loads(cred_path.read_text(encoding="utf-8"))
    raise RuntimeError(
        "Missing Google Service Account credentials. Set GOOGLE_SERVICE_ACCOUNT_JSON "
        "or GOOGLE_APPLICATION_CREDENTIALS."
    )


def get_access_token(service_account_info: dict[str, Any]) -> str:
    """Exchange Service Account JSON credentials for an OAuth2 Bearer token."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account
    except ImportError as exc:
        raise RuntimeError(
            "google-auth and requests are required for Service Account mode. "
            "Run: pip install -r scripts/requirements.txt"
        ) from exc

    creds = service_account.Credentials.from_service_account_info(
        service_account_info, scopes=[SHEETS_SCOPE]
    )
    start = time.monotonic()
    creds.refresh(Request())
    elapsed = max(0.0, time.monotonic() - start)
    http_retry._default_log(
        f"[http] service=google_oauth op='POST token' attempt=1/1 status=200 "
        f"duration_s={elapsed:.2f} retries=0 outcome=ok"
    )
    if not creds.token:
        raise RuntimeError("Failed to obtain access token from Service Account.")
    return str(creds.token)


def _format_sheets_operation(method: str, url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(parsed.path)
    marker = "/values/"
    if marker in path:
        return f"{method} values/{path.split(marker, 1)[1]}"
    return f"{method} {path}"


class ServiceAccountSheetsClient:
    """Minimal Google Sheets API v4 wrapper matching our batch op format."""

    def __init__(
        self,
        access_token: str,
        *,
        timeout: float = http_retry.DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = http_retry.DEFAULT_MAX_RETRIES,
        backoff_seconds: tuple[float, ...] = http_retry.DEFAULT_BACKOFF_SECONDS,
        opener: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        log_fn: Callable[[str], None] | None = None,
    ):
        self.access_token = access_token
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.opener = opener
        self.sleep_fn = sleep_fn
        self.log_fn = log_fn

    @classmethod
    def from_env(
        cls,
        json_str: str | None = None,
        file_path: pathlib.Path | None = None,
    ) -> "ServiceAccountSheetsClient":
        info = load_service_account_info(json_str=json_str, file_path=file_path)
        return cls(get_access_token(info))

    def _request(self, method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
            "User-Agent": "BestCardSync/1.0",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            _, raw_bytes = http_retry.urlopen_with_retry(
                req,
                service="sheets",
                operation=_format_sheets_operation(method, url),
                timeout=self.timeout,
                max_retries=self.max_retries,
                backoff_seconds=self.backoff_seconds,
                opener=self.opener,
                sleep_fn=self.sleep_fn,
                log_fn=self.log_fn,
            )
            raw = raw_bytes.decode("utf-8")
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Sheets API {method} failed (HTTP {exc.code}): {err_body or exc.reason}"
            ) from exc

    def read_range(self, spreadsheet_id: str, a1_range: str) -> list[list[str]]:
        encoded = urllib.parse.quote(a1_range, safe="")
        url = f"{SHEETS_API_BASE}/{spreadsheet_id}/values/{encoded}"
        res = self._request("GET", url)
        return res.get("values", [])

    def clear_range(self, spreadsheet_id: str, a1_range: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(a1_range, safe="")
        url = f"{SHEETS_API_BASE}/{spreadsheet_id}/values/{encoded}:clear"
        return self._request("POST", url, body={})

    def write_range(
        self, spreadsheet_id: str, a1_range: str, rows: list[list[Any]]
    ) -> dict[str, Any]:
        encoded = urllib.parse.quote(a1_range, safe="")
        url = f"{SHEETS_API_BASE}/{spreadsheet_id}/values/{encoded}?valueInputOption=USER_ENTERED"
        return self._request("PUT", url, body={"values": rows})

    def append_rows(
        self, spreadsheet_id: str, a1_range: str, rows: list[list[Any]]
    ) -> dict[str, Any]:
        encoded = urllib.parse.quote(a1_range, safe="")
        url = (
            f"{SHEETS_API_BASE}/{spreadsheet_id}/values/{encoded}:append"
            "?valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS"
        )
        return self._request("POST", url, body={"values": rows})

    def apply_batch(self, spreadsheet_id: str, ops: list[dict[str, Any]]) -> int:
        """Execute our standard op dicts (`clear`, `write`, `append`)."""
        count = 0
        for op in ops:
            kind = op["op"]
            rng = op["range"]
            if kind == "clear":
                self.clear_range(spreadsheet_id, rng)
            elif kind == "write":
                self.write_range(spreadsheet_id, rng, op["data"])
            elif kind == "append":
                self.append_rows(spreadsheet_id, rng, op["data"])
            else:
                raise ValueError(f"Unsupported batch op: {kind}")
            count += 1
        return count


def matrix_to_dicts(rows: list[list[Any]]) -> list[dict[str, str]]:
    if len(rows) < 2:
        return []
    headers = [str(h).strip() for h in rows[0]]
    out: list[dict[str, str]] = []
    for r in rows[1:]:
        obj = {
            headers[j]: (str(r[j]).strip() if j < len(r) and r[j] is not None else "")
            for j in range(len(headers))
            if headers[j]
        }
        if any(obj.values()):
            out.append(obj)
    return out
