from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from urllib.parse import urlsplit

from attribution_sender import RECEIPT_LIFETIME, ingest_token, queue_turn, start_sender
from configuration import (
    SetupError,
    classifier_state,
    digest,
    private_dir,
    refresh_classifier,
    settings_lock,
    write_private_text,
)


REFERENCE = re.compile(r"[A-Za-z0-9._-]{1,128}", re.ASCII)
TAG_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,63}", re.ASCII)

GIT_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}", re.ASCII)
TICKET = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]+-[0-9]+(?![A-Za-z0-9])", re.ASCII)
GIT_ENV_OVERRIDES = {
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_IMPLICIT_WORK_TREE", "GIT_SHALLOW_FILE",
    "GIT_REPLACE_REF_BASE", "GIT_NO_REPLACE_OBJECTS", "GIT_GRAFT_FILE",
}


def git(cwd, *arguments):
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *arguments],
            env={
                key: value for key, value in os.environ.items()
                if key not in GIT_ENV_OVERRIDES and not key.startswith("GIT_CONFIG")
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return ""


GITHUB_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9_.-]+", re.ASCII)
GITHUB_PR_TIMEOUT = 1.5


def github_pr_tags(repository, branch, head):
    if not branch:
        return {}
    if not repository or not repository.startswith("github.com/"):
        return {}
    source = repository.removeprefix("github.com/")
    if not GITHUB_REPOSITORY.fullmatch(source):
        return {}

    deadline = time.monotonic() + GITHUB_PR_TIMEOUT

    def api(endpoint, *fields):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            result = subprocess.run(
                ["gh", "api", "--hostname", "github.com", "--method", "GET", endpoint, *fields],
                env={**os.environ, "GH_PROMPT_DISABLED": "1"},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=remaining,
                check=False,
            )
            return json.loads(result.stdout) if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None

    repo = api(f"repos/{source}", "--jq", "{full_name, fork, parent: .parent.full_name}")
    if not isinstance(repo, dict):
        return {}
    base = repo.get("parent") if repo.get("fork") else repo.get("full_name")
    if not isinstance(base, str) or not GITHUB_REPOSITORY.fullmatch(base):
        return {}

    candidates = api(
        f"repos/{base}/pulls",
        "-f", f"head={source.split('/')[0]}:{branch}",
        "-f", "state=all",
        "-f", "per_page=100",
        "--jq", "map({number, state, repo: .head.repo.full_name, ref: .head.ref, sha: .head.sha})",
    )
    if not isinstance(candidates, list) or len(candidates) >= 100:
        return {}
    matches = [
        pr for pr in candidates
        if isinstance(pr, dict) and isinstance(pr.get("repo"), str)
        and pr["repo"].lower() == source.lower() and pr.get("ref") == branch
    ]
    exact = [pr for pr in matches if head and pr.get("sha") == head]
    matches = exact or [pr for pr in matches if pr.get("state") == "open"]
    if len(matches) != 1:
        return {}
    number = matches[0].get("number")
    if type(number) is not int or number <= 0:
        return {}
    return {
        "pull_request_id": f"{base}#{number}",
        "pull_request_url": f"https://github.com/{base}/pull/{number}",
    }


def github_repository(cwd):
    remote = git(cwd, "remote", "get-url", "origin")
    if "://" not in remote:
        remote = re.sub(r"^([\w.-]+@)?([\w.-]+):", r"ssh://\2/", remote)
    try:
        url = urlsplit(remote)
        repo = url.path.strip("/").removesuffix(".git")
        if url.hostname == "github.com" and url.scheme in {"https", "http", "ssh", "git"}:
            if GITHUB_REPOSITORY.fullmatch(repo):
                return f"github.com/{repo}"
    except ValueError:
        pass
    return ""


