import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError


SCRIPTS = Path(__file__).resolve().parents[1] / "plugins" / "vantage" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import attribution_sender as sender
from attribution import hook
from configuration import (
    CLASSIFIER_TOKEN_ENV,
    INGEST_ENDPOINT_ENV,
    VantageHTTPError,
    refresh_classifier,
)
import diagnostics


TOKEN = "vntg_ti_test.diagnostics.signature"
CLASSIFIER_TOKEN = "vntg_cr_test.classifier.signature"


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
        os.environ.pop(diagnostics.INGEST_TOKEN_ENV, None)
        os.environ.pop(INGEST_ENDPOINT_ENV, None)
        os.environ.pop(CLASSIFIER_TOKEN_ENV, None)
        os.environ.pop("VANTAGE_MCP_UNAVAILABLE", None)

    def test_diagnostics_endpoint_derives_from_ingest_endpoint(self):
        self.assertEqual(diagnostics.diagnostics_endpoint(), "https://ingest.vantage.sh/v1/diagnostics/logs")
        with patch.dict(os.environ, {INGEST_ENDPOINT_ENV: "https://ingest-staging.vantage.sh/v1/logs"}):
            self.assertEqual(
                diagnostics.diagnostics_endpoint(),
                "https://ingest-staging.vantage.sh/v1/diagnostics/logs",
            )

    def test_report_error_skips_without_valid_ingest_token(self):
        with patch("diagnostics.urllib.request.build_opener") as opener:
            self.assertFalse(diagnostics.report_error(self.home, "classifier_fetch_failed", "configuration"))
            opener.assert_not_called()

    def test_report_error_sends_otlp_json_and_throttles_repeats(self):
        captured = []

        def open_request(request, timeout):
            captured.append((request, timeout))
            return FakeResponse(200, b"{}")

        opener = MagicMock()
        opener.open.side_effect = open_request

        with patch.dict(os.environ, {diagnostics.INGEST_TOKEN_ENV: TOKEN}):
            with patch("diagnostics.urllib.request.build_opener", return_value=opener):
                sent = diagnostics.report_error(
                    self.home,
                    "classifier_fetch_failed",
                    "configuration",
                    hook="SessionStart",
                    http_status=502,
                )
                self.assertTrue(sent)
                # Repeated identical error within throttle window is suppressed.
                self.assertFalse(
                    diagnostics.report_error(
                        self.home,
                        "classifier_fetch_failed",
                        "configuration",
                        hook="SessionStart",
                        http_status=502,
                    )
                )

        self.assertEqual(len(captured), 1)
        request, timeout = captured[0]
        self.assertEqual(timeout, diagnostics.REQUEST_TIMEOUT)
        self.assertEqual(request.full_url, "https://ingest.vantage.sh/v1/diagnostics/logs")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertEqual(request.get_header("Content-type"), "application/json")

        payload = json.loads(request.data)
        resource_attrs = {
            item["key"]: item["value"]
            for item in payload["resourceLogs"][0]["resource"]["attributes"]
        }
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

    def test_report_error_fails_open_on_transport_error(self):
        opener = MagicMock()
        opener.open.side_effect = HTTPError(
            "https://ingest.vantage.sh/v1/diagnostics/logs", 503, "Service Unavailable", {}, None
        )
        with patch.dict(os.environ, {diagnostics.INGEST_TOKEN_ENV: TOKEN}):
            with patch("diagnostics.urllib.request.build_opener", return_value=opener):
                self.assertFalse(diagnostics.report_error(self.home, "ingest_unavailable", "attribution_sender"))

    def test_refresh_classifier_reports_http_failure(self):
        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: CLASSIFIER_TOKEN}):
            with patch("configuration.get_json", side_effect=VantageHTTPError(503)):
                with patch("diagnostics.report_error") as report:
                    refresh_classifier(self.home)
        report.assert_called_once_with(
            self.home,
            "classifier_fetch_failed",
            "configuration",
            hook="SessionStart",
            http_status=503,
        )

    def test_mcp_unavailable_reports_warning(self):
        with patch.dict(os.environ, {"VANTAGE_MCP_UNAVAILABLE": "1"}):
            with patch("attribution.git_observation", return_value=("repo", {"repository": "core"})):
                with patch("attribution.report_error") as report:
                    result = hook(self.home, {
                        "hook_event_name": "UserPromptSubmit",
                        "session_id": "session",
                        "prompt_id": "550e8400-e29b-41d4-a716-446655440000",
                        "cwd": str(self.home),
                    })
        self.assertIsNone(result)
        report.assert_called_once_with(
            self.home,
            "mcp_unavailable",
            "attribution",
            hook="UserPromptSubmit",
            severity="warn",
        )

    def test_flush_reports_ingest_unavailable_and_rejected(self):
        with patch.dict(os.environ, {sender.INGEST_TOKEN_ENV: TOKEN}):
            sender.queue_turn(
                self.home,
                TOKEN,
                "session",
                "550e8400-e29b-41d4-a716-446655440000",
                {"repository": "core"},
                {},
            )
            with patch("attribution_sender.export", side_effect=sender.ExportUnavailable(retry_after=10, http_status=429)):
                with patch("attribution_sender.report_error") as report:
                    self.assertEqual(sender.flush(self.home), 0)
            report.assert_called_once_with(
                self.home, "ingest_unavailable", "attribution_sender", http_status=429
            )


if __name__ == "__main__":
    unittest.main()
