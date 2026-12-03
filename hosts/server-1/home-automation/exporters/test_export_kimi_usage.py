"""Exercise the Kimi.ai usage exporter against mocked HTTP responses and a real state directory."""

import http.client
import importlib.util
import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "kimi_usage", Path(__file__).with_name("export-kimi-usage.py")
)
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)

NOW = 1_796_186_700
PAYLOAD = {
    "limits": [
        {
            "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
            "detail": {
                "limit": "100",
                "remaining": "80",
                "resetTime": "2026-12-02T05:54:56.696874Z",
            },
        }
    ],
    "usages": {
        "limit_5h": {
            "used_ratio": 0.2015,
            "reset_time": "2026-12-02T05:54:55Z",
        },
        "limit_month_total": {
            "used_ratio": 0.125,
            "reset_time": "2026-12-16T00:00:00Z",
        },
        "limit_month_code": {
            "used_ratio": 0.10,
            "reset_time": "2026-12-16T00:00:00Z",
        },
    },
}


def http_error(code, retry_after=None):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return urllib.error.HTTPError(
        "https://api.kimi.ai/coding/v1/usages", code, "mock failure", headers, None
    )


class KimiExporterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.credentials = root / "kimi-ai-account.json"
        self.output = root / "kimi_usage.json"
        self.state = root / "private" / "state.json"
        self.write_cpa_credentials()
        self.output.write_text(json.dumps({"sampled_at": NOW - 3600, "monthly_remaining": 90.0}))
        self.original_output = self.output.read_bytes()
        self.env = patch.dict(
            os.environ,
            {
                "KIMI_USAGE_CREDENTIALS_FILE": str(self.credentials),
                "KIMI_USAGE_OUTPUT": str(self.output),
                "KIMI_USAGE_STATE_FILE": str(self.state),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.clock = patch.object(exporter.time, "time", return_value=NOW).start()
        self.addCleanup(patch.stopall)
        patch("random.uniform", return_value=0).start()
        self.http = patch.object(exporter.urllib.request, "urlopen").start()
        self.stderr = io.StringIO()
        patch.object(exporter.sys, "stderr", self.stderr).start()

    def write_cpa_credentials(self, token="kimi-access-token", expires_at=None, **fields):
        payload = {
            "type": "kimi-ai",
            "disabled": False,
            "base_url": "https://api.kimi.ai/coding",
            "access_token": token,
            "refresh_token": "kimi-refresh-token",
            "device_id": "kimi-device-id",
            "expired": datetime.fromtimestamp(
                expires_at if expires_at is not None else NOW + 900, timezone.utc
            ).isoformat(),
            **fields,
        }
        self.credentials.write_text(json.dumps(payload))

    def read_state(self):
        return json.loads(self.state.read_text())

    def success(self, payload=None):
        return io.StringIO(json.dumps(PAYLOAD if payload is None else payload))

    def test_exports_windows_without_writing_credentials_or_leaking_secrets(self):
        original = self.credentials.read_bytes()
        self.http.return_value = self.success()
        exporter.main()
        data = json.loads(self.output.read_text())
        self.assertEqual(
            data,
            {
                "five_hour_remaining": 79.8,
                "five_hour_resets_at": 1796190895,
                "monthly_remaining": 87.5,
                "monthly_resets_at": 1797379200,
                "monthly_code_remaining": 90.0,
                "monthly_code_resets_at": 1797379200,
                "sampled_at": NOW,
            },
        )
        req = self.http.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.kimi.ai/coding/v1/usages")
        self.assertEqual(req.get_header("Authorization"), "Bearer kimi-access-token")
        self.assertEqual(self.credentials.read_bytes(), original)
        self.assertEqual(os.stat(self.output).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.state).st_mode & 0o777, 0o600)
        combined = self.output.read_text() + self.state.read_text() + self.stderr.getvalue()
        for secret in ("kimi-access-token", "kimi-refresh-token", "kimi-device-id"):
            self.assertNotIn(secret, combined)

    def test_expired_token_waits_for_cpa_rotation(self):
        self.write_cpa_credentials(expires_at=NOW - 1)
        self.http.return_value = self.success()
        exporter.main()
        self.http.assert_not_called()
        self.assertEqual(self.output.read_bytes(), self.original_output)
        self.assertEqual(self.read_state()["status"], "token_expired")
        self.clock.return_value = NOW + 600
        self.write_cpa_credentials(token="rotated-kimi-token", expires_at=NOW + 1500)
        exporter.main()
        self.http.assert_called_once()
        self.assertEqual(self.read_state()["status"], "ok")

    def test_401_retries_once_when_cpa_rotated_token(self):
        def on_open(request, timeout=15):
            if request.get_header("Authorization") == "Bearer kimi-access-token":
                self.write_cpa_credentials(token="rotated-kimi-token", expires_at=NOW + 900)
                raise http_error(401)
            return self.success()

        self.http.side_effect = on_open
        exporter.main()
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.read_state()["status"], "ok")

    def test_401_blocks_unchanged_token_until_rotated(self):
        self.http.side_effect = http_error(401)
        exporter.main()
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.read_state()["status"], "authentication_rejected")
        self.assertEqual(self.output.read_bytes(), self.original_output)

        self.clock.return_value = NOW + 600
        exporter.main()
        self.assertEqual(self.http.call_count, 1)

        self.write_cpa_credentials(token="fresh-kimi-token", expires_at=NOW + 1500)
        self.http.side_effect = None
        self.http.return_value = self.success()
        exporter.main()
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.read_state()["status"], "ok")

    def test_429_respects_retry_after_and_exponential_backoff(self):
        self.http.side_effect = http_error(429, retry_after="900")
        exporter.main()
        state = self.read_state()
        self.assertEqual(state["status"], "rate_limited")
        self.assertEqual(state["next_attempt_at"], NOW + 900)
        self.assertEqual(self.output.read_bytes(), self.original_output)

    def test_unused_window_and_minor_overage_handling(self):
        payload = {
            "usages": {
                "limit_5h": {"used_ratio": 0, "reset_time": None},
                "limit_month_total": {"used_ratio": 1.02, "reset_time": "2026-12-16T00:00:00Z"},
            }
        }
        self.http.return_value = self.success(payload)
        exporter.main()
        data = json.loads(self.output.read_text())
        self.assertEqual(data["five_hour_remaining"], 100.0)
        self.assertEqual(data["five_hour_resets_at"], 0)
        self.assertEqual(data["monthly_remaining"], 0.0)
        self.assertNotIn("monthly_code_remaining", data)

    def test_limits_fallback_when_limit_5h_omitted(self):
        payload = {
            "limits": PAYLOAD["limits"],
            "usages": {
                "limit_month_code": {
                    "used_ratio": 0.25,
                    "reset_time": "2026-12-16T00:00:00Z",
                }
            },
        }
        self.http.return_value = self.success(payload)
        exporter.main()
        data = json.loads(self.output.read_text())
        self.assertEqual(data["five_hour_remaining"], 80.0)
        self.assertEqual(data["monthly_remaining"], 75.0)
        self.assertEqual(data["monthly_code_remaining"], 75.0)

    def test_rejects_disabled_or_untrusted_base_url(self):
        self.write_cpa_credentials(disabled=True)
        exporter.main()
        self.http.assert_not_called()
        self.assertEqual(self.read_state()["status"], "fetch_failed")

        for bad_url in (
            "https://evil.example/coding",
            "https://api.kimi.ai:8443/coding",
            "https://api.kimi.ai/other",
        ):
            self.clock.return_value += 14400
            self.write_cpa_credentials(base_url=bad_url)
            exporter.main()
            self.http.assert_not_called()
            self.assertEqual(self.read_state()["status"], "fetch_failed")

    def test_requires_state_file_env_var(self):
        with patch.dict(os.environ, {"KIMI_USAGE_STATE_FILE": ""}):
            with self.assertRaises(ValueError):
                exporter.main()

    def test_http_exception_records_transient_failure(self):
        self.http.side_effect = http.client.IncompleteRead(b"partial")
        exporter.main()
        state = self.read_state()
        self.assertEqual(state["status"], "fetch_failed")
        self.assertEqual(state["transient_failures"], 1)
        self.assertEqual(self.output.read_bytes(), self.original_output)


if __name__ == "__main__":
    unittest.main()
