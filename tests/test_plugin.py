import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "plugins" / "vantage" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from attribution import begin_turn, hook, set_turn_attribution
from configuration import (
    CLASSIFIER,
    CLASSIFIER_TOKEN_ENV,
    INGEST,
    SetupError,
    VantageHTTPError,
    classifier_state,
    configure_telemetry,
    disconnect_telemetry,
    read_json,
    refresh_classifier,
    status,
    write_json,
)


INGEST_TOKEN = "vntg_ti_example.test.signature"
NEW_INGEST_TOKEN = "vntg_ti_another.test.signature"
CLASSIFIER_TOKEN = "vntg_cr_example.test.signature"


class PluginTest(unittest.TestCase):
    def setUp(self):
        isolated_env = patch.dict(os.environ)
        isolated_env.start()
        self.addCleanup(isolated_env.stop)
        os.environ.pop(CLASSIFIER_TOKEN_ENV, None)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.settings = self.home / "settings.json"

    @patch("configuration.get_json", return_value={"ok": True, "provider": "claude_code"})
    def test_connect_rotate_and_disconnect_preserve_user_settings(self, validate):
        write_json(self.settings, {"theme": "dark", "env": {"OTHER_SETTING": "keep", "OTEL_LOGS_EXPORTER": "otlp"}})

        configure_telemetry(self.home, INGEST_TOKEN)
        validate.assert_called_with(f"{INGEST}/v1/token/validate", INGEST_TOKEN)
        self.assertTrue(status(self.home)["native_logs"])
        self.assertEqual(read_json(self.settings)["env"]["OTEL_LOG_USER_PROMPTS"], "0")

        configure_telemetry(self.home, NEW_INGEST_TOKEN)
        self.assertEqual(
            read_json(self.settings)["env"]["OTEL_EXPORTER_OTLP_LOGS_HEADERS"],
            f"authorization=Bearer {NEW_INGEST_TOKEN}",
        )
        self.assertNotIn(NEW_INGEST_TOKEN, (self.home / "vantage" / "managed-settings.json").read_text())
        edited = read_json(self.settings)
        edited["env"]["OTEL_METRICS_EXPORTER"] = "console"
        write_json(self.settings, edited)
        self.assertGreater(disconnect_telemetry(self.home), 0)
        self.assertEqual(
            read_json(self.settings),
            {"theme": "dark", "env": {
                "OTHER_SETTING": "keep", "OTEL_LOGS_EXPORTER": "otlp", "OTEL_METRICS_EXPORTER": "console"
            }},
        )
        self.assertEqual(disconnect_telemetry(self.home), 0)

    @patch("configuration.get_json", return_value={"ok": True, "provider": "codex"})
    def test_rejects_wrong_provider_and_keeps_existing_destination(self, validate):
        with self.assertRaisesRegex(SetupError, "Claude OpenTelemetry"):
            configure_telemetry(self.home, INGEST_TOKEN)
        self.assertFalse(self.settings.exists())

        unrelated = {"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://collector.example.com"}}
        write_json(self.settings, unrelated)
        with self.assertRaisesRegex(SetupError, "another OpenTelemetry destination"):
            configure_telemetry(self.home, INGEST_TOKEN)
        self.assertEqual(read_json(self.settings), unrelated)
        self.assertEqual(validate.call_count, 1)

    @patch("configuration.get_json")
    def test_refreshes_classifier_without_replacing_a_working_token_on_failed_setup(self, fetch):
        fetch.return_value = {"classifier_markdown": "# Classifier"}
        refresh_classifier(self.home, CLASSIFIER_TOKEN)
        fetch.assert_called_with(CLASSIFIER, CLASSIFIER_TOKEN)
        self.assertEqual(classifier_state(self.home)["markdown"], "# Classifier")

        fetch.side_effect = VantageHTTPError(401)
        with self.assertRaises(SetupError):
            refresh_classifier(self.home, "vntg_cr_invalid.test.signature")
        self.assertEqual(classifier_state(self.home)["markdown"], "# Classifier")
        with self.assertRaises(SetupError):
            refresh_classifier(self.home)
        self.assertIsNone(classifier_state(self.home))

    @patch("configuration.get_json", return_value={"classifier_markdown": "# Managed classifier"})
    def test_managed_classifier_connects_on_session_start_without_storing_the_token(self, fetch):
        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: CLASSIFIER_TOKEN}):
            self.assertIsNone(hook(self.home, {"hook_event_name": "SessionStart"}))
            fetch.assert_called_once_with(CLASSIFIER, CLASSIFIER_TOKEN)
            cache = self.home / "vantage" / "classifier.json"
            self.assertFalse((cache.parent / "classifier-token").exists())
            self.assertNotIn(CLASSIFIER_TOKEN, cache.read_text())
            prompt_id = "550e8400-e29b-41d4-a716-446655440000"
            begin_turn(self.home, "managed-session", prompt_id, self.home)
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "set_turn_attribution",
                    "arguments": {
                        "session_id": "managed-session",
                        "prompt_id": prompt_id,
                        "tags": {"purpose": "development"},
                    },
                },
            }
            response = subprocess.run(
                [sys.executable, "-E", "-s", "-B", str(SCRIPTS / "vantage.py"), "mcp"],
                env={**os.environ, "CLAUDE_CONFIG_DIR": str(self.home)},
                input=json.dumps(request) + "\n",
                text=True,
                capture_output=True,
                check=True,
            )
            result = json.loads(response.stdout)["result"]
            self.assertEqual(result["content"][0]["text"], "Turn attribution saved locally.")
            self.assertNotIn(CLASSIFIER_TOKEN, response.stdout)

        self.assertIsNone(classifier_state(self.home))

    @patch("configuration.get_json", return_value={"classifier_markdown": "# Same classifier"})
    def test_managed_token_takes_precedence_and_rotation_invalidates_old_attribution(self, fetch):
        refresh_classifier(self.home, CLASSIFIER_TOKEN)
        local_token_file = self.home / "vantage" / "classifier-token"
        prompt_id = "550e8400-e29b-41d4-a716-446655440000"
        begin_turn(self.home, "managed-session", prompt_id, self.home)

        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: "vntg_cr_rotated.test.signature"}):
            self.assertIsNone(classifier_state(self.home))
            hook(self.home, {"hook_event_name": "SessionStart"})
            fetch.assert_called_with(CLASSIFIER, "vntg_cr_rotated.test.signature")
            self.assertEqual(local_token_file.read_text().strip(), CLASSIFIER_TOKEN)
            with self.assertRaisesRegex(SetupError, "no longer current"):
                set_turn_attribution(self.home, "managed-session", prompt_id, {"purpose": "research"})
            _, inherited = begin_turn(self.home, "managed-session", "next-prompt", self.home)
            self.assertIsNone(inherited)

            fetch.side_effect = VantageHTTPError(401)
            with self.assertRaises(VantageHTTPError):
                refresh_classifier(self.home)
            self.assertIsNone(classifier_state(self.home))

    @patch("configuration.get_json", return_value={"classifier_markdown": "# Classifier"})
    def test_hook_inherits_tags_and_rejects_stale_references(self, _fetch):
        refresh_classifier(self.home, CLASSIFIER_TOKEN)
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session-1",
            "prompt_id": "550e8400-e29b-41d4-a716-446655440000",
            "cwd": str(self.home),
            "prompt": "do not persist this message",
            "transcript_path": "/example/secret.jsonl",
        }
        self.assertIsNone(hook(self.home, {key: value for key, value in payload.items() if key != "prompt_id"}))
        output = hook(self.home, payload)
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertNotIn(payload["prompt"], json.dumps(output))
        database_path = self.home / "vantage" / "turns.sqlite3"
        self.assertNotIn(payload["prompt"].encode(), database_path.read_bytes())
        self.assertNotIn(payload["transcript_path"].encode(), database_path.read_bytes())
        prompt_id = payload["prompt_id"]
        additional_context = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn(json.dumps({"session_id": "session-1", "prompt_id": prompt_id}), additional_context)
        self.assertNotIn("Current tags:", additional_context)

        set_turn_attribution(self.home, "session-1", prompt_id, {"purpose": "development"})
        _, inherited = begin_turn(self.home, "session-1", "next-prompt", self.home)
        self.assertEqual(json.loads(inherited), {"purpose": "development"})
        with self.assertRaisesRegex(SetupError, "no longer current"):
            set_turn_attribution(self.home, "session-1", prompt_id, {"purpose": "research"})
        set_turn_attribution(self.home, "session-1", "next-prompt", {})
        _, inherited = begin_turn(self.home, "session-1", "third-prompt", self.home)
        self.assertEqual(json.loads(inherited), {})
        _, inherited = begin_turn(self.home, "session-1", "fourth-prompt", self.home / "another-project")
        self.assertIsNone(inherited)

    def test_mcp_entry_point_lists_tool_and_returns_a_structured_error(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "set_turn_attribution",
                "arguments": {"session_id": "test-session", "prompt_id": "test-prompt", "tags": {}},
            }},
        ]
        result = subprocess.run(
            [sys.executable, "-E", "-s", "-B", str(SCRIPTS / "vantage.py"), "mcp"],
            env={**os.environ, "CLAUDE_CONFIG_DIR": str(self.home)},
            input="".join(json.dumps(request) + "\n" for request in requests),
            text=True,
            capture_output=True,
            check=True,
        )
        initialization, listing, call = map(json.loads, result.stdout.splitlines())
        self.assertEqual(initialization["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(listing["result"]["tools"][0]["name"], "set_turn_attribution")
        self.assertTrue(call["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
