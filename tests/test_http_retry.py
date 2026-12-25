"""Offline unit tests for scripts/http_retry.py and HTTP retry integration."""

from __future__ import annotations

import email.message
import io
import pathlib
import sys
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import audit_transactions as audit  # noqa: E402
import http_retry  # noqa: E402
import sheets_client as sc  # noqa: E402


class _FakeResponse:
    def __init__(self, payload: bytes, status: int = 200):
        self._payload = payload
        self.status = status

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _make_http_error(
    url: str,
    code: int,
    reason: str,
    body: bytes = b"err",
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    return urllib.error.HTTPError(url, code, reason, hdrs, io.BytesIO(body))


class TestHttpRetry(unittest.TestCase):
    def test_succeeds_on_first_attempt_with_60s_timeout_and_logs_timing(self):
        seen_timeouts: list[float] = []
        logs: list[str] = []
        sleeps: list[float] = []
        ticks = iter([10.0, 12.34])

        def fake_open(req, timeout):
            seen_timeouts.append(timeout)
            return _FakeResponse(b'{"ok": true}', status=200)

        req = urllib.request.Request("https://example.invalid/test")
        status, body = http_retry.urlopen_with_retry(
            req,
            service="simplefin",
            operation="GET /accounts",
            opener=fake_open,
            sleep_fn=sleeps.append,
            monotonic_fn=lambda: next(ticks),
            log_fn=logs.append,
        )

        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"ok": true}')
        self.assertEqual(seen_timeouts, [60.0])
        self.assertEqual(sleeps, [])
        self.assertEqual(len(logs), 1)
        self.assertIn("service=simplefin", logs[0])
        self.assertIn("attempt=1/4", logs[0])
        self.assertIn("duration_s=2.34", logs[0])
        self.assertIn("retries=0", logs[0])
        self.assertIn("outcome=ok", logs[0])

    def test_retries_three_times_on_timeout_with_backoff_then_succeeds(self):
        calls = {"n": 0}
        logs: list[str] = []
        sleeps: list[float] = []
        ticks = iter([0.0, 60.0, 65.0, 125.0, 140.0, 200.0, 230.0, 248.5])

        def fake_open(req, timeout):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise TimeoutError("The read operation timed out")
            return _FakeResponse(b'{"accounts": []}', status=200)

        req = urllib.request.Request("https://example.invalid/accounts")
        status, body = http_retry.urlopen_with_retry(
            req,
            service="simplefin",
            operation="GET /accounts",
            opener=fake_open,
            sleep_fn=sleeps.append,
            monotonic_fn=lambda: next(ticks),
            log_fn=logs.append,
        )

        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"accounts": []}')
        self.assertEqual(calls["n"], 4)
        self.assertEqual(sleeps, [5.0, 15.0, 30.0])
        self.assertEqual(len(logs), 4)
        self.assertIn("attempt=1/4 status=timeout duration_s=60.00", logs[0])
        self.assertIn("retry_in_s=5.0 outcome=retry", logs[0])
        self.assertIn("attempt=2/4 status=timeout duration_s=60.00", logs[1])
        self.assertIn("retry_in_s=15.0 outcome=retry", logs[1])
        self.assertIn("attempt=3/4 status=timeout duration_s=60.00", logs[2])
        self.assertIn("retry_in_s=30.0 outcome=retry", logs[2])
        self.assertIn("attempt=4/4 status=200 duration_s=18.50", logs[3])
        self.assertIn("retries=3 outcome=ok", logs[3])

    def test_exhausts_retries_and_raises_after_four_attempts(self):
        calls = {"n": 0}
        logs: list[str] = []
        sleeps: list[float] = []

        def fake_open(req, timeout):
            calls["n"] += 1
            raise TimeoutError("The read operation timed out")

        req = urllib.request.Request("https://example.invalid/accounts")
        with self.assertRaises(TimeoutError):
            http_retry.urlopen_with_retry(
                req,
                service="simplefin",
                operation="GET /accounts",
                opener=fake_open,
                sleep_fn=sleeps.append,
                log_fn=logs.append,
            )

        self.assertEqual(calls["n"], 4)
        self.assertEqual(sleeps, [5.0, 15.0, 30.0])
        self.assertEqual(len(logs), 4)
        self.assertIn("attempt=4/4 status=timeout", logs[-1])
        self.assertIn("retries=3 outcome=failed", logs[-1])

    def test_retries_transient_http_429_respects_retry_after_and_skips_403(self):
        logs: list[str] = []
        sleeps: list[float] = []
        attempts = {"n": 0}

        def fake_open_429(req, timeout):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise _make_http_error(
                    req.full_url, 429, "Too Many Requests", headers={"Retry-After": "12"}
                )
            return _FakeResponse(b"{}", status=200)

        req = urllib.request.Request("https://example.invalid/rate-limited")
        status, _ = http_retry.urlopen_with_retry(
            req,
            service="sheets",
            operation="GET values/Cards!A1:Z200",
            opener=fake_open_429,
            sleep_fn=sleeps.append,
            log_fn=logs.append,
        )
        self.assertEqual(status, 200)
        self.assertEqual(sleeps, [12.0])
        self.assertIn("retry_in_s=12.0 outcome=retry", logs[0])

        # Non-transient 403 must not retry
        logs_403: list[str] = []
        sleeps_403: list[float] = []
        calls_403 = {"n": 0}

        def fake_open_403(req, timeout):
            calls_403["n"] += 1
            raise _make_http_error(req.full_url, 403, "Forbidden", b"denied")

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            http_retry.urlopen_with_retry(
                req,
                service="sheets",
                operation="GET values/Cards!A1:Z200",
                opener=fake_open_403,
                sleep_fn=sleeps_403.append,
                log_fn=logs_403.append,
            )
        ctx.exception.close()
        self.assertEqual(calls_403["n"], 1)
        self.assertEqual(sleeps_403, [])
        self.assertIn("status=403", logs_403[0])
        self.assertIn("outcome=failed", logs_403[0])

    def test_fetch_simplefin_accounts_retries_and_redacts_credentials_from_logs(self):
        calls = {"n": 0}
        seen_timeouts: list[float] = []
        logs: list[str] = []
        sleeps: list[float] = []

        def fake_open(req, timeout):
            calls["n"] += 1
            seen_timeouts.append(timeout)
            if calls["n"] == 1:
                raise TimeoutError("timed out")
            return _FakeResponse(b'{"accounts": [{"id": "a1"}]}', status=200)

        data = audit.fetch_simplefin_accounts(
            "https://supersecretuser:supersecretpass@bridge.simplefin.org/simplefin",
            days=14,
            opener=fake_open,
            sleep_fn=sleeps.append,
            log_fn=logs.append,
        )

        self.assertEqual(data, {"accounts": [{"id": "a1"}]})
        self.assertEqual(seen_timeouts, [60.0, 60.0])
        self.assertEqual(sleeps, [5.0])
        joined = "\n".join(logs)
        self.assertIn("service=simplefin", joined)
        self.assertIn("GET /accounts?days=14", joined)
        self.assertNotIn("supersecretuser", joined)
        self.assertNotIn("supersecretpass", joined)

    def test_sheets_client_retries_503_and_formats_operation_logs(self):
        calls = {"n": 0}
        seen_timeouts: list[float] = []
        logs: list[str] = []
        sleeps: list[float] = []

        def fake_open(req, timeout):
            calls["n"] += 1
            seen_timeouts.append(timeout)
            if calls["n"] == 1:
                raise _make_http_error(req.full_url, 503, "Service Unavailable")
            return _FakeResponse(b'{"values": [["Card Name"], ["Fidelity"]]}', status=200)

        client = sc.ServiceAccountSheetsClient(
            "secret-bearer-token",
            opener=fake_open,
            sleep_fn=sleeps.append,
            log_fn=logs.append,
        )
        rows = client.read_range("SHEET123", "Cards!A1:Z200")

        self.assertEqual(rows, [["Card Name"], ["Fidelity"]])
        self.assertEqual(seen_timeouts, [60.0, 60.0])
        self.assertEqual(sleeps, [5.0])
        joined = "\n".join(logs)
        self.assertIn("service=sheets", joined)
        self.assertIn("GET values/Cards!A1:Z200", joined)
        self.assertNotIn("secret-bearer-token", joined)


if __name__ == "__main__":
    unittest.main(verbosity=2)
