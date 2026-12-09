import http.client
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from pathlib import Path

from background import start_background
from configuration import NoRedirect, SetupError, ingest_token
from diagnostics import report_error
from git_history import collect_commits, queue_commits
from github import github_login, github_pr_tags
from migration import import_legacy
from outbox import (
    PR_WINDOW,
    database_path,
    outbox,
    prune,
    queue_event,
    queue_status,
    resolve_identity,
)
from wire import MAX_TAGS, TAG_KEY, VERSION, encode_logs, tag_value

BATCH_SIZE = 32
HTTP_TIMEOUT = 5


@contextmanager
def sender_lock(home, timeout, name="sender-lock.sqlite3"):
    connection = sqlite3.connect(database_path(home, name), timeout=timeout)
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


def curl_request(identity, data):
    with tempfile.TemporaryDirectory(prefix="vantage-otlp-") as directory:
        request = Path(directory) / "logs.pb"
        request.write_bytes(data)
        result = subprocess.run(
            [
                "curl",
                "--disable",
                "--silent",
                "--max-time",
                str(HTTP_TIMEOUT),
                "--proto",
                "=https,http",
                "--request",
                "POST",
                "--header",
                "Content-Type: application/x-protobuf",
                "--header",
                "@-",
                "--data-binary",
                f"@{request}",
                "--dump-header",
                "-",
                "--output",
                os.devnull,
                "--write-out",
                "%{http_code}",
                "--url",
                identity.endpoint,
            ],
            input=f"Authorization: Bearer {identity.token}\nUser-Agent: vantage-claude-plugin/{VERSION}\n".encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=HTTP_TIMEOUT + 1,
            check=False,
        )
    code = result.stdout[-3:]
    if result.returncode or len(code) != 3 or not code.isdigit():
        return 0, ""
    retry = ""
    for line in result.stdout[:-3].splitlines():
        if line.startswith(b"HTTP/"):
            retry = ""
        elif line.lower().startswith(b"retry-after:"):
            retry = line.partition(b":")[2].decode("ascii", errors="replace").strip()
    return int(code), retry


def urllib_request(identity, data):
    request = urllib.request.Request(
        identity.endpoint,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {identity.token}",
            "Content-Type": "application/x-protobuf",
            "User-Agent": f"vantage-claude-plugin/{VERSION}",
        },
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=HTTP_TIMEOUT) as response:
            return response.status, response.headers.get("Retry-After", "")
    except urllib.error.HTTPError as error:
        retry_after = error.headers.get("Retry-After", "")
        if error.fp is not None:
            error.close()
        return error.code, retry_after


def export(rows, identity):
    request = urllib_request if os.name == "nt" else curl_request
    try:
        return request(identity, encode_logs(rows))
    except (OSError, subprocess.TimeoutExpired, http.client.HTTPException):
        return 0, ""


def retry_seconds(value):
    if value.isascii() and value.isdigit() and len(value) < 10:
        return int(value)
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return 0


def deliver(home, connection, identity, ignore_backoff=False):
    scope = identity.scope
    state = connection.execute("SELECT * FROM health WHERE scope = ?", (scope,)).fetchone()
    now = time.time()
    # A rotated credential can try immediately after an auth refusal.
    if (
        state
        and not ignore_backoff
        and state["retry_at"] > now
        and state["refused_token"] in (None, identity.fingerprint)
    ):
        return 0, 0
    rows = connection.execute(
        """SELECT * FROM events WHERE scope = ? AND status = 'pending'
           ORDER BY updated_at, id LIMIT ?""",
        (scope, BATCH_SIZE),
    ).fetchall()
    if not rows:
        return 0, 0
    code, retry_after = export(rows, identity)
    delivered = 200 <= code < 300  # OTLP partial_success is a delivery acknowledgement.
    auth = code in (401, 403)
    permanent = 400 <= code < 500 and code not in (401, 403, 408, 429)
    with connection:
        connection.execute("INSERT OR IGNORE INTO health (scope) VALUES (?)", (scope,))
        if delivered or permanent:
            connection.executemany(
                """UPDATE events SET status = ?, lookup_at = CASE WHEN ? THEN NULL ELSE lookup_at END
                   WHERE scope = ? AND id = ? AND revision = ?""",
                [
                    ("sent" if delivered else "dead_letter", permanent, scope, row["id"], row["revision"])
                    for row in rows
                ],
            )
            connection.execute(
                """UPDATE health SET failures = 0, retry_at = 0, refused_token = NULL, refusal = NULL,
                   last_ack = CASE WHEN ? THEN ? ELSE last_ack END WHERE scope = ?""",
                (delivered, now, scope),
            )
        else:
            failures = state["failures"] if state and not state["refused_token"] else 0
            delay = max(retry_seconds(retry_after), min(300, 5 * 2 ** min(failures, 6)))
            reason = f"was rejected (HTTP {code})" if auth else None
            connection.execute(
                "UPDATE health SET failures = ?, retry_at = ?, refused_token = ?, refusal = ? WHERE scope = ?",
                (failures + 1, now + delay, identity.fingerprint if auth else None, reason, scope),
            )
            if auth:
                # Ask token/validate for the expiration or revocation reason on the next hook.
                connection.execute("UPDATE auth SET checked_at = 0 WHERE fingerprint = ?", (identity.fingerprint,))
    if not delivered:
        report_error(
            home,
            "ingest_rejected" if permanent else "ingest_unavailable",
            "attribution_sender",
            http_status=code or None,
        )
    return (len(rows) if delivered or permanent else 0), (len(rows) if delivered else 0)


