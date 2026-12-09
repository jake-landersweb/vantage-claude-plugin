import json
import os
import re
import subprocess
import time
from functools import lru_cache

GITHUB_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9_.-]+", re.ASCII)
GITHUB_PR_TIMEOUT = 1.5


def gh_api(endpoint, *fields, timeout=GITHUB_PR_TIMEOUT):
    try:
        result = subprocess.run(
            ["gh", "api", "--hostname", "github.com", "--method", "GET", endpoint, *fields],
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
        )
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


@lru_cache(maxsize=1)
def github_login():
    user = gh_api("user", "--jq", "{login}")
    login = user.get("login") if isinstance(user, dict) else None
    return login.lower() if isinstance(login, str) and login else None


def github_pr_tags(repository, branch, head):
    if not branch or not repository or not repository.startswith("github.com/"):
        return {}
    source = repository[len("github.com/") :]
    if not GITHUB_REPOSITORY.fullmatch(source):
        return {}

    deadline = time.monotonic() + GITHUB_PR_TIMEOUT

    def api(endpoint, *fields):
        remaining = deadline - time.monotonic()
        return gh_api(endpoint, *fields, timeout=remaining) if remaining > 0 else None

    repo = api(f"repos/{source}", "--jq", "{full_name, fork, parent: .parent.full_name}")
    if not isinstance(repo, dict):
        return {}
    base = repo.get("parent") if repo.get("fork") else repo.get("full_name")
    if not isinstance(base, str) or not GITHUB_REPOSITORY.fullmatch(base):
        return {}

    candidates = api(
        f"repos/{base}/pulls",
        "-f",
        f"head={source.split('/')[0]}:{branch}",
        "-f",
        "state=all",
        "-f",
        "per_page=100",
        "--jq",
        "map({number, state, title, created_at, repo: .head.repo.full_name, ref: .head.ref, sha: .head.sha})",
    )
    if not isinstance(candidates, list) or len(candidates) >= 100:
        return {}
    matches = [
        pr
        for pr in candidates
        if isinstance(pr, dict)
        and isinstance(pr.get("repo"), str)
        and pr["repo"].lower() == source.lower()
        and pr.get("ref") == branch
    ]
    exact = [pr for pr in matches if head and pr.get("sha") == head]
    matches = exact or [pr for pr in matches if pr.get("state") == "open"]
    if len(matches) != 1:
        return {}
    number = matches[0].get("number")
    if type(number) is not int or number <= 0:
        return {}
    tags = {
        "pull_request_id": f"{base}#{number}",
        "pull_request_url": f"https://github.com/{base}/pull/{number}",
        "pull_request_provider": "github",
    }
    opened_at = matches[0].get("created_at")
    if isinstance(opened_at, str) and opened_at:
        tags["pull_request_opened_at"] = opened_at
    title = matches[0].get("title")
    if isinstance(title, str) and title:
        tags["pull_request_title"] = title
    return tags


def github_commit_heads(repository, sha):
    if not repository.startswith("github.com/"):
        return []
    source = repository[len("github.com/") :]
    if not GITHUB_REPOSITORY.fullmatch(source):
        return []
    results = gh_api(
        f"repos/{source}/commits/{sha}/pulls",
        "--jq",
        "map({number, repo: .base.repo.full_name, head: .head.sha})",
    )
    return results if isinstance(results, list) else []
