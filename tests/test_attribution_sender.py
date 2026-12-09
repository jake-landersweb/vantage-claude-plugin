import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins" / "vantage" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from attribution_sender import deliver, enrich_turns, remove, run_sender, urllib_request
from configuration import (
    INGEST_ENDPOINT_ENV,
    INGEST_TOKEN_ENV,
    Identity,
    SetupError,
    VantageHTTPError,
    digest,
    get_json,
)
from outbox import (
    DAY,
    RETENTION,
    outbox,
    prune,
    queue_event,
    queue_status,
    resolve_identity,
)
from wire import encode_logs, event

TOKEN = "vntg_ti_test.attribution.signature"
ROTATED = "vntg_ti_another.attribution.signature"


class SenderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        environment = patch.dict(os.environ, {INGEST_TOKEN_ENV: TOKEN})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(INGEST_ENDPOINT_ENV, None)
        validator = patch("outbox.validate_token", return_value=("account-a", ""))
        self.validator = validator.start()
        self.addCleanup(validator.stop)
        login = patch("attribution_sender.github_login", return_value="verified-dev")
        self.login = login.start()
        self.addCleanup(login.stop)
        report = patch("attribution_sender.report_error")
        report.start()
        self.addCleanup(report.stop)

    def queue(self, db, identity, identifier="id", facts=None, lookup=False, tags=None):
        data = event(
            "turn_attribution",
            "session",
            identifier,
            facts or {},
            tags=tags,
            environment={"os": "linux", "arch": "x86_64"},
        )
        with db:
            queue_event(db, identity.scope, identifier, time.time_ns(), data, lookup=lookup)

    def test_token_rotation_preserves_queue_and_new_accounts_are_isolated(self):
        with outbox(self.home) as db:
            original = resolve_identity(db)
            self.queue(db, original, "old-turn")
            with patch.dict(
                os.environ, {INGEST_TOKEN_ENV: ROTATED, INGEST_ENDPOINT_ENV: "https://INGEST.VANTAGE.SH:443/"}
            ):
                rotated = resolve_identity(db)
                self.assertNotEqual(rotated.fingerprint, original.fingerprint)
                self.assertEqual(rotated.scope, original.scope)
                with patch("attribution_sender.export", return_value=(200, "")) as upload:
                    self.assertEqual(deliver(self.home, db, rotated), (1, 1))
                    self.assertEqual(upload.call_args.args[0][0]["id"], "old-turn")
                    self.assertEqual(upload.call_args.args[1].token, ROTATED)
            self.validator.return_value = ("account-b", "")
            with patch.dict(os.environ, {INGEST_TOKEN_ENV: "vntg_ti_third.attribution.signature"}):
                self.assertNotEqual(resolve_identity(db).scope, original.scope)
            self.validator.return_value = ("account-a", "")
            with patch.dict(os.environ, {INGEST_ENDPOINT_ENV: "https://other.example.test/v1/logs"}):
                different = resolve_identity(db)
                self.assertNotEqual(different.scope, original.scope)
                self.assertEqual(queue_status(db, different)["pending"], 0)

    def test_offline_new_token_promotes_only_its_verified_rows(self):
        self.validator.side_effect = SetupError("offline")
        with outbox(self.home) as db:
            unknown = resolve_identity(db)
            self.assertEqual(unknown.reason, "unavailable")
            self.queue(db, unknown)
            self.validator.side_effect = None
            with db:
                db.execute("UPDATE auth SET checked_at = 0")
            verified = resolve_identity(db)
            self.assertNotEqual(unknown.scope, verified.scope)
            self.assertEqual(queue_status(db, verified)["pending"], 1)
            self.assertEqual(queue_status(db, unknown)["pending"], 0)

    def test_personal_or_disabled_identity_cannot_export(self):
        self.validator.side_effect = VantageHTTPError(403, "requires an organization token")
        with outbox(self.home) as db:
            identity = resolve_identity(db)
            self.assertFalse(identity.account)
            self.assertEqual(queue_status(db, identity)["auth"], "requires an organization token")
        with patch("attribution_sender.export") as upload:
            self.assertEqual(run_sender(self.home)["sent"], 0)
            upload.assert_not_called()

    def test_status_classifies_delivery_and_preserves_auth_refused_records(self):
        with outbox(self.home) as db:
            identity = resolve_identity(db)
            for code, expected in (
                (401, "pending"),
                (403, "pending"),
                (408, "pending"),
                (429, "pending"),
                (502, "pending"),
                (400, "dead_letter"),
                (404, "dead_letter"),
                (422, "dead_letter"),
                (200, "sent"),
            ):
                with self.subTest(code=code):
                    self.queue(db, identity, "id", {"code": code})
                    with patch("attribution_sender.export", return_value=(code, "120")):
                        deliver(self.home, db, identity, ignore_backoff=True)
                    row = db.execute("SELECT status FROM events").fetchone()[0]
                    self.assertEqual(row, expected)
                    status = queue_status(db, identity)
                    if code in (401, 403):
                        self.assertIn(str(code), status["auth"])
                    if expected == "pending":
                        self.assertGreater(status["retry_at"], time.time() + 100)
                    if expected == "sent":
                        self.assertGreater(status["last_ack"], time.time() - 5)

    def test_auth_backoff_does_not_block_rotated_token(self):
        with outbox(self.home) as db:
            old = resolve_identity(db)
            self.queue(db, old)
            with patch("attribution_sender.export", return_value=(401, "")):
                deliver(self.home, db, old)
            with patch.dict(os.environ, {INGEST_TOKEN_ENV: ROTATED}):
                new = resolve_identity(db)
                with patch("attribution_sender.export", return_value=(200, "")) as upload:
                    self.assertEqual(deliver(self.home, db, new), (1, 1))
                    self.assertEqual(upload.call_args.args[1].token, ROTATED)

    def test_inflight_ack_does_not_erase_stop_revision(self):
        with outbox(self.home) as db:
            identity = resolve_identity(db)
            self.queue(db, identity)

            def upload(rows, _):
                with outbox(self.home) as concurrent:
                    self.queue(concurrent, identity, facts={"ended_ns": 10})
                return 200, ""

            with patch("attribution_sender.export", side_effect=upload):
                self.assertEqual(deliver(self.home, db, identity), (1, 1))
            self.assertEqual(queue_status(db, identity)["pending"], 1)
            self.assertEqual(json.loads(db.execute("SELECT document FROM events").fetchone()[0])["ended_ns"], 10)

    def test_pr_retry_preserves_origin_device_and_skips_default(self):
        with outbox(self.home) as db:
            identity = resolve_identity(db)
            facts = {"repository": "github.com/org/repo", "branch": "feature", "head": "a" * 40, "ended_ns": 25}
            self.queue(db, identity, facts=facts, lookup=True)
            self.queue(db, identity, "default", {**facts, "branch": "main", "branch_is_default": True}, lookup=True)
            pr = {
                "pull_request_id": "org/repo#12",
                "pull_request_url": "https://github.com/org/repo/pull/12",
                "pull_request_title": "Fixture PR",
            }
            with patch("attribution_sender.github_pr_tags", side_effect=[{}, pr]) as lookup:
                enrich_turns(db, identity)
                row = db.execute("SELECT * FROM events WHERE id = 'id'").fetchone()
                self.assertGreater(row["lookup_at"], time.time())
                self.assertEqual(lookup.call_count, 1)
                with db:
                    db.execute("UPDATE events SET lookup_at = 0 WHERE id = 'id'")
                enrich_turns(db, identity)
                self.assertEqual(lookup.call_count, 2)
            enriched = db.execute("SELECT * FROM events WHERE id = 'id'").fetchone()
            document = json.loads(enriched["document"])
            self.assertGreater(enriched["revision"], row["revision"])
            self.assertIsNone(enriched["lookup_at"])
            self.assertEqual(document["vntg.meta.github_login"], "verified-dev")
            self.assertEqual(document["vntg.tag.pull_request_title"], "Fixture PR")
            self.assertEqual(document["pr_number"], 12)
            self.assertEqual(document["vntg.env.os"], "linux")
            self.assertEqual(document["vntg.env.arch"], "x86_64")
            self.assertEqual(document["ended_ns"], 25)

    def test_classifier_pr_tags_take_precedence_over_github(self):
        facts = {"repository": "github.com/org/repo", "branch": "feature", "ended_ns": 25}
        github_tags = {
            "pull_request_id": "org/repo#12",
            "pull_request_url": "https://github.com/org/repo/pull/12",
            "pull_request_provider": "github",
            "pull_request_title": "GitHub title",
        }
        conflicts = {
            "pull_request_id": "org/repo#13",
            "pull_request_url": "https://github.com/org/repo/pull/13",
            "pull_request_provider": "gitlab",
        }
        matching_tags = {"pull_request_id": "org/repo#12", "pull_request_title": "Classifier title"}
        full_tags = {**matching_tags, **{f"category{i}": "value" for i in range(30)}}
        with outbox(self.home) as db, patch("attribution_sender.github_pr_tags", return_value=github_tags):
            identity = resolve_identity(db)
            self.queue(db, identity, "matching", facts, lookup=True, tags=matching_tags)
            self.queue(db, identity, "full", facts, lookup=True, tags=full_tags)
            for key, value in conflicts.items():
                self.queue(db, identity, key, facts, lookup=True, tags={**matching_tags, key: value})
            enrich_turns(db, identity)

            expected = {
                "matching": {**github_tags, **matching_tags},
                "full": full_tags,
                **{key: {**matching_tags, key: value} for key, value in conflicts.items()},
            }
            for row in db.execute("SELECT id, document FROM events"):
                with self.subTest(case=row["id"]):
                    document = json.loads(row["document"])
                    tags = {
                        key[len("vntg.tag.") :]: value
                        for key, value in document.items()
                        if key.startswith("vntg.tag.")
                    }
                    self.assertEqual(tags, expected[row["id"]])
                    self.assertEqual(document.get("pr_number"), None if row["id"] in conflicts else 12)

    def test_ttl_prunes_payload_without_reusing_an_old_revision(self):
        with outbox(self.home) as db:
            identity = resolve_identity(db)
            self.queue(db, identity)
            old = db.execute("SELECT revision FROM events").fetchone()[0]
            with db:
                db.execute("UPDATE events SET updated_at = ?", (time.time() - RETENTION - DAY,))
            prune(db, time.time())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        with outbox(self.home) as db:
            self.queue(db, identity)
            self.assertGreater(db.execute("SELECT revision FROM events").fetchone()[0], old)

    def test_upgrade_drains_pending_events_for_the_matching_legacy_credential(self):
        directory = self.home / "vantage"
        directory.mkdir()
        legacy = directory / "attribution-outbox.sqlite3"
        timestamp = time.time_ns()
        payload = json.dumps(
            {
                "session.id": "legacy-session",
                "prompt.id": "legacy-prompt",
                "state": json.dumps(
                    {"ended_ns": timestamp, "classifier_ran": True, "tags": {"purpose": "development"}}
                ),
            }
        )
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute("CREATE TABLE events (credential TEXT, timestamp_ns INTEGER, payload TEXT, status TEXT)")
            db.executemany(
                "INSERT INTO events VALUES (?, ?, ?, ?)",
                [
                    (digest(TOKEN), timestamp, payload, "pending"),
                    (digest(ROTATED), timestamp, payload.replace("legacy-prompt", "other-prompt"), "pending"),
                ],
            )
        with patch("attribution_sender.export", return_value=(200, "")) as upload:
            self.assertEqual(run_sender(self.home)["sent"], 1)
            self.assertEqual(run_sender(self.home)["sent"], 0)
        upload.assert_called_once()
        data = json.loads(upload.call_args.args[0][0]["document"])
        self.assertEqual(data["prompt.id"], "legacy-prompt")
        self.assertEqual(data["vntg.tag.purpose"], "development")
        self.assertEqual(data["vntg.tag.classifier_ran"], "true")
        self.assertEqual(data["vntg.meta.tag_sources"], {"hooks_ran": "plugin", "classifier_ran": "plugin"})
        self.assertEqual(data["event.name"], "vntg.event.turn_attribution")

    def test_remove_attempts_delivery_once_and_removes_only_plugin_state(self):
        (self.home / "settings.json").write_text("{}")
        with outbox(self.home) as db:
            identity = resolve_identity(db)
            self.queue(db, identity)
        with patch("attribution_sender.export", return_value=(503, "")) as upload:
            self.assertEqual(remove(self.home), 0)
            upload.assert_called_once()
        self.assertFalse((self.home / "vantage").exists())
        self.assertTrue((self.home / "settings.json").is_file())

    def test_transport_posts_protobuf_and_handles_partial_response_as_delivery(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                requests.append((self.path, dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
                # ExportLogsServiceResponse.partial_success.rejected_log_records = 1.
                body = b"\x0a\x02\x08\x01"
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:

            def request_loop():
                for _ in range(2 if shutil.which("curl") else 1):
                    server.handle_request()

            thread = threading.Thread(target=request_loop, daemon=True)
            server.timeout = 5
            thread.start()
            identity = Identity(f"http://127.0.0.1:{server.server_port}/v1/logs", TOKEN, "fingerprint", "account")
            with outbox(self.home) as db:
                data = event("git_commit", "session", None, {"head_distance": [2, 5], "in_default": False})
                with db:
                    queue_event(db, identity.scope, "id", time.time_ns(), data)
                rows = db.execute("SELECT * FROM events").fetchall()
                body = encode_logs(rows)
                self.assertEqual(urllib_request(identity, body), (200, ""))
                if shutil.which("curl"):
                    self.assertEqual(deliver(self.home, db, identity), (1, 1))
                    self.assertEqual(queue_status(db, identity)["pending"], 0)
                thread.join(timeout=5)
        for path, headers, received in requests:
            self.assertEqual(path, "/v1/logs")
            self.assertEqual(headers["Authorization"], f"Bearer {TOKEN}")
            self.assertEqual(headers["Content-Type"], "application/x-protobuf")
            self.assertEqual(body, received)
            self.assertIn(b"vntg.event.git_commit", received)
            self.assertIn(b"vntg.event.revision", received)


class ValidationTest(unittest.TestCase):
    def test_classifier_handles_http_errors_without_response_streams(self):
        endpoint = "https://example.test/plugins/classifier"
        with patch("configuration.urllib.request.build_opener") as opener:
            open_request = opener.return_value.open
            open_request.side_effect = HTTPError(endpoint, 304, "Not Modified", Message(), None)
            self.assertEqual(get_json(endpoint, TOKEN, '"v1"'), (None, '"v1"'))
            open_request.side_effect = HTTPError(endpoint, 401, "Unauthorized", Message(), None)
            with self.assertRaises(VantageHTTPError) as raised:
                get_json(endpoint, TOKEN)
            self.assertEqual(raised.exception.code, 401)

    def test_urllib_transport_reads_retry_after_without_response_stream(self):
        identity = Identity("https://example.test/v1/logs", TOKEN, "fingerprint", "account")
        headers = Message()
        headers["Retry-After"] = "15"
        with patch("attribution_sender.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(
                identity.endpoint, 429, "Too Many Requests", headers, None
            )
            self.assertEqual(urllib_request(identity, b"payload"), (429, "15"))

    def test_validates_account_from_server_and_rejects_personal_and_wrong_tool(self):
        from configuration import validate_token

        endpoint = "https://HOST/v1/logs"
        response = {"ok": True, "account": "opaque-account", "enabled_tools": ["claude_code"], "kind": "organization"}
        with patch("configuration.get_json", return_value=(response, None)) as get:
            self.assertEqual(validate_token(endpoint, TOKEN), ("opaque-account", ""))
            get.assert_called_once_with("https://HOST/v1/token/validate", TOKEN)
            for wrong in ({"kind": "personal"}, {"enabled_tools": ["codex"]}):
                get.return_value = ({**response, **wrong}, None)
                with self.assertRaises(VantageHTTPError):
                    validate_token(endpoint, TOKEN)


if __name__ == "__main__":
    unittest.main()
