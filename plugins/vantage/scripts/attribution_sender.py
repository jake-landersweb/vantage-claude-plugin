from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import sqlite3
import time
import urllib.error
import urllib.request
import uuid

from background import start_background
from configuration import (
    DEFAULT_INGEST_ENDPOINT,
    NoRedirect,
    SetupError,
    digest,
    ingest_endpoint,
    private_dir,
    read_json,
    token_ok,
)
from diagnostics import report_error
from github import github_pr_tags


INGEST_TOKEN_ENV = "VANTAGE_CLAUDE_INGEST_TOKEN"
MANIFEST = Path(__file__).resolve().parents[1] / ".claude-plugin" / "plugin.json"
VERSION = read_json(MANIFEST).get("version", "unknown")
EVENT_NAME = "vantage.turn_attribution"
SERVICE_NAME = "vantage-agent-hook"
BATCH_SIZE = 32
RECEIPT_LIFETIME = 7 * 24 * 60 * 60
MAX_RESPONSE_BYTES = 16 * 1024
TRANSPORT_ERRORS = (OSError, http.client.HTTPException, ValueError)


class ExportRejected(Exception):
    def __init__(self, http_status=None):
        self.http_status = http_status


class ExportUnavailable(Exception):
    def __init__(self, retry_after=0, http_status=None):
        self.retry_after = retry_after
        self.http_status = http_status


def ingest_token():
    token = os.environ.get(INGEST_TOKEN_ENV)
    return token if token_ok(token, "vntg_ti_") else None


def queue_credential(token, destination):
    # Keep production entries made by older plugin versions drainable.
    return digest(token if destination == DEFAULT_INGEST_ENDPOINT else destination + "\0" + token)


def database_path(home, name):
    path = private_dir(home) / name
    if path.is_symlink():
        raise SetupError("Vantage sender state must use a regular file.")
    return path


