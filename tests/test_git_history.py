import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins" / "vantage" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from git_history import (
    collect_commits,
    git_observation,
    normalize_repository,
    queue_commits,
    queue_git_boundary,
)
from github import github_pr_tags
from outbox import DAY, outbox


class GitHistoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture Person  ")
        self.git("config", "user.email", "  FIXTURE@Example.Test  ")
        self.git("config", "commit.gpgsign", "false")
        self.git("commit", "-qm", "Initial", "--allow-empty")
        self.base = self.git("rev-parse", "HEAD")
        self.git("remote", "add", "origin", "ssh://git@gitlab.example.test/group/project.git")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("checkout", "-qb", "feature/PLA-3272")
        (self.repo / "data.txt").write_text("data\n")
        self.git("add", "data.txt")
        self.git("commit", "-qm", "PLA-3272 feat", "-m", "private details\n\nReviewed-by: Reviewer")
        self.head = self.git("rev-parse", "HEAD")

    def git(self, *arguments, env=None):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *arguments], env=env, text=True, stderr=subprocess.DEVNULL
        ).strip()

    def boundary(self, db, policy="none"):
        checkout, _ = git_observation(self.repo)
        with db:
            queue_git_boundary(db, "account", checkout, "session", {"os": "linux"}, policy)
        job = db.execute("SELECT * FROM git_jobs").fetchone()
        observed = {row[0] for row in db.execute("SELECT sha FROM git_commits")}
        queue_commits(db, job, collect_commits(job, observed))

    def events(self, db, name):
        return [
            payload
            for row in db.execute("SELECT * FROM events ORDER BY revision")
            if (payload := json.loads(row["document"]))["event.name"] == f"vntg.event.{name}"
        ]

    def test_repository_normalization_on_any_host(self):
        remotes = {
            "git@github.com:org/repo.git": "github.com/org/repo",
            "https://gitlab.com/group/subgroup/repo": "gitlab.com/group/subgroup/repo",
            "git@bitbucket.org:team/repo.git": "bitbucket.org/team/repo",
            "ssh://developer@Self.Host:2222/group/repo.git": "self.host:2222/group/repo",
            "https://account@self.host/group/repo.git": "self.host/group/repo",
            "https://user@example.test:443/group/project.git/": "example.test/group/project",
            "file:///tmp/repo.git": None,
            "/tmp/repo.git": None,
            "C:/projects/repo": None,
        }
        for remote, expected in remotes.items():
            with self.subTest(remote=remote):
                self.assertEqual(normalize_repository(remote), expected)

    def test_detached_head_and_linked_worktree_keep_normalized_repository(self):
        _, attached = git_observation(self.repo)
        self.assertEqual(attached["git_user_email"], "fixture@example.test")
        self.assertEqual(attached["git_user_name"], "Fixture Person")
        self.assertEqual(attached["git_identity_source"], "local_git_config")
        self.assertEqual(attached["ticket"], "PLA-3272")
        self.assertEqual(attached["default_branch"], "main")
        self.git("checkout", "-q", "--detach")
        with patch.dict(
            os.environ, {"GIT_DIR": "/invalid", "GIT_WORK_TREE": "/invalid", "GIT_CONFIG_COUNT": "invalid"}
        ):
            _, detached = git_observation(self.repo)
        self.assertIsNone(detached["branch"])
        self.assertEqual(detached["head"], self.head)
        self.assertEqual(detached["repository"], "gitlab.example.test/group/project")
        linked = self.home / "linked"
        self.git("worktree", "add", "--quiet", str(linked), "feature/PLA-3272")
        worktree, linked_facts = git_observation(linked)
        self.assertNotEqual(detached["worktree_id"], linked_facts["worktree_id"])
        self.assertEqual(detached["repository"], linked_facts["repository"])
        self.assertTrue((worktree.git_dir / "logs" / "HEAD").is_file())
        self.git("remote", "remove", "origin")
        self.assertIsNone(git_observation(self.repo)[1]["repository"])

    def test_reflog_and_commit_columns_and_ticket_only_policy(self):
        with outbox(self.home) as db:
            self.boundary(db, "tickets_only")
            reflog = self.events(db, "git_reflog")
            commit = next(
                record for record in reflog if record["new_sha"] == self.head and record["action"] == "commit"
            )
            self.assertEqual(commit["old_sha"], self.base)
            self.assertTrue(commit["entry_time"])
            self.assertGreater(commit["entry_ordinal"], 0)
            checkout = next(record for record in reflog if record["action"] == "checkout")
            self.assertEqual(checkout["checkout_to"], "feature/PLA-3272")
            snapshots = self.events(db, "git_commit")
            self.assertEqual([row["commit_sha"] for row in snapshots], [self.head])
            row = snapshots[0]
            self.assertTrue(row["patch_id"])
            self.assertEqual(row["message_mode"], "subject_trailers")
            self.assertEqual(row["subject"], "")
            self.assertEqual(row["message"], "")
            self.assertEqual(row["trailers"], ["ticket=PLA-3272"])
            self.assertEqual(row["head_pr"], [])
            self.assertEqual(row["head_distance"], [])
            self.assertEqual(row["observer_session_id"], "session")
            self.assertEqual(row["vntg.env.os"], "linux")
            self.assertFalse(row["in_default"])
            self.assertFalse(row["on_remote_ref"])
            self.boundary(db, "tickets_only")
            self.assertEqual(self.events(db, "git_reflog"), reflog)
            self.assertEqual(self.events(db, "git_commit"), snapshots)

    def test_commit_reobserved_on_remote_and_default_with_policy_changes(self):
        with outbox(self.home) as db:
            self.boundary(db, "full")
            self.git("update-ref", "refs/remotes/origin/feature/PLA-3272", self.head)
            self.boundary(db, "none")
            self.git("update-ref", "refs/remotes/origin/main", self.head)
            self.git("checkout", "-q", "main")
            self.boundary(db, "none")
            observations = [row for row in self.events(db, "git_commit") if row["commit_sha"] == self.head]
            self.assertEqual(len(observations), 3)
            initial, on_remote, merged = observations
            self.assertEqual(initial["message_mode"], "full")
            self.assertIn("private details", initial["message"])
            self.assertEqual(initial["trailers"], ["Reviewed-by: Reviewer"])
            self.assertEqual(on_remote["message_mode"], "none")
            self.assertEqual(on_remote["trailers"], [])
            self.assertTrue(on_remote["on_remote_ref"])
            self.assertFalse(on_remote["in_default"])
            self.assertTrue(merged["in_default"])

    def test_commit_pr_heads_require_actual_ancestry_and_include_distance(self):
        self.git("remote", "set-url", "origin", "git@github.com:org/project.git")
        self.git("commit", "-qm", "Next change", "--allow-empty")
        descendant = self.git("rev-parse", "HEAD")
        heads = [
            {"number": 12, "repo": "org/project", "head": descendant},
            {"number": 99, "repo": "org/project", "head": self.base},
        ]
        with outbox(self.home) as db, patch("git_history.github_commit_heads", return_value=heads):
            self.boundary(db)
            observation = next(row for row in self.events(db, "git_commit") if row["commit_sha"] == self.head)
            self.assertEqual(observation["head_pr"], ["github.com/org/project#12"])
            self.assertEqual(observation["head_distance"], [1])

    def test_commit_window_excludes_old_reflog_entries(self):
        future = time.time() + 15 * DAY
        with outbox(self.home) as db, patch("git_history.time.time", return_value=future):
            self.boundary(db)
            self.assertEqual(self.events(db, "git_commit"), [])

    def test_pr_lookup_accepts_fork_match_and_uses_exact_head(self):
        matches = [
            {
                "number": 11,
                "state": "closed",
                "title": "The fixture",
                "created_at": "2026-12-07T15:00:00Z",
                "repo": "fork/repo",
                "ref": "branch",
                "sha": self.head,
            },
            {"number": 12, "state": "open", "repo": "fork/repo", "ref": "branch", "sha": "b" * 40},
        ]
        with patch("github.gh_api", side_effect=[{"parent": "org/repo", "fork": True}, matches]):
            tags = github_pr_tags("github.com/fork/repo", "branch", self.head)
        self.assertEqual(tags["pull_request_id"], "org/repo#11")
        self.assertEqual(tags["pull_request_opened_at"], "2026-12-07T15:00:00Z")
        self.assertEqual(tags["pull_request_title"], "The fixture")


if __name__ == "__main__":
    unittest.main()
