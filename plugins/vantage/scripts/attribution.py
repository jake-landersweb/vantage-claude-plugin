from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import subprocess

from attribution_sender import ingest_token, queue_turn, start_sender
from configuration import SetupError, classifier_state, digest, private_dir, refresh_classifier, settings_lock


REFERENCE = re.compile(r"[A-Za-z0-9._-]{1,128}", re.ASCII)
TAG_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,63}", re.ASCII)


def git(cwd, *arguments):
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return ""


def git_observation(cwd):
    root = git(cwd, "rev-parse", "--show-toplevel")
    if not root:
        return digest(str(cwd)), {}
    branch = git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD")
    commit = git(cwd, "rev-parse", "--verify", "HEAD")
    scope = digest(f"{root}\0{branch or commit}")
    return scope, {"repository": Path(root).name, "branch": branch or None, "commit": commit or None}


@contextmanager
def connect(home):
    path = private_dir(home) / "turns.sqlite3"
    if path.is_symlink():
        raise SetupError("The Vantage attribution database must be a regular file.")
    # Keep the original column name so existing databases can store the Claude prompt ID.
    connection = sqlite3.connect(str(path), timeout=3)
    try:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS turns (
                session_id TEXT PRIMARY KEY,
                turn_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                classifier TEXT NOT NULL,
                observation TEXT NOT NULL,
                tags TEXT
            )
        """)
        with connection:
            yield connection
    finally:
        connection.close()


def classifier_revision(state):
    return digest(state["credential"] + "\0" + state["markdown"])


def begin_turn(home, session_id, prompt_id, cwd):
    state = classifier_state(home)
    if not state:
        return None
    scope, observation = git_observation(cwd)
    classifier = classifier_revision(state)
    with connect(home) as connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = connection.execute(
            "SELECT tags FROM turns WHERE session_id = ? AND scope = ? AND classifier = ?",
            (session_id, scope, classifier),
        ).fetchone()
        inherited = previous[0] if previous else None
        connection.execute(
            """
            INSERT INTO turns (session_id, turn_id, scope, classifier, observation, tags)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                turn_id = excluded.turn_id,
                scope = excluded.scope,
                classifier = excluded.classifier,
                observation = excluded.observation,
                tags = excluded.tags
            """,
            (session_id, prompt_id, scope, classifier, json.dumps(observation), inherited),
        )
    return prompt_id, inherited


def set_turn_attribution(home, session_id, prompt_id, tags):
    if not isinstance(session_id, str) or not REFERENCE.fullmatch(session_id):
        raise SetupError("Use the session ID from the current Vantage hook context.")
    if not isinstance(prompt_id, str) or not REFERENCE.fullmatch(prompt_id):
        raise SetupError("Use the prompt ID from the current Vantage hook context.")
    if not isinstance(tags, dict) or len(tags) > 32:
        raise SetupError("Provide a tags object with up to 32 entries.")
    for key, value in tags.items():
        if not isinstance(key, str) or not TAG_KEY.fullmatch(key):
            raise SetupError("A tag key must begin with a lowercase letter.")
        if not isinstance(value, str) or not 0 < len(value) <= 120 or not value.isprintable():
            raise SetupError("Use a short, single-line string for each tag value.")
    state = classifier_state(home)
    if not state:
        raise SetupError("Connect a Vantage classifier before saving attribution.")
    with connect(home) as connection:
        updated = connection.execute(
            "UPDATE turns SET tags = ? WHERE session_id = ? AND turn_id = ? AND classifier = ?",
            (json.dumps(tags, sort_keys=True), session_id, prompt_id, classifier_revision(state)),
        ).rowcount
    if updated != 1:
        raise SetupError("This reference is no longer current. Use the latest Vantage hook context.")


def enqueue_completed_turn(home, session_id, prompt_id):
    token = ingest_token(home)
    if not token or not (home / "vantage" / "turns.sqlite3").is_file():
        return
    state = classifier_state(home)
    if not state:
        return
    with connect(home) as connection:
        turn = connection.execute(
            "SELECT observation, tags FROM turns WHERE session_id = ? AND turn_id = ? AND classifier = ?",
            (session_id, prompt_id, classifier_revision(state)),
        ).fetchone()
    if turn:
        observation, tags = turn
        queue_turn(home, token, session_id, prompt_id, json.loads(observation), json.loads(tags or "{}"))
    start_sender(home)


def hook(home, payload):
    if not isinstance(payload, dict):
        return None
    event = payload.get("hook_event_name")
    if event == "SessionStart":
        start_sender(home)
        with settings_lock(home):
            refresh_classifier(home)
        return None
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not REFERENCE.fullmatch(session_id):
        return None
    prompt_id = payload.get("prompt_id")
    if not isinstance(prompt_id, str) or not REFERENCE.fullmatch(prompt_id):
        return None
    if event == "Stop":
        enqueue_completed_turn(home, session_id, prompt_id)
        return None
    if event != "UserPromptSubmit":
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return None
    turn = begin_turn(home, session_id, prompt_id, Path(cwd))
    if not turn:
        return None
    _, inherited = turn
    reference = {"session_id": session_id, "prompt_id": prompt_id}
    path = home / "vantage" / "classifier.json"
    context = (
        f"Vantage local turn reference: {json.dumps(reference)}. "
        f"Classifier: read the markdown field in {json.dumps(str(path))}. "
        "Use the Vantage session attribution skill and set_turn_attribution tool."
    )
    if inherited is not None:
        context += f" Current tags: {inherited}. Reuse them unless the task changes."
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
