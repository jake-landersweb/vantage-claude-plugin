"""Git context and the raw worktree observations consumed by commit crediting."""

import json
import os
import re
import subprocess
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from configuration import digest
from github import GITHUB_REPOSITORY, github_commit_heads
from outbox import PR_WINDOW, event_id, queue_event
from wire import event

GIT_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.ASCII)
TICKET = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]+-[0-9]+(?![A-Za-z0-9])", re.ASCII)
GIT_ENV_OVERRIDES = {
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_SHALLOW_FILE",
    "GIT_REPLACE_REF_BASE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_GRAFT_FILE",
}
REFLOG_LINE = re.compile(r"^([a-f0-9]+) ([a-f0-9]+) .* ([0-9]+) [+-][0-9]{4}\t(.*)$")
MAX_REFLOG_ENTRIES = 8192


def git(cwd, *arguments, input_data=None):
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *arguments],
            env={
                key: value
                for key, value in os.environ.items()
                if key not in GIT_ENV_OVERRIDES and not key.startswith("GIT_CONFIG")
            },
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.decode("utf-8", errors="replace").strip() if result.returncode == 0 else ""


def normalize_repository(remote):
    if "\\" in remote or re.match(r"^[A-Za-z]:/", remote):
        return None
    if "://" not in remote:
        remote = re.sub(r"^(?:[^@/:]+@)?(\[[^\]]+\]|[^/:]+):(?=/?[^/])", r"ssh://\1/", remote)
    try:
        url = urlsplit(remote)
        if not url.hostname or url.scheme not in {"https", "http", "ssh", "git", "git+ssh", "ssh+git"}:
            return None
        repo = url.path.strip("/")
        if repo.endswith(".git"):
            repo = repo[: -len(".git")]
        if len(repo.split("/")) < 2 or any(part in ("", ".", "..") for part in repo.split("/")):
            return None
        host = url.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        if url.port and url.port != {"ssh": 22, "http": 80, "https": 443, "git": 9418}.get(url.scheme):
            host += f":{url.port}"
        return f"{host}/{repo}"
    except ValueError:
        return None


@dataclass(frozen=True)
class Checkout:
    path: Path
    git_dir: Path
    default_ref: str
    facts: dict


def local_branch(ref):
    prefix = "refs/heads/"
    return ref[len(prefix) :] if ref.startswith(prefix) else ref


