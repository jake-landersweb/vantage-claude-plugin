from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

from configuration import (
    CLASSIFIER_TOKEN_ENV,
    INGEST,
    NoRedirect,
    SetupError,
    digest,
    private_dir,
    read_json,
    settings_and_env,
    token_ok,
)


INGEST_TOKEN_ENV = "VANTAGE_CLAUDE_INGEST_TOKEN"
ENDPOINT = f"{INGEST}/v1/logs"
EVENT_NAME = "vantage.turn_attribution"
SERVICE_NAME = "vantage-agent-hook"
BATCH_SIZE = 32
RECEIPT_LIFETIME = 7 * 24 * 60 * 60
MAX_RESPONSE_BYTES = 16 * 1024
TRANSPORT_ERRORS = (OSError, http.client.HTTPException, ValueError)


class ExportRejected(Exception):
    pass


class ExportUnavailable(Exception):
    def __init__(self, retry_after=0):
        self.retry_after = retry_after


def ingest_token(home):
    configured = os.environ.get(INGEST_TOKEN_ENV)
    if configured is not None or CLASSIFIER_TOKEN_ENV in os.environ:
        return configured if token_ok(configured, "vntg_ti_") else None

    _, _, env = settings_and_env(home)
    if env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT") != ENDPOINT:
        return None
    if env.get("CLAUDE_CODE_ENABLE_TELEMETRY") != "1" or env.get("OTEL_LOGS_EXPORTER") != "otlp":
        return None
    header = env.get("OTEL_EXPORTER_OTLP_LOGS_HEADERS") or env.get("OTEL_EXPORTER_OTLP_HEADERS")
    if not isinstance(header, str):
        return None
    for entry in header.split(","):
        key, _, value = entry.strip().partition("=")
        scheme, _, token = value.strip().partition(" ")
        if key.strip().lower() == "authorization" and scheme.lower() == "bearer" and token_ok(token, "vntg_ti_"):
            return token
    return None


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


def queue_turn(home, token, session_id, prompt_id, observation, tags):
    ended_ns = time.time_ns()
    event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"vantage/claude_code/turn/{session_id}/{prompt_id}"))
    facts = {
        key: observation[key]
        for key in ("repository", "branch", "commit")
        if isinstance(observation.get(key), str)
    }
    manifest = Path(__file__).resolve().parents[1] / ".claude-plugin" / "plugin.json"
    state = {
        "ended_ns": ended_ns,
        "git": [{"facts": facts}] if facts else [],
        "tags": tags,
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
        "vantage.plugin.version": read_json(manifest).get("version", "unknown"),
        "vantage.schema.version": "1",
    }
    with outbox(home) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO events (event_id, credential, timestamp_ns, payload) VALUES (?, ?, ?, ?)",
            (event_id, digest(token), ended_ns, json.dumps(payload, separators=(",", ":"))),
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
        ENDPOINT,
        data=encode_logs(rows),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=4) as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ExportUnavailable()
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        retry_after = error.headers.get("Retry-After", "")
        error.close()
        if error.code in (400, 413):
            raise ExportRejected() from None
        if retry_after.isascii() and retry_after.isdigit() and len(retry_after) <= 7:
            raise ExportUnavailable(int(retry_after)) from None
        raise ExportUnavailable() from None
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


def flush(home):
    token = ingest_token(home)
    if not token:
        return 0
    credential = digest(token)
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
            try:
                export(rows, token)
            except ExportUnavailable as error:
                wait = max(error.retry_after, min(300, 5 * 2 ** min(failures, 6)))
                connection.execute(
                    "INSERT OR REPLACE INTO retries VALUES (?, ?, ?)",
                    (credential, failures + 1, time.time() + wait),
                )
                return 0
            except ExportRejected:
                connection.executemany(
                    "UPDATE events SET status = 'rejected' WHERE event_id = ?",
                    [(event_id,) for event_id, _, _ in rows],
                )
                connection.execute("DELETE FROM retries WHERE credential = ?", (credential,))
                return 0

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
    if not ingest_token(home):
        return
    options = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt" else {"start_new_session": True}
    )
    entry = str(Path(__file__).resolve().with_name("vantage.py"))
    subprocess.Popen(
        [sys.executable, "-E", "-s", "-B", entry, "flush-attribution"],
        env={**os.environ, "CLAUDE_CONFIG_DIR": str(home)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **options,
    )
