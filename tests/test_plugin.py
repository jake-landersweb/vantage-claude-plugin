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

from attribution import begin_turn, git_observation, hook, set_turn_attribution
from configuration import (
    CLASSIFIER_ENDPOINT_ENV,
    CLASSIFIER_TOKEN_ENV,
    DEFAULT_CLASSIFIER_ENDPOINT,
    DEFAULT_INGEST_ENDPOINT,
    INGEST_ENDPOINT_ENV,
    SetupError,
    VantageHTTPError,
    classifier_state,
    ingest_endpoint,
    refresh_classifier,
)


CLASSIFIER_TOKEN = "vntg_cr_example.test.signature"


class PluginTest(unittest.TestCase):
    def setUp(self):
        isolated_env = patch.dict(os.environ)
        isolated_env.start()
        self.addCleanup(isolated_env.stop)
        for key in (CLASSIFIER_TOKEN_ENV, CLASSIFIER_ENDPOINT_ENV, INGEST_ENDPOINT_ENV, "VANTAGE_MCP_UNAVAILABLE"):
            os.environ.pop(key, None)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)

    def enable_classifier(self):
        os.environ[CLASSIFIER_TOKEN_ENV] = CLASSIFIER_TOKEN
        with patch("configuration.get_json", return_value={"classifier_markdown": "# Managed classifier"}):
            refresh_classifier(self.home)

    def test_managed_endpoints_require_https_or_loopback(self):
        self.assertEqual(ingest_endpoint(), DEFAULT_INGEST_ENDPOINT)
        for value in ("http://ingest.example.com", "https://", "https://user@ingest.example.com"):
            with self.subTest(value=value), patch.dict(os.environ, {INGEST_ENDPOINT_ENV: value}):
                with self.assertRaisesRegex(SetupError, INGEST_ENDPOINT_ENV):
                    ingest_endpoint()
        with patch.dict(os.environ, {INGEST_ENDPOINT_ENV: "http://127.0.0.1:9876"}):
            self.assertEqual(ingest_endpoint(), "http://127.0.0.1:9876/v1/logs")

    @patch("configuration.get_json", return_value={"classifier_markdown": "# Classifier"})
    def test_classifier_is_unavailable_on_missing_token_invalid_token_and_fetch_failure(self, fetch):
        self.assertIsNone(classifier_state(self.home))
        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: "invalid"}):
            refresh_classifier(self.home)
            fetch.assert_not_called()
            self.assertIsNone(classifier_state(self.home))
        staging = "https://api.staging.vantage.sh/plugins/classifier"
        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: CLASSIFIER_TOKEN, CLASSIFIER_ENDPOINT_ENV: staging}):
            refresh_classifier(self.home)
            fetch.assert_called_once_with(staging, CLASSIFIER_TOKEN)
            self.assertEqual(classifier_state(self.home)["markdown"], "# Classifier")
            with patch.dict(os.environ, {CLASSIFIER_ENDPOINT_ENV: DEFAULT_CLASSIFIER_ENDPOINT}):
                self.assertIsNone(classifier_state(self.home))
            fetch.side_effect = VantageHTTPError(401)
            refresh_classifier(self.home)
            self.assertIsNone(classifier_state(self.home))

    @patch("configuration.get_json", return_value={"classifier_markdown": "# Managed classifier"})
    def test_managed_classifier_connects_on_session_start_without_storing_the_token(self, fetch):
        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: CLASSIFIER_TOKEN}):
            self.assertIsNone(hook(self.home, {"hook_event_name": "SessionStart"}))
            fetch.assert_called_once_with(DEFAULT_CLASSIFIER_ENDPOINT, CLASSIFIER_TOKEN)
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
        self.assertFalse((self.home / "settings.json").exists())

    @patch("configuration.get_json")
    def test_classifier_refresh_preserves_the_rules_and_save_for_an_active_turn(self, fetch):
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "active-session",
            "prompt_id": "active-prompt",
            "cwd": str(self.home),
        }
        other_session = {"hook_event_name": "SessionStart", "session_id": "other-session"}
        managed_rules = "# Original managed classifier"
        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: CLASSIFIER_TOKEN}):
            fetch.return_value = {"classifier_markdown": managed_rules}
            hook(self.home, other_session)
            output = hook(self.home, payload)
            context = output["hookSpecificOutput"]["additionalContext"]
            path_text = context.split("read the classifier document at ", 1)[1]
            path, _ = json.JSONDecoder().raw_decode(path_text)
            snapshot = Path(path)
            self.assertEqual(snapshot.read_text(encoding="utf-8"), managed_rules)

            fetch.side_effect = VantageHTTPError(503)
            hook(self.home, other_session)
            self.assertIsNone(classifier_state(self.home))
            self.assertEqual(snapshot.read_text(encoding="utf-8"), managed_rules)
            set_turn_attribution(self.home, "active-session", "active-prompt", {"purpose": "research"})
            unclassified = {**payload, "session_id": "other-session", "prompt_id": "no-classifier"}
            self.assertIsNone(hook(self.home, unclassified))
            with self.assertRaisesRegex(SetupError, "has no classifier"):
                set_turn_attribution(self.home, "other-session", "no-classifier", {"purpose": "research"})

            fetch.side_effect = None
            fetch.return_value = {"classifier_markdown": "# Updated managed classifier"}
            hook(self.home, other_session)
            self.assertEqual(snapshot.read_text(encoding="utf-8"), managed_rules)
            set_turn_attribution(self.home, "active-session", "active-prompt", {"purpose": "design"})
            output = hook(self.home, {**payload, "prompt_id": "next-prompt"})
            context = output["hookSpecificOutput"]["additionalContext"]
            self.assertNotIn("Current attribution:", context)
            path_text = context.split("read the classifier document at ", 1)[1]
            path, _ = json.JSONDecoder().raw_decode(path_text)
            self.assertEqual(Path(path).read_text(encoding="utf-8"), "# Updated managed classifier")

    def test_hook_inherits_tags_and_rejects_stale_references(self):
        self.enable_classifier()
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
        self.assertNotIn("Current attribution:", additional_context)
        self.assertIn("set_turn_attribution", additional_context)
        self.assertIn("Handle routine attribution silently", additional_context)
        self.assertIn("credentials, personal data, or local file paths", additional_context)
        self.assertIn("read the classifier document", additional_context)

        set_turn_attribution(self.home, "session-1", prompt_id, {"purpose": "development"})
        output = hook(self.home, {**payload, "prompt_id": "next-prompt"})
        context = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn('Current attribution: {"purpose": "development"}', context)
        self.assertIn("Reuse it without reading the classifier or calling the tool", context)
        with self.assertRaisesRegex(SetupError, "no longer current"):
            set_turn_attribution(self.home, "session-1", prompt_id, {"purpose": "research"})
        set_turn_attribution(self.home, "session-1", "next-prompt", {})
        _, inherited = begin_turn(self.home, "session-1", "third-prompt", self.home)
        self.assertEqual(json.loads(inherited), {})
        _, inherited = begin_turn(self.home, "session-1", "fourth-prompt", self.home / "another-project")
        self.assertIsNone(inherited)

    @unittest.skipIf(os.name == "nt", "POSIX shell launcher fixture")
    def test_launcher_falls_back_without_python3_and_suppresses_mcp_instruction(self):
        self.enable_classifier()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        (bin_dir / "python").symlink_to(sys.executable)
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": "prompt",
            "cwd": str(self.home),
        }
        manifest = json.loads((SCRIPTS.parent / "hooks" / "hooks.json").read_text())
        rules = manifest["hooks"]
        self.assertEqual(set(rules), {"SessionStart", "UserPromptSubmit", "Stop"})
        self.assertFalse(rules["Stop"][0]["hooks"][0].get("async", False))
        result = subprocess.run(
            ["/bin/sh", str(SCRIPTS / "run_vantage_hook.sh")],
            env={**os.environ, "PATH": str(bin_dir), "CLAUDE_PLUGIN_ROOT": str(SCRIPTS.parent),
                 "CLAUDE_CONFIG_DIR": str(self.home)},
            input=json.dumps(payload), text=True, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout, "")
        self.assertTrue((self.home / "vantage" / "turns.sqlite3").exists())
        (bin_dir / "python3").symlink_to(sys.executable)
        result = subprocess.run(
            ["/bin/sh", str(SCRIPTS / "run_vantage_hook.sh")],
            env={**os.environ, "PATH": str(bin_dir), "CLAUDE_PLUGIN_ROOT": str(SCRIPTS.parent),
                 "CLAUDE_CONFIG_DIR": str(self.home)},
            input=json.dumps(payload), text=True, capture_output=True, check=True,
        )
        self.assertIn("set_turn_attribution", result.stdout)

    def test_git_observes_detached_head_and_ignores_git_environment_overrides(self):
        repository = self.home / "repo"
        repository.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-C", str(repository), *args], text=True).strip()

        git("init", "-q", "-b", "main")
        git("-c", "user.email=fixture@example.test", "-c", "user.name=Fixture",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "initial")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git("checkout", "-qb", "emily/EXAMPLE-123-fixture")
        attached_scope, attached = git_observation(repository)
        self.assertEqual(attached["branch"], "emily/EXAMPLE-123-fixture")
        self.assertEqual(attached["ticket"], "EXAMPLE-123")
        git("checkout", "-q", "--detach")
        with patch.dict(os.environ, {"GIT_DIR": "/invalid", "GIT_WORK_TREE": "/invalid",
                                     "GIT_CONFIG_COUNT": "invalid"}):
            detached_scope, detached = git_observation(repository)
        self.assertNotEqual(detached_scope, attached_scope)
        self.assertEqual(detached, {
            "repository": "repo", "branch": None, "commit": git("rev-parse", "HEAD"),
            "default_ref": "origin/main", "ticket": None,
        })

        # A gitfile and commondir mirror a linked checkout without adding a worktree.
        linked_root = self.home / "linked"
        linked_root.mkdir()
        linked_git = repository / ".git" / "worktrees" / "fixture"
        linked_git.mkdir(parents=True, exist_ok=True)
        (linked_root / ".git").write_text(f"gitdir: {linked_git}\n")
        (linked_git / "commondir").write_text("../..\n")
        (linked_git / "HEAD").write_text("ref: refs/heads/emily/EXAMPLE-123-fixture\n")
        linked_scope, linked = git_observation(linked_root)
        self.assertNotEqual(linked_scope, attached_scope)
        self.assertEqual(linked, attached)

    def test_tag_validation_matches_codex_limits(self):
        self.enable_classifier()
        begin_turn(self.home, "session", "prompt", self.home)
        set_turn_attribution(self.home, "session", "prompt", {"purpose": "a" * 512})
        for tags in ({"Purpose": "research"}, {"purpose": "a" * 513}, {"purpose": "a\nb"}):
            with self.subTest(tags=tags), self.assertRaises(SetupError):
                set_turn_attribution(self.home, "session", "prompt", tags)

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
        tool = listing["result"]["tools"][0]
        self.assertEqual(tool["name"], "set_turn_attribution")
        self.assertIn("Omitted dimensions are cleared", tool["description"])
        self.assertTrue(call["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
