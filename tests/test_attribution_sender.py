from email.message import Message
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError


SCRIPTS = Path(__file__).resolve().parents[1] / "plugins" / "vantage" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import attribution_sender as sender
from attribution import connect, hook, set_turn_attribution
from configuration import CLASSIFIER_TOKEN_ENV, DEFAULT_INGEST_ENDPOINT, INGEST_ENDPOINT_ENV, write_json


TOKEN = "vntg_ti_test.attribution.signature"
OTHER_TOKEN = "vntg_ti_other.attribution.signature"


class SenderTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(sender.INGEST_TOKEN_ENV, None)
        os.environ.pop(INGEST_ENDPOINT_ENV, None)
        os.environ.pop(CLASSIFIER_TOKEN_ENV, None)
        report = patch("attribution_sender.report_error")
        self.report_error = report.start()
        self.addCleanup(report.stop)

    def managed(self, token=TOKEN):
        return patch.dict(os.environ, {sender.INGEST_TOKEN_ENV: token})

    def test_only_uses_managed_ingest_token(self):
        write_json(self.home / "settings.json", {"env": {
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": DEFAULT_INGEST_ENDPOINT,
            "OTEL_EXPORTER_OTLP_LOGS_HEADERS": f"Authorization=Bearer {TOKEN}",
        }})
        self.assertIsNone(sender.ingest_token())
        with self.managed(OTHER_TOKEN):
            self.assertEqual(sender.ingest_token(), OTHER_TOKEN)

    @patch("attribution.start_sender")
    @patch("attribution.classifier_state", return_value={"credential": "managed", "markdown": "# Classifier"})
    @patch("attribution.git_observation", return_value=("repo", {"repository": "core", "branch": "main"}))
    @patch("attribution_sender.export")
    def test_stop_sends_completed_tags_once_and_excludes_hook_content(self, export, _git, _classifier, wake):
        prompt_id = "550e8400-e29b-41d4-a716-446655440000"
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": prompt_id,
            "cwd": str(self.home),
        })
        set_turn_attribution(self.home, "session", prompt_id, {"ticket": "EXAMPLE-123"})
        payload = {
            "hook_event_name": "Stop",
            "session_id": "session",
            "prompt_id": prompt_id,
            "last_assistant_message": "private response",
            "transcript_path": "/private/transcript.jsonl",
        }
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit", "session_id": "session",
            "prompt_id": "next-prompt", "cwd": str(self.home),
        })
        pending_at_launch = []
        wake.side_effect = lambda home: pending_at_launch.append(sender.queue_status(home)["pending"])
        with self.managed():
            hook(self.home, {**payload, "prompt_id": "stale-prompt"})
            hook(self.home, {**payload, "prompt_id": None})
            self.assertEqual(sender.queue_status(self.home)["pending"], 0)
            hook(self.home, payload)
            hook(self.home, payload)
            self.assertEqual(pending_at_launch, [0, 1, 1])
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
        self.assertEqual(state["tags"], {
            "ticket": "EXAMPLE-123", "hooks_ran": "true", "classifier_ran": "true",
        })
        self.assertIs(state["hooks_ran"], True)
        self.assertIs(state["classifier_ran"], True)
        self.assertEqual(state["git"], [{"facts": {"repository": "core", "branch": "main"}}])

        with self.managed():
            hook(self.home, {**payload, "prompt_id": "next-prompt"})
            self.assertEqual(sender.flush(self.home), 1)
        rows, _ = export.call_args.args
        inherited = json.loads(json.loads(rows[0][2])["state"])
        self.assertEqual(inherited["tags"], {"ticket": "EXAMPLE-123", "hooks_ran": "true"})
        self.assertNotIn("classifier_ran", inherited)

    @patch("attribution.start_sender")
    @patch("attribution.git_observation", return_value=("repo", {
        "branch": "feature/ACME-1", "commit": "a" * 40, "ticket": "ACME-1",
    }))
    @patch("attribution_sender.export")
    def test_stop_exports_branch_ticket_without_a_classifier(self, export, _git, _wake):
        reference = {"session_id": "session", "prompt_id": "prompt"}
        with self.managed():
            self.assertIsNone(hook(self.home, {
                **reference, "hook_event_name": "UserPromptSubmit", "cwd": str(self.home),
            }))
            hook(self.home, {**reference, "hook_event_name": "Stop"})
            self.assertEqual(sender.flush(self.home), 1)
        rows, _ = export.call_args.args
        state = json.loads(json.loads(rows[0][2])["state"])
        self.assertEqual(state["tags"], {"ticket_id": "ACME-1", "hooks_ran": "true"})
        self.assertIs(state["hooks_ran"], True)
        self.assertNotIn("classifier_ran", state)
        self.assertEqual(state["git"], [{"facts": {
            "branch": "feature/ACME-1", "head": "a" * 40, "ticket": "ACME-1",
        }}])

    @patch("attribution.start_sender")
    @patch("attribution.classifier_state", return_value={"credential": "managed", "markdown": "# Classifier"})
    @patch("attribution_sender.export")
    def test_hooks_upgrade_an_existing_database_without_setup(self, export, _classifier, _wake):
        database = self.home / "vantage" / "turns.sqlite3"
        database.parent.mkdir()
        legacy = sqlite3.connect(database)
        try:
            legacy.executescript("""
                CREATE TABLE turns (
                    session_id TEXT PRIMARY KEY, turn_id TEXT NOT NULL, scope TEXT NOT NULL,
                    classifier TEXT NOT NULL, observation TEXT NOT NULL, tags TEXT
                );
                CREATE TABLE previous_turns (
                    session_id TEXT NOT NULL, turn_id TEXT NOT NULL, observation TEXT NOT NULL,
                    tags TEXT, superseded_at INTEGER NOT NULL, PRIMARY KEY (session_id, turn_id)
                );
            """)
            with legacy:
                legacy.execute(
                    "INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?)",
                    ("active", "old-active", "repo", "revision", "{}", json.dumps({"purpose": "research"})),
                )
                legacy.execute(
                    "INSERT INTO previous_turns VALUES (?, ?, ?, ?, ?)",
                    ("session", "old", "{}", json.dumps({"purpose": "development"}), int(time.time())),
                )
        finally:
            legacy.close()

        reference = {"session_id": "session", "prompt_id": "prompt"}
        submit = {**reference, "hook_event_name": "UserPromptSubmit", "cwd": str(self.home)}
        with self.managed():
            hook(self.home, {**reference, "prompt_id": "old", "hook_event_name": "Stop"})
            hook(self.home, {"session_id": "active", "prompt_id": "old-active", "hook_event_name": "Stop"})
            hook(self.home, submit)
            set_turn_attribution(self.home, "session", "prompt", {})
            hook(self.home, submit)
            with patch("attribution.git_observation", return_value=("scope", {"branch": "feature"})):
                hook(self.home, {**submit, "hook_event_name": "Stop"})
            self.assertEqual(sender.flush(self.home), 3)

        rows, _ = export.call_args.args
        old, old_active, saved = [json.loads(json.loads(row[2])["state"]) for row in rows]
        self.assertEqual(old["tags"], {"purpose": "development", "hooks_ran": "true"})
        self.assertEqual(old_active["tags"], {"purpose": "research", "hooks_ran": "true"})
        self.assertNotIn("classifier_ran", old)
        self.assertNotIn("classifier_ran", old_active)
        self.assertEqual(saved["tags"], {"hooks_ran": "true", "classifier_ran": "true"})
        self.assertIs(saved["classifier_ran"], True)
        self.assertEqual(saved["git"], [{"facts": {"branch": "feature"}}])
        self.assertEqual(saved["tag_sources"], {"hooks_ran": "plugin", "classifier_ran": "plugin"})
        with connect(self.home) as connection:
            tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertEqual(tables, {"turns", "previous_turns"})

    @patch("attribution.start_sender")
    @patch("attribution_sender.export")
    def test_stop_attributes_a_pr_opened_during_the_turn(self, export, _wake):
        reference = {"session_id": "session", "prompt_id": "prompt"}
        replies = {
            ("rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir"):
                f"{self.home}\n{self.home}/.git\n{self.home}/.git",
            ("symbolic-ref", "--quiet", "HEAD"): "refs/heads/main",
            ("rev-parse", "--quiet", "--verify", "HEAD^{commit}"): "a" * 40,
            ("remote", "get-url", "origin"): "git@github.com:org/core.git",
        }
        responses = [
            {"fork": False, "full_name": "org/core", "parent": None},
            [{
                "number": 7, "repo": "org/core", "ref": "feature", "sha": "b" * 40,
                "state": "open", "created_at": "2026-11-04T10:00:00Z", "title": "Fix attribution lookup",
            }],
        ]
        with self.managed(), patch(
            "attribution.git", side_effect=lambda cwd, *args: replies.get(args, "")
        ):
            hook(self.home, {
                **reference, "hook_event_name": "UserPromptSubmit", "cwd": str(self.home),
            })
            replies[("symbolic-ref", "--quiet", "HEAD")] = "refs/heads/feature"
            replies[("rev-parse", "--quiet", "--verify", "HEAD^{commit}")] = "b" * 40
            with patch("attribution.subprocess.run", side_effect=[
                subprocess.CompletedProcess([], 0, stdout=json.dumps(response)) for response in responses
            ]) as gh:
                hook(self.home, {**reference, "hook_event_name": "Stop", "cwd": str(self.home)})
                gh.assert_not_called()
                export.side_effect = sender.ExportUnavailable()
                self.assertEqual(sender.flush(self.home), 0)
                self.assertEqual(gh.call_count, 2)
                self.assertIn("head=org:feature", gh.call_args.args[0])
                self.assertIn("title", gh.call_args.args[0][-1])
                export.side_effect = None
                with patch("attribution_sender.time.time", return_value=time.time() + 60):
                    self.assertEqual(sender.flush(self.home), 1)
                self.assertEqual(gh.call_count, 2)
        rows, _ = export.call_args.args
        self.assertEqual(export.call_args_list[0], export.call_args_list[1])
        payload = json.loads(rows[0][2])
        self.assertNotIn("pending_github_pr", payload)
        state = json.loads(payload["state"])
        self.assertEqual(state["tags"], {
            "hooks_ran": "true",
            "pull_request_id": "org/core#7",
            "pull_request_url": "https://github.com/org/core/pull/7",
            "pull_request_provider": "github",
            "pull_request_opened_at": "2026-11-04T10:00:00Z",
            "pull_request_title": "Fix attribution lookup",
        })
        facts = state["git"][0]["facts"]
        self.assertEqual(facts["repository"], "github.com/org/core")
        self.assertEqual(facts["branch"], "feature")
        self.assertEqual(facts["head"], "b" * 40)

    @patch("attribution_sender.export")
    def test_classifier_ticket_overrides_branch_ticket(self, export):
        with self.managed():
            sender.queue_turn(
                self.home, TOKEN, "session", "prompt",
                {"branch": "feature/ACME-1", "ticket": "ACME-1"},
                {"ticket_id": "ACME-2", "hooks_ran": "false", "classifier_ran": "true"},
            )
            self.assertEqual(sender.flush(self.home), 1)
        rows, _ = export.call_args.args
        state = json.loads(json.loads(rows[0][2])["state"])
        self.assertEqual(state["tags"], {"ticket_id": "ACME-2", "hooks_ran": "true"})
        self.assertNotIn("classifier_ran", state)

    @patch("attribution_sender.export")
    def test_classifier_pr_tags_take_precedence_over_github(self, export):
        github_tags = {
            "pull_request_id": "org/core#7",
            "pull_request_url": "https://github.com/org/core/pull/7",
            "pull_request_provider": "github",
            "pull_request_title": "GitHub title",
        }
        facts = {"repository": "github.com/org/core", "branch": "feature"}
        with self.managed(), patch.object(sender, "github_pr_tags", return_value=github_tags):
            for number in (7, 8):
                with self.subTest(number=number):
                    classifier_tags = {
                        "pull_request_id": f"org/core#{number}",
                        "pull_request_title": "Classifier title",
                    }
                    sender.queue_turn(self.home, TOKEN, "session", str(number), facts, classifier_tags)
                    self.assertEqual(sender.flush(self.home), 1)
                    rows, _ = export.call_args.args
                    state = json.loads(json.loads(rows[0][2])["state"])
                    expected = {**github_tags, **classifier_tags} if number == 7 else classifier_tags
                    self.assertEqual(state["tags"], {**expected, "hooks_ran": "true"})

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

    @patch("attribution_sender.export")
    def test_a_cancelled_export_remains_queued_and_session_start_launches_a_sender(self, export):
        sender.queue_turn(self.home, TOKEN, "session", "prompt", {}, {})
        with self.managed():
            export.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                sender.flush(self.home)
            self.assertEqual(sender.queue_status(self.home)["pending"], 1)
            with patch("background.subprocess.Popen") as spawn:
                hook(self.home, {"hook_event_name": "SessionStart"})
                args, options = spawn.call_args
                self.assertEqual(args[0][-1], "flush-attribution")
                self.assertEqual(options["stdin"], subprocess.DEVNULL)
                self.assertEqual(options["stdout"], subprocess.DEVNULL)
                self.assertEqual(options["stderr"], subprocess.DEVNULL)
                if os.name == "nt":
                    self.assertTrue(options["creationflags"] & subprocess.DETACHED_PROCESS)
                else:
                    self.assertTrue(options["start_new_session"])
            export.side_effect = None
            self.assertEqual(sender.flush(self.home), 1)
        self.assertEqual(export.call_args_list[0], export.call_args_list[1])

    @patch("attribution_sender.export")
    def test_switching_destinations_does_not_send_queued_records_to_the_new_endpoint(self, export):
        with self.managed(), patch.dict(os.environ, {
            INGEST_ENDPOINT_ENV: "https://ingest-staging.vantage.sh/v1/logs",
        }):
            sender.queue_turn(self.home, TOKEN, "session", "staging-prompt", {}, {})
        with self.managed():
            self.assertEqual(sender.flush(self.home), 0)
        export.assert_not_called()
        with self.managed(), patch.dict(os.environ, {
            INGEST_ENDPOINT_ENV: "https://ingest-staging.vantage.sh/v1/logs",
        }):
            self.assertEqual(sender.flush(self.home), 1)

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
        manifest = json.loads((SCRIPTS.parent / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(request.get_header("User-agent"), f"vantage-claude-plugin/{manifest['version']}")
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
        transport.open.side_effect = HTTPError(DEFAULT_INGEST_ENDPOINT, 503, "retry", headers, None)
        with self.assertRaises(sender.ExportUnavailable) as error:
            sender.export(rows, TOKEN)
        self.assertEqual(error.exception.retry_after, 22)
        self.assertEqual(error.exception.http_status, 503)


if __name__ == "__main__":
    unittest.main()