def add_github_pr(document, github_tags):
    if not github_tags or any(
        f"vntg.tag.{key}" in document and document[f"vntg.tag.{key}"] != github_tags.get(key)
        for key in ("pull_request_id", "pull_request_url", "pull_request_provider")
    ):
        return

    available = MAX_TAGS - sum(key.startswith("vntg.tag.") for key in document)
    for key, value in github_tags.items():
        tag = f"vntg.tag.{key}"
        if available > 0 and tag not in document and TAG_KEY.fullmatch(key) and tag_value(value):
            document[tag] = value
            available -= 1

    document["pr_url"] = github_tags["pull_request_url"]
    document["pr_number"] = int(github_tags["pull_request_id"].rsplit("#", 1)[1])
    document["pr"] = github_tags["pull_request_id"]
    document["pr_source"] = "explicit"


def enrich_turns(connection, identity):
    now = time.time()
    rows = connection.execute(
        """SELECT * FROM events WHERE scope = ? AND lookup_at <= ?
           ORDER BY lookup_at, updated_at LIMIT ?""",
        (identity.scope, now, BATCH_SIZE),
    ).fetchall()
    if not rows:
        return
    login = github_login()
    lookups = {}
    for row in rows:
        document = json.loads(row["document"])
        facts = tuple(document.get(key) for key in ("repository", "branch", "head"))
        needs_pr = (
            document.get("ended_ns")
            and facts[0]
            and facts[0].startswith("github.com/")
            and facts[1]
            and not document.get("branch_is_default")
        )
        if needs_pr and facts not in lookups:
            lookups[facts] = github_pr_tags(*facts)
        tags = lookups.get(facts, {})
        with connection:
            # Keep all capture-time facts. In particular do not overwrite the
            # device or end time with the sender's and lookup's values.
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT revision FROM events WHERE scope = ? AND id = ?", (identity.scope, row["id"])
            ).fetchone()
            if not current or current["revision"] != row["revision"]:
                continue
            if login:
                document["vntg.meta.github_login"] = login
            add_github_pr(document, tags)
            queue_event(connection, identity.scope, row["id"], row["timestamp_ns"], document)
            attempts = row["lookup_attempts"] + 1
            retry = ((needs_pr and not tags) or not login) and now - row["timestamp_ns"] / 1_000_000_000 < PR_WINDOW
            due = now + min(3600, 30 * 2 ** min(attempts - 1, 7)) if retry else None
            connection.execute(
                "UPDATE events SET lookup_at = ?, lookup_attempts = ? WHERE scope = ? AND id = ?",
                (due, attempts, identity.scope, row["id"]),
            )


def flush(home, connection, identity, once=False):
    prune(connection, time.time())
    if not identity or not identity.account or (identity.reason and identity.reason != "unavailable"):
        return 0
    sent = 0
    while True:
        processed, delivered = deliver(home, connection, identity, ignore_backoff=once)
        sent += delivered
        if not processed:
            break
    return sent


def enrich(connection, identity):
    enrich_turns(connection, identity)
    job = connection.execute(
        """SELECT * FROM git_jobs WHERE scope = ? AND completed_generation < generation
           ORDER BY updated_at LIMIT 1""",
        (identity.scope,),
    ).fetchone()
    if job:
        observed = {
            record[0]
            for record in connection.execute(
                "SELECT sha FROM git_commits WHERE scope = ? AND worktree = ?",
                (job["scope"], job["worktree"]),
            )
        }
        queue_commits(connection, job, collect_commits(job, observed))


def has_queue(home):
    directory = home / "vantage"
    return any((directory / name).is_file() for name in ("telemetry.sqlite3", "attribution-outbox.sqlite3"))


def run_sender(home):
    if not has_queue(home):
        return {"sent": 0, "pending": 0, "dead_letter": 0}
    with sender_lock(home, timeout=5) as acquired:
        if not acquired:
            return {"sent": 0, "busy": True}
        with outbox(home) as connection:
            identity = resolve_identity(connection)
            import_legacy(home, connection, identity)
            sent = flush(home, connection, identity)
            status = queue_status(connection, identity)
    # Slow Git/GitHub lookups must never hold the transport lock. Another hook
    # can deliver new turns while this worker refreshes an earlier observation.
    if identity and identity.account and identity.reason in ("", "unavailable"):
        with sender_lock(home, timeout=0, name="enrichment-lock.sqlite3") as acquired:
            if acquired and has_queue(home):
                with outbox(home) as connection:
                    enrich(connection, identity)
        if acquired and has_queue(home):
            with sender_lock(home, timeout=5) as sending:
                if sending and has_queue(home):
                    with outbox(home) as connection:
                        sent += flush(home, connection, identity)
                        status = queue_status(connection, identity)
    return {"sent": sent, **status}


def remove(home):
    directory = home / "vantage"
    if not directory.exists() and not directory.is_symlink():
        return 0
    enrichment_lock = sender_lock(home, timeout=10, name="enrichment-lock.sqlite3")
    with enrichment_lock as idle, sender_lock(home, timeout=10) as acquired:
        if not (idle and acquired):
            raise SetupError("Vantage is still processing telemetry. Try remove again when it finishes.")
        sent = 0
        if has_queue(home):
            with outbox(home) as connection:
                identity = resolve_identity(connection)
                import_legacy(home, connection, identity)
                sent = flush(home, connection, identity, once=True)
    shutil.rmtree(directory)
    return sent


def start_sender(home):
    if not ingest_token():
        return
    start_background(
        Path(__file__).resolve().with_name("vantage.py"),
        "flush-attribution",
        env={**os.environ, "CLAUDE_CONFIG_DIR": str(home)},
    )
