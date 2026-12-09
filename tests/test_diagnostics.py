import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins" / "vantage" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import attribution_sender as sender
import diagnostics
from attribution import hook
from configuration import (
    CLASSIFIER_TOKEN_ENV,
    INGEST_ENDPOINT_ENV,
    INGEST_TOKEN_ENV,
    Identity,
    VantageHTTPError,
    classifier_state,
)
from outbox import outbox, queue_event, queue_status
from wire import event

TOKEN = "vntg_ti_test.diagnostics.signature"


class FakeResponse:
    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def read(self, _limit=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(INGEST_TOKEN_ENV, None)
        os.environ.pop(INGEST_ENDPOINT_ENV, None)
        os.environ.pop(CLASSIFIER_TOKEN_ENV, None)
        os.environ.pop("VANTAGE_MCP_UNAVAILABLE", None)
        validator = patch("diagnostics.validate_token", return_value=("account", ""))
        self.validator = validator.start()
        self.addCleanup(validator.stop)

    def test_diagnostics_endpoint_derives_from_ingest_endpoint(self):
        self.assertEqual(diagnostics.diagnostics_endpoint(), "https://ingest.vantage.sh/v1/diagnostics/logs")
        with patch.dict(os.environ, {INGEST_ENDPOINT_ENV: "https://ingest-staging.vantage.sh/v1/logs"}):
            self.assertEqual(
                diagnostics.diagnostics_endpoint(),
                "https://ingest-staging.vantage.sh/v1/diagnostics/logs",
            )

    def test_report_error_skips_without_valid_ingest_token(self):
        with patch("diagnostics.start_background") as start:
            self.assertFalse(diagnostics.report_error(self.home, "classifier_fetch_failed", "configuration"))
            start.assert_not_called()

    def test_report_error_sends_otlp_json_and_throttles_repeats(self):
        opener = MagicMock()
        opener.open.return_value = FakeResponse()
        with patch.dict(os.environ, {INGEST_TOKEN_ENV: TOKEN}), patch(
            "diagnostics.urllib.request.build_opener", return_value=opener
        ), patch("diagnostics.start_background") as start:
            for expected in (True, False):
                self.assertEqual(
                    diagnostics.report_error(
                        self.home,
                        "classifier_fetch_failed",
                        "configuration",
                        hook="SessionStart",
                        http_status=502,
                    ),
                    expected,
                )
            opener.open.assert_not_called()
            start.assert_called_once()
            script, payload = start.call_args.args
            self.assertEqual(script, SCRIPTS / "diagnostics.py")
            self.assertNotIn(TOKEN, payload)
            self.assertTrue(diagnostics.send_diagnostic(payload.encode("utf-8")))

        request = opener.open.call_args.args[0]
        self.assertEqual(opener.open.call_args.kwargs["timeout"], diagnostics.REQUEST_TIMEOUT)
        self.assertEqual(request.full_url, "https://ingest.vantage.sh/v1/diagnostics/logs")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertEqual(request.get_header("Content-type"), "application/json")

        payload = json.loads(request.data)
        resource_attrs = {item["key"]: item["value"] for item in payload["resourceLogs"][0]["resource"]["attributes"]}
        self.assertEqual(resource_attrs["service.name"], {"stringValue": "vantage-claude-plugin"})
        self.assertEqual(resource_attrs["process.runtime.name"], {"stringValue": "python"})
        self.assertIn("process.runtime.version", resource_attrs)

        record = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(record["severityText"], "ERROR")
        self.assertEqual(record["severityNumber"], 17)
        self.assertNotIn("body", record)
        record_attrs = {item["key"]: item["value"] for item in record["attributes"]}
        self.assertEqual(record_attrs["event.name"], {"stringValue": "plugin.error"})
        self.assertEqual(record_attrs["error.type"], {"stringValue": "classifier_fetch_failed"})
        self.assertEqual(record_attrs["vantage.component"], {"stringValue": "configuration"})
        self.assertEqual(record_attrs["vantage.hook"], {"stringValue": "SessionStart"})
        self.assertEqual(record_attrs["http.response.status_code"], {"intValue": "502"})

    def test_send_diagnostic_handles_transport_error(self):
        opener = MagicMock()
        opener.open.side_effect = HTTPError(
            "https://ingest.vantage.sh/v1/diagnostics/logs", 503, "Service Unavailable", {}, None
        )
        env = patch.dict(os.environ, {INGEST_TOKEN_ENV: TOKEN})
        with env, patch("diagnostics.urllib.request.build_opener", return_value=opener):
            self.assertFalse(diagnostics.send_diagnostic(b"{}"))

    def test_concurrent_callers_claim_each_interval_once(self):
        callers = 12
        barrier = threading.Barrier(callers)

        def claim(now):
            barrier.wait(timeout=10)
            return diagnostics.should_send(self.home, "same-key", now)

        expires_at = 100 + diagnostics.THROTTLE_SECONDS
        with ThreadPoolExecutor(max_workers=callers) as pool:
            for now, expected in ((100, 1), (expires_at - 1, 0), (expires_at, 1)):
                self.assertEqual(sum(pool.map(claim, [now] * callers)), expected)

    def test_unavailable_throttle_skips_delivery(self):
        (self.home / "vantage").touch()
        with patch.dict(os.environ, {INGEST_TOKEN_ENV: TOKEN}), patch("diagnostics.start_background") as start:
            self.assertFalse(diagnostics.report_error(self.home, "local_state_error", "attribution"))
            start.assert_not_called()

    def test_worker_launch_failure_is_best_effort(self):
        with patch.dict(os.environ, {INGEST_TOKEN_ENV: TOKEN}), patch(
            "diagnostics.start_background", side_effect=OSError()
        ):
            self.assertFalse(diagnostics.report_error(self.home, "local_state_error", "attribution"))

    def test_refresh_classifier_reports_http_failure(self):
        identity = Identity("https://ingest.vantage.sh/v1/logs", TOKEN, "fingerprint", "account")
        failed_fetch = patch("configuration.get_json", side_effect=VantageHTTPError(503))
        with outbox(self.home) as connection, failed_fetch, patch("diagnostics.report_error") as report:
            self.assertEqual(classifier_state(self.home, connection, identity, "SessionStart"), {})
        report.assert_called_once_with(
            self.home,
            "classifier_fetch_failed",
            "configuration",
            hook="SessionStart",
            http_status=503,
        )

    @patch("outbox.validate_token", return_value=("account", ""))
    @patch("attribution.git_observation", return_value=(None, {"git_user_email": "user@example.test"}))
    @patch("attribution.classifier_state", return_value={})
    @patch("attribution.start_sender")
    def test_mcp_unavailable_reports_warning(self, _sender, _classifier, _git, _validator):
        env = {INGEST_TOKEN_ENV: TOKEN, "VANTAGE_MCP_UNAVAILABLE": "1", "CLAUDE_CODE_VERSION": "2.1.326"}
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": "550e8400-e29b-41d4-a716-446655440000",
            "cwd": str(self.home),
        }
        with patch.dict(os.environ, env), patch("attribution.report_error") as report:
            self.assertIsNone(hook(self.home, payload))
        report.assert_called_once_with(
            self.home,
            "mcp_unavailable",
            "attribution",
            hook="UserPromptSubmit",
            severity="warn",
        )

    def test_export_failures_commit_before_reporting(self):
        identity = Identity("https://ingest.vantage.sh/v1/logs", TOKEN, "fingerprint", "account")

        def queue_turn(home, identifier):
            with outbox(home) as connection, connection:
                queue_event(
                    connection, identity.scope, identifier, 1000, event("turn_attribution", "session", None, {})
                )

        def queue_another_turn(home, *_args, **_kwargs):
            queue_turn(home, "next-turn")

        failures = (
            (429, "ingest_unavailable", (0, 0), 2, 0),
            (400, "ingest_rejected", (1, 0), 1, 1),
        )
        for status, code, result, pending, dead_letter in failures:
            home = self.home / code
            with self.subTest(status=status):
                queue_turn(home, "first-turn")
                with outbox(home) as connection, patch("attribution_sender.export", return_value=(status, "")):
                    with patch("attribution_sender.report_error", side_effect=queue_another_turn) as report:
                        self.assertEqual(sender.deliver(home, connection, identity), result)
                    report.assert_called_once_with(home, code, "attribution_sender", http_status=status)
                    counts = queue_status(connection, identity)
                    self.assertEqual((counts["pending"], counts["dead_letter"]), (pending, dead_letter))

    def test_worker_checks_organization_token_before_sending(self):
        self.validator.side_effect = VantageHTTPError(403)
        with patch.dict(os.environ, {INGEST_TOKEN_ENV: TOKEN}), patch(
            "diagnostics.urllib.request.build_opener"
        ) as opener:
            self.assertFalse(diagnostics.send_diagnostic(b"{}"))
            self.validator.assert_called_once_with("https://ingest.vantage.sh/v1/logs", TOKEN)
            opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
