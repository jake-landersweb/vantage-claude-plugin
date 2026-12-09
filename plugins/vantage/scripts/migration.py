"""Drain records queued by versions that scoped the outbox to a credential."""

import json
import sqlite3
import time
from contextlib import closing

from configuration import DEFAULT_INGEST_ENDPOINT, digest
from outbox import RETENTION, event_id, queue_event
from wire import MAX_TAGS, TAG_KEY, event, tag_value, with_turn_execution


def import_legacy(home, connection, identity):
    path = home / "vantage" / "attribution-outbox.sqlite3"
    if not identity or not identity.account or not path.is_file() or path.is_symlink():
        return
    token = identity.token
    endpoint = identity.endpoint
    credential = digest(token if endpoint == DEFAULT_INGEST_ENDPOINT else endpoint + "\0" + token)
    cutoff = (time.time() - RETENTION) * 1_000_000_000
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as legacy:
            rows = legacy.execute(
                """SELECT timestamp_ns, payload FROM events
                   WHERE credential = ? AND status = 'pending' AND timestamp_ns >= ? ORDER BY timestamp_ns""",
                (credential, cutoff),
            ).fetchall()
    except sqlite3.Error:
        return
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        for timestamp, payload in rows:
            turn = legacy_turn(payload)
            if not turn:
                continue
            session, prompt, facts, tags, lookup = turn
            identifier = event_id("turn_attribution", session, prompt)
            exists = connection.execute(
                "SELECT 1 FROM events WHERE scope = ? AND id = ?", (identity.scope, identifier)
            ).fetchone()
            if not exists:
                queue_event(
                    connection,
                    identity.scope,
                    identifier,
                    timestamp,
                    event("turn_attribution", session, prompt, facts, tags),
                    lookup=lookup,
                )


def legacy_turn(payload):
    try:
        body = json.loads(payload)
        session, prompt = body["session.id"], body["prompt.id"]
        state = json.loads(body["state"])
        observations = state.get("git") or []
        recorded = observations[-1]["facts"] if observations else {}
        facts = {
            key: value
            for key, value in recorded.items()
            if key in ("branch", "head", "ticket") or (key == "repository" and "/" in value)
        }
        default_ref = recorded.get("default_ref")
        if default_ref:
            facts["default_branch"] = default_ref.partition("/")[2]
            facts["branch_is_default"] = facts.get("branch") == facts["default_branch"]
        facts["ended_ns"] = state["ended_ns"]
        facts["hook_event"] = "Stop"
        tags = {
            key: value
            for key, value in list(state.get("tags", {}).items())[:MAX_TAGS]
            if TAG_KEY.fullmatch(key) and tag_value(value) and "@" not in value
        }
        facts, tags = with_turn_execution(
            facts, tags, completed=True, classifier_ran=state.get("classifier_ran") is True
        )
        return session, prompt, facts, tags, bool(body.get("pending_github_pr"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