@contextmanager
def outbox(home):
    connection = sqlite3.connect(str(database_path(home, "attribution-outbox.sqlite3")), timeout=2)
    try:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                credential TEXT NOT NULL,
                timestamp_ns INTEGER NOT NULL,
                payload TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE INDEX IF NOT EXISTS pending_events
                ON events (credential, timestamp_ns) WHERE status = 'pending';
            CREATE TABLE IF NOT EXISTS retries (
                credential TEXT PRIMARY KEY,
                failures INTEGER NOT NULL,
                retry_at REAL NOT NULL
            );
        """)
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def sender_lock(home):
    connection = sqlite3.connect(str(database_path(home, "attribution-sender.sqlite3")), timeout=0)
    try:
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if "database is locked" not in str(error):
                raise
            yield False
        else:
            yield True
    finally:
        connection.close()


def queue_turn(home, token, session_id, prompt_id, observation, tags, *, classifier_ran=False):
    ended_ns = time.time_ns()
    event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"vantage/claude_code/turn/{session_id}/{prompt_id}"))
    facts = {
        key: observation[key]
        for key in ("repository", "branch", "default_ref", "ticket")
        if isinstance(observation.get(key), str)
    }
    commit = observation.get("commit")
    if isinstance(commit, str):
        facts["head"] = commit
    git_tags = {"ticket_id": facts["ticket"]} if facts.get("ticket") else {}
    classifier_tags = {name: value for name, value in tags.items() if name not in ("hooks_ran", "classifier_ran")}
    execution = {"hooks_ran": True}
    if classifier_ran:
        execution["classifier_ran"] = True
    state = {
        "ended_ns": ended_ns,
        "git": [{"facts": facts}] if facts else [],
        "tags": {**git_tags, **classifier_tags, **dict.fromkeys(execution, "true")},
        "tag_sources": dict.fromkeys(execution, "plugin"),
        **execution,
    }
    payload = {
        "agent": "claude_code",
        "event.name": EVENT_NAME,
        "event_id": event_id,
        "session.id": session_id,
        "prompt.id": prompt_id,
        "revision": 1,
        "state": json.dumps(state, separators=(",", ":"), sort_keys=True),
        "vantage.capture.source": "Stop",
        "vantage.plugin.version": VERSION,
        "vantage.schema.version": "1",
    }
    if facts.get("branch") and facts.get("repository", "").startswith("github.com/"):
        payload["pending_github_pr"] = True
    with outbox(home) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO events (event_id, credential, timestamp_ns, payload) VALUES (?, ?, ?, ?)",
            (event_id, queue_credential(token, ingest_endpoint()), ended_ns, json.dumps(payload, separators=(",", ":"))),
        )


def attribute(key, value):
    encoded = {"intValue": str(value)} if type(value) is int else {"stringValue": value}
    return {"key": key, "value": encoded}


def encode_logs(rows):
    records = [
        {
            "timeUnixNano": str(timestamp),
            "body": {"stringValue": EVENT_NAME},
            "attributes": [attribute(key, value) for key, value in json.loads(payload).items()],
        }
        for _, timestamp, payload in rows
    ]
    return json.dumps({
        "resourceLogs": [{
            "resource": {
                "attributes": [
                    attribute("service.name", SERVICE_NAME),
                    attribute("vantage.source", "claude_code_hook"),
                ]
            },
            "scopeLogs": [{"scope": {"name": SERVICE_NAME}, "logRecords": records}],
        }]
    }, separators=(",", ":")).encode()


def export(rows, token):
    request = urllib.request.Request(
        ingest_endpoint(),
        data=encode_logs(rows),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"vantage-claude-plugin/{VERSION}",
        },
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=4) as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ExportUnavailable(http_status=response.status)
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        retry_after = error.headers.get("Retry-After", "")
        code = error.code
        if error.fp is not None:
            error.close()
        if code in (400, 413):
            raise ExportRejected(http_status=code) from None
        if retry_after.isascii() and retry_after.isdigit() and len(retry_after) <= 7:
            raise ExportUnavailable(int(retry_after), http_status=code) from None
        raise ExportUnavailable(http_status=code) from None
    except TRANSPORT_ERRORS as error:
        raise ExportUnavailable() from error
    if len(body) > MAX_RESPONSE_BYTES:
        raise ExportUnavailable()
    try:
        result = json.loads(body)
    except ValueError as error:
        raise ExportUnavailable() from error
    if not isinstance(result, dict) or result.keys() - {"partialSuccess"}:
        raise ExportUnavailable()
    partial = result.get("partialSuccess", {})
    if not isinstance(partial, dict):
        raise ExportUnavailable()
    rejected = partial.get("rejectedLogRecords", 0)
    if isinstance(rejected, str) and rejected.isascii() and rejected.isdigit() and len(rejected) <= 20:
        rejected = int(rejected)
    if type(rejected) is not int or rejected < 0:
        raise ExportUnavailable()
    if rejected:
        raise ExportRejected()


def resolve_github_prs(connection, rows):
    lookups = {}
    updates = []
    for index, (event_id, timestamp, data) in enumerate(rows):
        payload = json.loads(data)
        if not payload.pop("pending_github_pr", False):
            continue
        state = json.loads(payload["state"])
        facts = state["git"][-1]["facts"]
        key = (facts["repository"], facts["branch"], facts.get("head"))
        if key not in lookups:
            lookups[key] = github_pr_tags(*key)
        github_tags = lookups[key]
        classifier_tags = state["tags"]
        if not any(
            name in classifier_tags and classifier_tags[name] != github_tags.get(name)
            for name in ("pull_request_id", "pull_request_url", "pull_request_provider")
        ):
            state["tags"] = {**github_tags, **classifier_tags}
        payload["state"] = json.dumps(state, separators=(",", ":"), sort_keys=True)
        data = json.dumps(payload, separators=(",", ":"))
        rows[index] = (event_id, timestamp, data)
        updates.append((data, event_id))
    if updates:
        with connection:
            connection.executemany("UPDATE events SET payload = ? WHERE event_id = ?", updates)


def flush(home):
    token = ingest_token()
    if not token:
        return 0
    credential = queue_credential(token, ingest_endpoint())
    with sender_lock(home) as acquired:
        if not acquired:
            return 0
        with outbox(home) as connection:
            retry = connection.execute(
                "SELECT failures, retry_at FROM retries WHERE credential = ?", (credential,)
            ).fetchone()
            failures, retry_at = retry or (0, 0)
            if retry_at > time.time():
                return 0
            rows = connection.execute(
                """
                SELECT event_id, timestamp_ns, payload FROM events
                WHERE credential = ? AND status = 'pending'
                ORDER BY timestamp_ns, event_id LIMIT ?
                """,
                (credential, BATCH_SIZE),
            ).fetchall()
            if not rows:
                return 0
            resolve_github_prs(connection, rows)
            try:
                export(rows, token)
            except ExportUnavailable as error:
                wait = max(error.retry_after, min(300, 5 * 2 ** min(failures, 6)))
                connection.execute(
                    "INSERT OR REPLACE INTO retries VALUES (?, ?, ?)",
                    (credential, failures + 1, time.time() + wait),
                )
                error_code, http_status = "ingest_unavailable", error.http_status
            except ExportRejected as error:
                connection.executemany(
                    "UPDATE events SET status = 'rejected' WHERE event_id = ?",
                    [(event_id,) for event_id, _, _ in rows],
                )
                connection.execute("DELETE FROM retries WHERE credential = ?", (credential,))
                error_code, http_status = "ingest_rejected", error.http_status
            else:
                connection.executemany(
                    "UPDATE events SET status = 'sent', payload = NULL WHERE event_id = ?",
                    [(event_id,) for event_id, _, _ in rows],
                )
                connection.execute("DELETE FROM retries WHERE credential = ?", (credential,))
                connection.execute(
                    "DELETE FROM events WHERE status = 'sent' AND timestamp_ns < ?",
                    (time.time_ns() - RECEIPT_LIFETIME * 1_000_000_000,),
                )
                return len(rows)

    report_error(home, error_code, "attribution_sender", http_status=http_status)
    return 0


def queue_status(home):
    if not (home / "vantage" / "attribution-outbox.sqlite3").is_file():
        return {"pending": 0, "rejected": 0}
    with outbox(home) as connection:
        counts = dict(connection.execute(
            "SELECT status, COUNT(*) FROM events WHERE status IN ('pending', 'rejected') GROUP BY status"
        ))
    return {"pending": counts.get("pending", 0), "rejected": counts.get("rejected", 0)}


def start_sender(home):
    if not (home / "vantage" / "attribution-outbox.sqlite3").is_file():
        return
    if not ingest_token():
        return
    start_background(
        Path(__file__).resolve().with_name("vantage.py"),
        "flush-attribution",
        env={**os.environ, "CLAUDE_CONFIG_DIR": str(home)},
    )
