from email.message import Message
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
from attribution import hook, set_turn_attribution
from configuration import CLASSIFIER_TOKEN_ENV, refresh_classifier, write_json


TOKEN = "vntg_ti_test.attribution.signature"
OTHER_TOKEN = "vntg_ti_other.attribution.signature"
CLASSIFIER = "vntg_cr_test.attribution.signature"


class SenderTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(sender.INGEST_TOKEN_ENV, None)
        os.environ.pop(CLASSIFIER_TOKEN_ENV, None)

    def managed(self, token=TOKEN):
        return patch.dict(os.environ, {sender.INGEST_TOKEN_ENV: token})

    def test_uses_individual_logs_token_and_respects_managed_credentials(self):
        write_json(self.home / "settings.json", {"env": {
            "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": sender.ENDPOINT,
            "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer {TOKEN}",
        }})
        self.assertEqual(sender.ingest_token(self.home), TOKEN)
        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: CLASSIFIER}):
            self.assertIsNone(sender.ingest_token(self.home))
            with self.managed(OTHER_TOKEN):
                self.assertEqual(sender.ingest_token(self.home), OTHER_TOKEN)

    @patch("attribution.start_sender")
    @patch("configuration.get_json", return_value={"classifier_markdown": "# Classifier"})
    @patch("attribution.git_observation", return_value=("repo", {"repository": "core", "branch": "main"}))
    @patch("attribution_sender.export")
    def test_stop_sends_completed_tags_once_and_excludes_hook_content(self, export, _git, _fetch, wake):
        refresh_classifier(self.home, CLASSIFIER)
        prompt_id = "550e8400-e29b-41d4-a716-446655440000"
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": prompt_id,
            "cwd": str(self.home),
        })
        set_turn_attribution(self.home, "session", prompt_id, {"ticket": "VAN-4159"})
        payload = {
            "hook_event_name": "Stop",
            "session_id": "session",
            "prompt_id": prompt_id,
            "last_assistant_message": "private response",
            "transcript_path": "/private/transcript.jsonl",
        }
        with self.managed():
            hook(self.home, {**payload, "prompt_id": "stale-prompt"})
            hook(self.home, {**payload, "prompt_id": None})
            self.assertEqual(sender.queue_status(self.home)["pending"], 0)
            hook(self.home, payload)
            hook(self.home, payload)
            self.assertEqual(wake.call_count, 3)
            self.assertEqual(sender.queue_status(self.home)["pending"], 1)
            self.assertEqual(sender.flush(self.home), 1)
            hook(self.home, payload)
            self.assertEqual(sender.flush(self.home), 0)
        rows, token = export.call_args.args
        self.assertEqual(token, TOKEN)
        serialized = sender.encode_logs(rows).decode()
        self.assertNotIn(TOKEN, serialized)
        self.assertNotIn(payload["last_assistant_message"], serialized)
        self.assertNotIn(payload["transcript_path"], serialized)
        event = json.loads(rows[0][2])
        self.assertEqual(event["prompt.id"], prompt_id)
        self.assertNotIn("turn.id", event)
        self.assertEqual(event["agent"], "claude_code")
        state = json.loads(event["state"])
        self.assertEqual(state["tags"], {"ticket": "VAN-4159"})
        self.assertEqual(state["git"], [{"facts": {"repository": "core", "branch": "main"}}])

    @patch("attribution_sender.export")
    def test_retries_same_events_after_backoff_and_keeps_other_credentials_separate(self, export):
        sender.queue_turn(self.home, TOKEN, "session", "turn", {}, {})
        with self.managed(OTHER_TOKEN):
            self.assertEqual(sender.flush(self.home), 0)
        export.assert_not_called()
        with self.managed(), patch("attribution_sender.time.time", return_value=100) as now:
            export.side_effect = [sender.ExportUnavailable(retry_after=15), None]
            self.assertEqual(sender.flush(self.home), 0)
            self.assertEqual(sender.queue_status(self.home)["pending"], 1)
            now.return_value = 114
            self.assertEqual(sender.flush(self.home), 0)
            self.assertEqual(export.call_count, 1)
            now.return_value = 115
            self.assertEqual(sender.flush(self.home), 1)
        first, second = export.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(sender.queue_status(self.home)["pending"], 0)

    @patch("attribution_sender.export", side_effect=sender.ExportRejected())
    def test_rejected_events_remain_available_without_another_send(self, export):
        sender.queue_turn(self.home, TOKEN, "session", "turn", {}, {})
        with self.managed():
            self.assertEqual(sender.flush(self.home), 0)
            self.assertEqual(sender.flush(self.home), 0)
        export.assert_called_once()
        self.assertEqual(sender.queue_status(self.home), {"pending": 0, "rejected": 1})

    @patch("attribution_sender.urllib.request.build_opener")
    def test_export_posts_otlp_json_with_bearer_and_checks_acknowledgment(self, opener):
        sender.queue_turn(self.home, TOKEN, "se-1", "tu-1", {}, {})
        with sender.outbox(self.home) as db:
            rows = db.execute("SELECT event_id, timestamp_ns, payload FROM events").fetchall()
        response = MagicMock()
        response.status = 200
        response.headers = Message()
        response.headers["Content-Type"] = "application/json"
        response.read.return_value = b"{}"
        transport = opener.return_value
        transport.open.return_value.__enter__.return_value = response

        sender.export(rows, TOKEN)
        request = transport.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://ingest.vantage.sh/v1/logs")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        resource = json.loads(request.data)["resourceLogs"][0]
        self.assertIn(sender.attribute("vantage.source", "claude_code_hook"), resource["resource"]["attributes"])
        event = resource["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(event["body"]["stringValue"], "vantage.turn_attribution")
        self.assertIn(sender.attribute("prompt.id", "tu-1"), event["attributes"])

        response.read.return_value = b'{"partialSuccess":{"rejectedLogRecords":"1"}}'
        with self.assertRaises(sender.ExportRejected):
            sender.export(rows, TOKEN)
        headers = Message()
        headers["Retry-After"] = "22"
        transport.open.side_effect = HTTPError(sender.ENDPOINT, 503, "retry", headers, None)
        with self.assertRaises(sender.ExportUnavailable) as error:
            sender.export(rows, TOKEN)
        self.assertEqual(error.exception.retry_after, 22)


if __name__ == "__main__":
    unittest.main()
