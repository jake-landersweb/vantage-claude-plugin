"""Account-scoped durable state shared by the hooks and detached sender."""

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime

from configuration import (
    Identity,
    SetupError,
    VantageHTTPError,
    digest,
    ingest_endpoint,
    ingest_token,
    private_dir,
    validate_token,
)

DAY = 24 * 60 * 60
RETENTION = 30 * DAY
PR_WINDOW = 14 * DAY

SCHEMA = """
CREATE TABLE IF NOT EXISTS auth (
    fingerprint TEXT PRIMARY KEY, account TEXT NOT NULL, reason TEXT NOT NULL,
    expires_at TEXT NOT NULL, checked_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS classifiers (
    scope TEXT, endpoint TEXT, etag TEXT, document TEXT NOT NULL, checked_at REAL NOT NULL,
    PRIMARY KEY (scope, endpoint)
);
CREATE TABLE IF NOT EXISTS events (
    scope TEXT, id TEXT, revision INTEGER NOT NULL, timestamp_ns INTEGER NOT NULL,
    updated_at REAL NOT NULL, document TEXT NOT NULL, status TEXT NOT NULL,
    lookup_at REAL, lookup_attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (scope, id)
);
CREATE INDEX IF NOT EXISTS events_send ON events (scope, status, updated_at);
CREATE INDEX IF NOT EXISTS events_lookup ON events (scope, lookup_at) WHERE lookup_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS turns (
    scope TEXT, session TEXT, prompt TEXT, started_ns INTEGER NOT NULL, ended_ns INTEGER,
    document TEXT NOT NULL, classifier TEXT NOT NULL, git_scope TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (scope, session, prompt)
);
CREATE INDEX IF NOT EXISTS turns_latest ON turns (scope, session, started_ns DESC);
CREATE TABLE IF NOT EXISTS health (
    scope TEXT PRIMARY KEY, last_ack REAL, failures INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0, refused_token TEXT, refusal TEXT
);
CREATE TABLE IF NOT EXISTS notices (
    scope TEXT, kind TEXT, shown_at REAL NOT NULL, PRIMARY KEY (scope, kind)
);
CREATE TABLE IF NOT EXISTS sessions (
    scope TEXT, session TEXT, updated_at REAL NOT NULL, model TEXT, tool_version TEXT,
    PRIMARY KEY (scope, session)
);
CREATE TABLE IF NOT EXISTS git_jobs (
    scope TEXT, worktree TEXT, generation INTEGER NOT NULL, path TEXT NOT NULL,
    document TEXT NOT NULL, session TEXT NOT NULL, policy TEXT NOT NULL,
    updated_at REAL NOT NULL, completed_generation INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (scope, worktree)
);
CREATE TABLE IF NOT EXISTS git_commits (
    scope TEXT, worktree TEXT, sha TEXT, observed_at REAL NOT NULL, fingerprint TEXT NOT NULL,
    PRIMARY KEY (scope, worktree, sha)
);
CREATE TABLE IF NOT EXISTS revision_clock (
    id INTEGER PRIMARY KEY CHECK(id = 1), revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO revision_clock VALUES (1, 0);
"""


def database_path(home, name):
    path = private_dir(home) / name
    if path.is_symlink():
        raise SetupError("Vantage sender state must use a regular file.")
    return path


@contextmanager
def outbox(home):
    path = database_path(home, "telemetry.sqlite3")
    connection = sqlite3.connect(path, timeout=2)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(SCHEMA)
        yield connection
    finally:
        connection.close()


def resolve_identity(connection, check=True):
    token = ingest_token()
    if not token:
        return None
    endpoint = ingest_endpoint()
    fingerprint = digest(endpoint + "\0" + token)
    cached = connection.execute("SELECT * FROM auth WHERE fingerprint = ?", (fingerprint,)).fetchone()
    account, reason, expires_at, checked_at = (
        (cached["account"], cached["reason"], cached["expires_at"], cached["checked_at"])
        if cached
        else ("", "", "", 0)
    )
    now = time.time()
    if check and now - checked_at >= (60 if reason else 300):
        try:
            account, expires_at = validate_token(endpoint, token)
            reason = ""
        except VantageHTTPError as error:
            reason = (
                (error.reason or f"was rejected (HTTP {error.code})") if error.code in (401, 403) else "unavailable"
            )
        except SetupError:
            reason = "unavailable"
        with connection:
            connection.execute(
                "INSERT OR REPLACE INTO auth VALUES (?, ?, ?, ?, ?)",
                (fingerprint, account, reason, expires_at, now),
            )
    if expires_at and not reason:
        try:
            # Python 3.8 fromisoformat requires an explicit UTC offset.
            value = expires_at[:-1] + "+00:00" if expires_at.endswith("Z") else expires_at
            if datetime.fromisoformat(value).timestamp() <= now:
                reason = "expired"
        except ValueError:
            pass
    identity = Identity(endpoint, token, fingerprint, account, reason, expires_at)
    if account and not reason:
        promote_provisional(connection, identity)
    return identity