def git_observation(cwd):
    email = git(cwd, "config", "--get", "user.email").lower()
    name = git(cwd, "config", "--get", "user.name")
    identity = {
        "git_user_email": email or None,
        "git_user_name": name or None,
        "git_identity_source": "local_git_config" if email or name else None,
    }
    layout = git(cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir").splitlines()
    if len(layout) != 2:
        return None, identity
    root, git_dir = map(Path, layout)
    branch = local_branch(git(cwd, "symbolic-ref", "--quiet", "HEAD"))
    head = git(cwd, "rev-parse", "--quiet", "--verify", "HEAD^{commit}")
    remote = git(cwd, "config", "--get", f"branch.{branch}.remote") if branch else ""
    remotes = git(cwd, "remote").splitlines()
    if remote not in remotes:
        remote = "origin" if "origin" in remotes else next(iter(remotes), "")
    repository = normalize_repository(git(cwd, "remote", "get-url", remote)) if remote else None
    prefix = f"refs/remotes/{remote}/"
    default_ref = git(cwd, "symbolic-ref", "--quiet", prefix + "HEAD") if remote else ""
    if not default_ref.startswith(prefix):
        # A new checkout or a shallow CI clone may not have remote HEAD.
        candidates = git(cwd, "for-each-ref", "--format=%(refname)", prefix).splitlines() if remote else []
        default_ref = next((prefix + name for name in ("main", "master") if prefix + name in candidates), "")
    default_branch = default_ref[len(prefix) :] or None
    tickets = set(TICKET.findall(branch))
    worktree = digest(str(git_dir))
    facts = {
        **identity,
        "repository": repository,
        "branch": branch or None,
        "head": head if GIT_OID.fullmatch(head) else None,
        "default_branch": default_branch,
        "branch_is_default": bool(branch and branch == default_branch),
        "ticket": tickets.pop() if len(tickets) == 1 else None,
        "worktree": worktree,
        "worktree_id": worktree,
    }
    return Checkout(root, git_dir, default_ref, facts), facts


def iso_time(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def reflog_entries(checkout, cutoff):
    """Read the raw HEAD log, including the old object ID missing from git log -g."""
    try:
        with (checkout.git_dir / "logs" / "HEAD").open(encoding="utf-8", errors="replace") as stream:
            lines = deque(enumerate(stream, 1), maxlen=MAX_REFLOG_ENTRIES)
    except OSError:
        return []
    entries = []
    default = checkout.facts["default_branch"]
    for ordinal, line in lines:
        match = REFLOG_LINE.fullmatch(line.rstrip("\n"))
        if not match:
            continue
        old, new, timestamp, detail = match.groups()
        timestamp = int(timestamp)
        if timestamp < cutoff or not GIT_OID.fullmatch(old) or not GIT_OID.fullmatch(new):
            continue
        action, _, description = detail.partition(": ")
        if action == "Branch" and description.startswith("renamed "):
            action = "branch: renamed"
        checkout_to = ""
        if action in ("checkout", "branch: renamed"):
            checkout_to = local_branch(description.rpartition(" to ")[2])
        entries.append(
            (
                timestamp,
                {
                    "entry_time": iso_time(timestamp),
                    "entry_ordinal": ordinal,
                    "action": action,
                    "new_sha": new,
                    "old_sha": old,
                    "checkout_to": checkout_to,
                    "checkout_is_default": bool(checkout_to and checkout_to == default),
                },
            )
        )
    return entries


def queue_git_boundary(connection, scope, checkout, session, environment, policy):
    if not checkout or not checkout.facts["repository"]:
        return
    now = time.time()
    facts = checkout.facts
    worktree = facts["worktree_id"]
    keys = {"repository": facts["repository"], "worktree_id": worktree, "observer_session_id": session}
    entries = reflog_entries(checkout, int(now - PR_WINDOW))
    # A synthetic head is useful before the next checkout in a new worktree.
    if facts["head"] and facts["branch"]:
        existing = connection.execute(
            "SELECT 1 FROM git_jobs WHERE scope = ? AND worktree = ?", (scope, worktree)
        ).fetchone()
        if not existing:
            initial_time = int(now)
            entries.insert(
                0,
                (
                    initial_time,
                    {
                        "entry_time": iso_time(initial_time),
                        "entry_ordinal": 0,
                        "action": "worktree_head",
                        "new_sha": facts["head"],
                        "old_sha": "",
                        "checkout_to": facts["branch"],
                        "checkout_is_default": facts["branch_is_default"],
                    },
                ),
            )
    for timestamp, entry in entries:
        identifier = event_id(
            "git_reflog",
            worktree,
            timestamp,
            entry["action"],
            entry["old_sha"],
            entry["new_sha"],
            entry["checkout_to"],
        )
        if not connection.execute("SELECT 1 FROM events WHERE scope = ? AND id = ?", (scope, identifier)).fetchone():
            queue_event(
                connection,
                scope,
                identifier,
                timestamp * 1_000_000_000,
                event("git_reflog", session, None, {**keys, **entry}, environment=environment),
            )

    # Revisit recent commits at subsequent boundaries, including after a branch
    # switch. Keep the working directory and classifier policy local to the job.
    job = {
        "git_dir": str(checkout.git_dir),
        "default_ref": checkout.default_ref,
        "facts": facts,
        "environment": environment,
    }
    connection.execute(
        """INSERT INTO git_jobs VALUES (?, ?, 1, ?, ?, ?, ?, ?, 0)
           ON CONFLICT(scope, worktree) DO UPDATE SET
             generation = git_jobs.generation + 1, path = excluded.path, document = excluded.document,
             session = excluded.session, policy = excluded.policy, updated_at = excluded.updated_at""",
        (scope, worktree, str(checkout.path), json.dumps(job), session, policy, now),
    )


def commit_message(cwd, sha, policy):
    subject, trailers, body = "", [], ""
    if policy == "full":
        raw = git(cwd, "show", "-s", "--format=%s%x00%(trailers:only,unfold)%x00%B", sha)
        if raw.count("\0") == 2:
            subject, trailer_text, body = raw.split("\0")
            trailers = trailer_text.splitlines()
        mode = "full"
    elif policy == "tickets_only":
        message = git(cwd, "show", "-s", "--format=%B", sha)
        trailers = [f"ticket={ticket}" for ticket in sorted(set(TICKET.findall(message)))]
        # Rev 9 uses subject_trailers for this projection. Only ticket markers
        # populate the trailers column when the account chooses tickets_only.
        mode = "subject_trailers"
    else:
        mode = "none"
    return {
        "message_mode": mode,
        "subject": subject,
        "trailers": trailers,
        "message": body,
        "ticket_markers": sorted(set(TICKET.findall("\n".join([subject, *trailers, body])))),
    }


def commit_prs(checkout, sha):
    prs = {}
    for pr in github_commit_heads(checkout.facts["repository"], sha):
        if not isinstance(pr, dict):
            continue
        number, repo, head = pr.get("number"), pr.get("repo"), pr.get("head")
        if type(number) is not int or number < 1 or not isinstance(repo, str) or not GITHUB_REPOSITORY.fullmatch(repo):
            continue
        if not isinstance(head, str) or not GIT_OID.fullmatch(head):
            continue
        if git(checkout.path, "merge-base", sha, head) == sha:
            count = git(checkout.path, "rev-list", "--count", f"{sha}..{head}")
            if count.isdigit():
                prs[f"github.com/{repo}#{number}"] = int(count)
    labels = sorted(prs)
    return labels, [prs[label] for label in labels]


def collect_commits(job, previously_observed):
    data = json.loads(job["document"])
    checkout = Checkout(Path(job["path"]), Path(data["git_dir"]), data["default_ref"], data["facts"])
    # Resolve against the saved git dir only if the checkout still exists.
    if git(checkout.path, "rev-parse", "--absolute-git-dir") != str(checkout.git_dir):
        return []
    now = time.time()
    candidates = {}
    branch = None
    for timestamp, entry in reflog_entries(checkout, int(now - PR_WINDOW)):
        if entry["checkout_to"]:
            branch = entry["checkout_to"]
        if branch == checkout.facts["default_branch"] and branch is not None:
            continue
        if entry["action"].startswith("commit") or entry["action"].startswith("cherry-pick"):
            candidates[entry["new_sha"]] = timestamp
    results = []
    for sha in reversed(candidates):
        authored = git(checkout.path, "show", "-s", "--format=%at", sha)
        if not authored.isdigit():
            continue
        refs = git(checkout.path, "for-each-ref", "--contains", sha, "--format=%(refname)", "refs/remotes")
        in_default = checkout.default_ref in refs.splitlines()
        if in_default and sha not in previously_observed:
            continue
        heads, distances = ([], []) if in_default else commit_prs(checkout, sha)
        patch = git(checkout.path, "show", "--format=", "--no-ext-diff", "--binary", sha)
        patch_id = git(checkout.path, "patch-id", "--stable", input_data=patch.encode()).split()
        facts = {
            "repository": checkout.facts["repository"],
            "commit_sha": sha,
            "worktree_id": job["worktree"],
            "patch_id": patch_id[0] if patch_id else "",
            "authored_at": iso_time(int(authored)),
            "in_default": in_default,
            "head_pr": heads,
            "head_distance": distances,
            "on_remote_ref": bool(refs),
            **commit_message(checkout.path, sha, job["policy"]),
        }
        results.append((facts, data["environment"]))
    return results


def queue_commits(connection, job, observations):
    # A newer boundary may have superseded this job while the worker ran Git.
    with connection:
        updated = connection.execute(
            """UPDATE git_jobs SET completed_generation = generation
               WHERE scope = ? AND worktree = ? AND generation = ?""",
            (job["scope"], job["worktree"], job["generation"]),
        ).rowcount
        if not updated:
            return
        observed_ns = time.time_ns()
        now = observed_ns / 1_000_000_000
        for facts, environment in observations:
            fingerprint = digest(json.dumps(facts, sort_keys=True))
            sha = facts["commit_sha"]
            previous = connection.execute(
                """SELECT fingerprint, observed_at FROM git_commits
                   WHERE scope = ? AND worktree = ? AND sha = ?""",
                (job["scope"], job["worktree"], sha),
            ).fetchone()
            if previous and previous["fingerprint"] == fingerprint:
                continue
            connection.execute(
                "INSERT OR REPLACE INTO git_commits VALUES (?, ?, ?, ?, ?)",
                (job["scope"], job["worktree"], sha, now, fingerprint),
            )
            identifier = event_id("git_commit", job["worktree"], sha, observed_ns, fingerprint)
            document = event(
                "git_commit",
                job["session"],
                None,
                {
                    **facts,
                    "observer_session_id": job["session"],
                    "observed_at": iso_time(now),
                },
                environment=environment,
            )
            queue_event(connection, job["scope"], identifier, observed_ns, document)
