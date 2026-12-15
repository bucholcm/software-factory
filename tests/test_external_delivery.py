import json
from pathlib import Path
import tempfile
import unittest
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

from factory.cli import status
from factory.config import command, git
from factory.external_delivery import verified_deliveries
from factory.store import Store
from factory.tracker import reconcile
from scripts.status_panel import render


class ExternalDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Factory test")
        git(self.repo, "config", "user.email", "factory-test@example.invalid")
        git(self.repo, "commit", "--allow-empty", "-m", "Unrelated task-420")
        self.unrelated = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "commit", "--allow-empty", "-m", "Deliver change (task-42)")
        self.delivery = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-c", "unmerged")
        git(self.repo, "commit", "--allow-empty", "-m", "Another change (task-42)")
        self.unmerged = git(self.repo, "rev-parse", "HEAD")
        self.config = {
            "repo": str(self.repo), "state_dir": str(Path(temporary.name) / "state"),
            "integration_policy": "disabled", "base_branch": "main", "tracker_enabled": True,
            "github_delivery": {"repository": "example/project"},
        }
        self.store = Store(self.config["state_dir"])
        self.job = self.store.enqueue("task-42", str(self.repo), "factory/task-42", "codex")
        self.job = self.store.update(self.job["id"], stage="blocked", blocker="review_fix_limit",
                                     revision="a" * 40)
        self.issue = {
            "id": "task-42", "status": "closed",
            "metadata": {"factory_project": self.config["state_dir"], "factory_job_id": self.job["id"],
                         "delivery_commit": self.delivery, "pr": "https://github.com/example/project/pull/42"},
        }

    def run_command(self, argv, **kwargs):
        if argv[0] == "bd":
            return CompletedProcess(argv, 0, stdout=json.dumps([self.issue]), stderr="")
        return command(argv, **kwargs)

    def test_verified_delivery_projects_history_without_rewriting_job(self):
        with patch("factory.external_delivery.command", side_effect=self.run_command):
            value = status(self.config)
        public = value["jobs"][0]
        self.assertEqual(value["activity"]["stalled"], 0)
        self.assertEqual(public["stage"], "blocked")
        self.assertEqual(public["blocker"], "review_fix_limit")
        self.assertEqual(public["revision"], "a" * 40)
        self.assertEqual(public["external_delivery"]["revision"], self.delivery)
        self.assertEqual(self.store.get(self.job["id"])["stage"], "blocked")
        self.assertNotIn("task-42", render(value, "project"))
        history = render(value, "project", show_all=True)
        self.assertIn("Delivered via PR", history)
        self.assertIn("task-42  ·  delivered", history)
        self.assertNotIn("review_fix_limit", history)
        self.assertNotIn("task-42  ·  blocked", history)

    def test_only_exact_verified_delivery_is_eligible(self):
        baseline = self.issue["metadata"].copy()
        with patch("factory.external_delivery.command", side_effect=self.run_command):
            for changes in ({"delivery_commit": ""}, {"delivery_commit": self.unrelated},
                            {"delivery_commit": self.unmerged}, {"factory_project": "wrong"},
                            {"factory_job_id": "wrong"}, {"pr": "https://github.com/example/other/pull/42"}):
                with self.subTest(changes=changes):
                    self.issue["metadata"] = {**baseline, **changes}
                    self.assertEqual(verified_deliveries(self.config, [self.job]), {})
            self.issue["metadata"] = baseline
            self.issue["status"] = "open"
            self.assertEqual(verified_deliveries(self.config, [self.job]), {})
            self.issue["status"] = "closed"
            self.assertEqual(verified_deliveries(self.config, [{**self.job, "stage": "testing"}]), {})
            with patch("factory.external_delivery.worker_status", return_value=(False, True)):
                self.assertEqual(verified_deliveries(self.config, [self.job]), {})

    def test_intake_releases_only_verified_external_delivery_scope(self):
        candidate = {"id": "pilot", "status": "open", "labels": ["factory-pilot", "ready-for-development"],
                     "metadata": {"factory_paths": ["docs/guide.md"]}}
        self.store.update(self.job["id"], payload={"allowed_paths": ["docs/guide.md"]})

        def bd(config, *args, json_result=False):
            if args[0] == "show":
                return [self.issue]
            if args[0] == "ready":
                return [candidate]
            return []

        def enqueue(config, task_id, requirements, **kwargs):
            return {"task_id": task_id, "id": "new", "branch": "factory/" + task_id,
                    "worktree": "/synthetic/worktree"}

        with (patch("factory.tracker.bd", side_effect=bd),
              patch("factory.tracker.reviews_clear", return_value=True),
              patch("factory.external_delivery.command", side_effect=self.run_command)):
            self.issue["metadata"]["delivery_commit"] = self.unmerged
            self.assertEqual(reconcile(self.config, self.store, enqueue)["status"],
                             "pilot_scope_or_independence_required")
            self.issue["metadata"]["delivery_commit"] = self.delivery
            self.assertEqual(reconcile(self.config, self.store, enqueue)["status"], "task_claimed")
        self.assertEqual(self.store.get(self.job["id"])["stage"], "blocked")

    def test_tracker_timeout_keeps_blocker_visible(self):
        with patch("factory.external_delivery.command", side_effect=TimeoutExpired(["bd"], 2)):
            value = status(self.config)
        self.assertEqual(value["activity"]["stalled"], 1)
        self.assertNotIn("external_delivery", value["jobs"][0])


if __name__ == "__main__":
    unittest.main()