def promote_provisional(connection, identity):
    # Only rows created with this exact credential can move into the verified account.
    provisional = identity.provisional_scope
    with connection:
        for table in ("turns", "sessions", "git_jobs"):
            connection.execute(
                f"UPDATE OR IGNORE {table} SET scope = ? WHERE scope = ?", (identity.scope, provisional)
            )
            connection.execute(f"DELETE FROM {table} WHERE scope = ?", (provisional,))
        connection.execute(
            """INSERT INTO events
               SELECT ?, id, revision, timestamp_ns, updated_at, document, status, lookup_at, lookup_attempts
               FROM events WHERE scope = ?
               ON CONFLICT(scope, id) DO UPDATE SET
                   revision = excluded.revision, timestamp_ns = excluded.timestamp_ns,
                   updated_at = excluded.updated_at, document = excluded.document,
                   status = excluded.status, lookup_at = excluded.lookup_at, lookup_attempts = excluded.lookup_attempts
               WHERE events.revision < excluded.revision""",
            (identity.scope, provisional),
        )
        connection.execute("DELETE FROM events WHERE scope = ?", (provisional,))


def event_id(name, *parts):
    key = json.dumps(["claude_code", name, *parts], separators=(",", ":"))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def queue_event(connection, scope, identifier, timestamp_ns, document, lookup=False):
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"))
    current = connection.execute(
        "SELECT document FROM events WHERE scope = ? AND id = ?", (scope, identifier)
    ).fetchone()
    if current and current["document"] == encoded:
        return
    revision = connection.execute("SELECT revision FROM revision_clock WHERE id = 1").fetchone()[0]
    revision += 1
    connection.execute("UPDATE revision_clock SET revision = ? WHERE id = 1", (revision,))
    now = time.time()
    connection.execute(
        """INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, 0)
           ON CONFLICT(scope, id) DO UPDATE SET
                revision = excluded.revision, timestamp_ns = excluded.timestamp_ns,
                updated_at = excluded.updated_at, document = excluded.document, status = 'pending',
                lookup_at = excluded.lookup_at, lookup_attempts = 0""",
        (scope, identifier, revision, timestamp_ns, now, encoded, now if lookup else None),
    )


def prune(connection, now):
    # Limit each cleanup pass and keep the revision clock even after receipts expire.
    with connection:
        connection.execute(
            """DELETE FROM events WHERE rowid IN (
                SELECT rowid FROM events WHERE updated_at < ? LIMIT 1000
            )""",
            (now - RETENTION,),
        )
        for table, date in (
            ("turns", "started_ns / 1000000000"),
            ("sessions", "updated_at"),
            ("notices", "shown_at"),
            ("auth", "checked_at"),
            ("classifiers", "checked_at"),
            ("git_jobs", "updated_at"),
            ("git_commits", "observed_at"),
        ):
            connection.execute(
                f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {date} < ? LIMIT 1000)",
                (now - RETENTION,),
            )


def queue_status(connection, identity):
    if not identity:
        return {"pending": 0, "dead_letter": 0, "auth": "unconfigured", "account": None}
    state = connection.execute("SELECT * FROM health WHERE scope = ?", (identity.scope,)).fetchone()
    counts = dict(
        connection.execute("SELECT status, COUNT(*) FROM events WHERE scope = ? GROUP BY status", (identity.scope,))
    )
    oldest = connection.execute(
        "SELECT MIN(timestamp_ns / 1000000000.0) FROM events WHERE scope = ? AND status = 'pending'", (identity.scope,)
    ).fetchone()[0]
    last_ack = state["last_ack"] if state else None
    refusal = state["refusal"] if state and state["refused_token"] == identity.fingerprint else None
    auth = identity.reason if identity.reason and identity.reason != "unavailable" else refusal or identity.reason
    return {
        "account": identity.account or None,
        "auth": auth or ("managed" if identity.account else "unavailable"),
        "expires_at": identity.expires_at or None,
        "pending": counts.get("pending", 0),
        "dead_letter": counts.get("dead_letter", 0),
        "last_ack": last_ack,
        "stale_ack": bool(oldest and time.time() - max(oldest, last_ack or 0) > DAY),
        "retry_at": state["retry_at"] if state else None,
    }


def health_notice(connection, identity, observation):
    status = queue_status(connection, identity)
    notices = {}
    if status["auth"] not in ("managed", "unavailable"):
        notices["auth:" + identity.fingerprint] = (
            f"The managed ingest token {status['auth']}. Contact your Vantage administrator."
        )
    if status["stale_ack"]:
        notices["stale_ack"] = "Telemetry has been queued for over 24 hours without a delivery acknowledgement."
    if observation is not None and not observation.get("git_user_email"):
        notices["git_email"] = "Set Git user.email to attribute Claude Code usage to your developer identity."
    now = time.time()
    shown = []
    with connection:
        for kind, message in notices.items():
            updated = connection.execute(
                """INSERT INTO notices VALUES (?, ?, ?)
                   ON CONFLICT(scope, kind) DO UPDATE SET shown_at = excluded.shown_at
                   WHERE notices.shown_at < excluded.shown_at - ?""",
                (identity.scope, kind, now, DAY),
            ).rowcount
            if updated:
                shown.append(message)
    return "Vantage: " + " ".join(shown) if shown else ""