def git_observation(cwd):
    layout = git(cwd, "rev-parse", "--path-format=absolute", "--show-toplevel",
                 "--git-dir", "--git-common-dir").splitlines()
    if len(layout) != 3:
        return digest(str(cwd)), {}
    root, git_dir, common_dir = map(Path, layout)
    repository = root.name
    if git_dir != common_dir:
        repository = common_dir.parent.name if common_dir.name == ".git" else common_dir.stem

    branch = git(cwd, "symbolic-ref", "--quiet", "HEAD").removeprefix("refs/heads/")
    commit = git(cwd, "rev-parse", "--quiet", "--verify", "HEAD^{commit}")
    if not GIT_OID.fullmatch(commit):
        commit = ""
    default_ref = git(cwd, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if default_ref.startswith("refs/remotes/origin/"):
        default_ref = default_ref.removeprefix("refs/remotes/")
    else:
        default_ref = ""
    tickets = set(TICKET.findall(branch))
    scope = digest(f"{git_dir}\0{branch or commit}")
    observation = {
        "repository": repository,
        "branch": branch or None,
        "commit": commit or None,
        "default_ref": default_ref or None,
        "ticket": tickets.pop() if len(tickets) == 1 else None,
    }
    if branch:
        repository = github_repository(cwd)
        if repository:
            observation["repository"] = repository
    return scope, observation


@contextmanager
def connect(home):
    path = private_dir(home) / "turns.sqlite3"
    if path.is_symlink():
        raise SetupError("The Vantage attribution database must be a regular file.")
    # Keep the original column name so existing databases can store the Claude prompt ID.
    connection = sqlite3.connect(str(path), timeout=3)
    try:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS turns (
                session_id TEXT PRIMARY KEY,
                turn_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                classifier TEXT NOT NULL,
                observation TEXT NOT NULL,
                tags TEXT
            );
            CREATE TABLE IF NOT EXISTS previous_turns (
                session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                observation TEXT NOT NULL,
                tags TEXT,
                superseded_at INTEGER NOT NULL,
                PRIMARY KEY (session_id, turn_id)
            );
        """)
        with connection:
            yield connection
    finally:
        connection.close()


def classifier_revision(state):
    return digest(state["credential"] + "\0" + state["markdown"])


def begin_turn(home, session_id, prompt_id, cwd):
    state = classifier_state(home)
    scope, observation = git_observation(cwd)
    classifier = classifier_revision(state) if state else ""
    with connect(home) as connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = connection.execute(
            "SELECT tags FROM turns WHERE session_id = ? AND scope = ? AND classifier = ?",
            (session_id, scope, classifier),
        ).fetchone()
        inherited = previous[0] if previous else None
        # Preserve the previous turn if its Stop arrives after another prompt.
        now = int(time.time())
        connection.execute("DELETE FROM previous_turns WHERE superseded_at < ?", (now - RECEIPT_LIFETIME,))
        connection.execute(
            """
            INSERT OR REPLACE INTO previous_turns
            SELECT session_id, turn_id, observation, tags, ? FROM turns
            WHERE session_id = ? AND turn_id != ?
            """,
            (now, session_id, prompt_id),
        )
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
    return state, inherited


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
        if (
            not isinstance(value, str) or not 1 <= len(value) <= 512
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise SetupError("Use a short, single-line string for each tag value.")
    with connect(home) as connection:
        # A classifier refresh affects subsequent turns. The current turn's
        # session and prompt IDs determine whether its attribution can be saved.
        updated = connection.execute(
            "UPDATE turns SET tags = ? WHERE session_id = ? AND turn_id = ? AND classifier != ''",
            (json.dumps(tags, sort_keys=True), session_id, prompt_id),
        ).rowcount
    if updated != 1:
        raise SetupError("This reference is no longer current or has no classifier. Use the latest Vantage hook context.")


def enqueue_completed_turn(home, session_id, prompt_id, cwd):
    token = ingest_token()
    if not token or not (home / "vantage" / "turns.sqlite3").is_file():
        return
    with connect(home) as connection:
        turn = connection.execute(
            """
            SELECT observation, tags FROM turns WHERE session_id = ? AND turn_id = ?
            UNION ALL
            SELECT observation, tags FROM previous_turns WHERE session_id = ? AND turn_id = ?
            LIMIT 1
            """,
            (session_id, prompt_id, session_id, prompt_id),
        ).fetchone()
    if turn:
        observation, tags = turn
        facts = json.loads(observation)
        if isinstance(cwd, str) and Path(cwd).is_absolute():
            _, latest_facts = git_observation(Path(cwd))
            facts = latest_facts or facts
        github_tags = github_pr_tags(facts.get("repository"), facts.get("branch"), facts.get("commit"))
        queue_turn(
            home, token, session_id, prompt_id, facts, {**json.loads(tags or "{}"), **github_tags},
        )
        with connect(home) as connection:
            connection.execute(
                "DELETE FROM previous_turns WHERE session_id = ? AND turn_id = ?", (session_id, prompt_id)
            )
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
        enqueue_completed_turn(home, session_id, prompt_id, payload.get("cwd"))
        return None
    if event != "UserPromptSubmit":
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return None
    state, inherited = begin_turn(home, session_id, prompt_id, Path(cwd))
    if not state or os.environ.get("VANTAGE_MCP_UNAVAILABLE") == "1":
        return None

    reference = {"session_id": session_id, "prompt_id": prompt_id}
    context = (
        f"Vantage local turn reference: {json.dumps(reference)}. "
        "Handle routine attribution silently without mentioning it in progress updates or the final reply. "
        "Never include prompts, summaries, source code, tool output, credentials, personal data, or local file paths in tags. "
    )
    if inherited is not None:
        context += (
            f"Current attribution: {inherited}. Reuse it without reading the classifier or calling the tool "
            "unless the task or attribution changed. If it changed, "
        )
    else:
        context += "For this turn, "
    markdown = state["markdown"]
    path = private_dir(home) / f"classifier-{digest(markdown)}.md"
    if not path.is_file():
        write_private_text(path, markdown)
    context += (
        f"read the classifier document at {json.dumps(str(path))} in full, "
        "then call the Vantage set_turn_attribution tool using the reference above."
    )
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
