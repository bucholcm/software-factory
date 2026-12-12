import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from factory import github_delivery
from factory.evidence import screenshot_digest
from factory.worker import sanitize_result

BASE, HEAD, MERGE = '1' * 40, '2' * 40, '3' * 40


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(TemporaryDirectory())
        self.config = {"repo": "/repo", "state_dir": state, "base_branch": "main",
                       "auto_merge": True, "github_delivery": {"repository": "owner/repo", "enabled": True}}
        self.job = {"id": "job", "task_id": "buchos-example", "branch": "factory/buchos-example",
                    "worktree": "/worktree", "stage": "ready", "revision": HEAD,
                    "reviewed_revision": HEAD, "review_result": "approved", "tests_passed": True,
                    "payload": {"base_revision": BASE, "allowed_paths": ["app/file"]}}
        self.evidence = Path(state) / "jobs" / "job" / "evidence" / HEAD / "result.png"
        self.evidence.parent.mkdir(parents=True)
        self.evidence.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
        self.job["outcome"] = sanitize_result({
            "status": "completed", "review_result": "approved",
            "review_evidence_digest": screenshot_digest([self.evidence]),
        })
        self.pr = {"number": 123, "url": "https://github.com/owner/repo/pull/123", "state": "OPEN",
                   "isCrossRepository": False, "baseRefName": "main", "headRefName": self.job["branch"],
                   "headRefOid": HEAD, "isDraft": False, "mergeStateStatus": "CLEAN",
                   "reviewDecision": "", "mergeCommit": {"oid": MERGE},
                   "statusCheckRollup": [{"workflowName": workflow, "name": name, "status": "COMPLETED",
                                          "conclusion": "SUCCESS"}
                                         for workflow, name in github_delivery.REQUIRED_CHECKS]}
        self.have_pr, self.published, self.threads_clear = True, True, True
        self.parents = f"{HEAD} {BASE}"
        self.remote_base = BASE
        self.changed_path = "app/file"
        self.protection = {
            "required_status_checks": {"strict": True,
                                       "checks": [{"context": name, "app_id": github_delivery.GITHUB_ACTIONS_APP_ID}
                                                  for _, name in github_delivery.REQUIRED_CHECKS]},
            "enforce_admins": {"enabled": True},
            "required_conversation_resolution": {"enabled": True},
        }
        self.protection_unavailable = False
        self.store = Mock()
        self.store.jobs.return_value = [self.job]

    def run_delivery(self):
        def git(_repo, *args):
            if args[:2] == ("remote", "get-url"):
                return "git@github.com:owner/repo.git"
            if args[0] == "rev-list":
                return self.parents
            if args[0] == "diff":
                return self.changed_path
            if args == ("rev-parse", "refs/remotes/origin/main"):
                return self.remote_base
            return HEAD if args[0] == "rev-parse" else ""

        def command(argv, **_kwargs):
            if argv[:3] == ["gh", "pr", "list"]:
                return SimpleNamespace(returncode=0, stdout=json.dumps([self.pr] if self.have_pr else []))
            if argv[:2] == ["gh", "api"]:
                return SimpleNamespace(returncode=int(self.protection_unavailable), stdout=json.dumps(self.protection))
            denied = argv[:3] == ["git", "merge-base", "--is-ancestor"] and not self.published
            return SimpleNamespace(returncode=int(denied), stdout="")

        issue = {"status": "in_review", "metadata": {"factory_job_id": "job", "factory_project": self.config["state_dir"]}}
        with patch.object(github_delivery, "git", side_effect=git), \
                patch.object(github_delivery, "command", side_effect=command) as calls, \
                patch.object(github_delivery, "issue_by_id", return_value=issue), \
                patch.object(github_delivery, "verify_paths"), patch.object(github_delivery, "bd"), \
                patch.object(github_delivery, "reviews_clear", return_value=self.threads_clear) as reviews:
            github_delivery.deliver(self.config, self.store)
            return [call.args[0] for call in calls.call_args_list], reviews

    def test_legacy_config_without_explicit_opt_in_does_not_publish(self):
        del self.config["github_delivery"]["enabled"]
        calls, _ = self.run_delivery()
        self.assertEqual(calls, [])
        self.store.update.assert_not_called()

    def test_missing_receipt_or_changed_evidence_does_not_push_or_merge(self):
        original = self.job["outcome"]
        self.job["outcome"] = {}
        for missing_pr in [True, False]:
            self.have_pr = not missing_pr
            calls, _ = self.run_delivery()
            self.assertEqual(calls, [])
            self.store.update.assert_called_with("job", blocker="github_delivery_review_evidence_missing")
        self.job["outcome"] = original
        self.evidence.write_bytes(b"\x89PNG\r\n\x1a\nchanged")
        calls, _ = self.run_delivery()
        self.assertEqual(calls, [])
        self.store.update.assert_called_with("job", blocker="github_delivery_review_evidence_missing")

    def test_private_intermediate_history_cannot_be_published(self):
        self.parents = f"{HEAD} {'a' * 40}"
        self.have_pr = False
        calls, _ = self.run_delivery()
        self.assertEqual(calls, [])
        self.store.update.assert_called_once_with("job", blocker="github_delivery_invalid_history")

    def test_publishes_receipt_without_sending_evidence_path(self):
        self.have_pr = False
        calls, _ = self.run_delivery()
        create = next(argv for argv in calls if argv[:3] == ["gh", "pr", "create"])
        body = create[create.index("--body") + 1]
        self.assertIn(self.job["outcome"]["review_evidence_digest"], body)
        self.assertNotIn(str(self.evidence), body)
        self.assertNotIn(self.evidence.name, body)

    def test_wrong_pr_head_cannot_merge(self):
        self.pr["headRefOid"] = "4" * 40
        calls, _ = self.run_delivery()
        self.assertFalse(any(argv[:3] == ["gh", "pr", "merge"] for argv in calls))
        self.store.update.assert_called_once_with("job", blocker="github_delivery_revision_mismatch")

    def test_unpublished_local_history_does_not_push(self):
        self.have_pr, self.published = False, False
        calls, _ = self.run_delivery()
        self.assertFalse(any(argv[:2] == ["git", "push"] for argv in calls))
        self.store.update.assert_called_once_with("job", blocker="github_delivery_base_not_published")

    def test_missing_check_or_unresolved_thread_does_not_merge(self):
        checks = self.pr["statusCheckRollup"]
        for current_checks, self.threads_clear in [(checks[1:], True), (checks, False)]:
            with self.subTest(checks=current_checks, threads_clear=self.threads_clear):
                self.pr["statusCheckRollup"] = current_checks
                calls, _ = self.run_delivery()
                self.assertFalse(any(argv[:3] == ["gh", "pr", "merge"] for argv in calls))

    def test_advanced_base_does_not_merge(self):
        self.remote_base = "5" * 40
        calls, _ = self.run_delivery()
        self.assertFalse(any(argv[:3] == ["gh", "pr", "merge"] for argv in calls))
        self.store.update.assert_called_once_with("job", blocker="github_delivery_base_advanced")

    def test_missing_or_inadequate_server_side_protection_does_not_merge(self):
        for unavailable, strict in [(True, True), (False, False)]:
            self.protection_unavailable = unavailable
            self.protection["required_status_checks"]["strict"] = strict
            calls, _ = self.run_delivery()
            self.assertFalse(any(argv[:3] == ["gh", "pr", "merge"] for argv in calls))
            self.store.update.assert_called_with("job", blocker="github_delivery_branch_protection_required")

    def test_unbound_required_contexts_cannot_merge(self):
        checks = self.protection["required_status_checks"]
        bound = checks["checks"]
        for value in (None, -1, 123, "15368"):
            with self.subTest(app_id=value):
                checks["checks"] = [{**bound[0], "app_id": value}, *bound[1:]]
                calls, _ = self.run_delivery()
                self.assertFalse(any(argv[:3] == ["gh", "pr", "merge"] for argv in calls))
                self.store.update.assert_called_with("job", blocker="github_delivery_branch_protection_required")
        del checks["checks"]
        checks["contexts"] = [check["context"] for check in bound]
        calls, _ = self.run_delivery()
        self.assertFalse(any(argv[:3] == ["gh", "pr", "merge"] for argv in calls))

    def test_ci_entry_points_cannot_use_automatic_delivery(self):
        for path in (
            ".github/workflows/check.yml", ".github/actions/internal/action.yml",
            "Makefile", "package.json", "app/package.json", "app/package-lock.json", "pyproject.toml",
            "app/vite.config.ts", "app/vitest.config.mts", "e2e/playwright.config.ts",
            "scripts/e2e_server.py", "scripts/test_dependency_install_guard.py", "tests/conftest.py",
        ):
            with self.subTest(path=path):
                self.changed_path = path
                calls, _ = self.run_delivery()
                self.assertEqual(calls, [])
                self.store.update.assert_called_with(
                    "job", blocker="github_delivery_ci_change_requires_manual_review",
                )

    def test_merge_guards_exact_head_and_checks_this_pr_threads(self):
        calls, reviews = self.run_delivery()
        reviews.assert_called_once_with(self.config, number=123)
        merge = next(argv for argv in calls if argv[:3] == ["gh", "pr", "merge"])
        self.assertEqual(merge[3:7], ["123", "--merge", "--match-head-commit", HEAD])

    def test_merged_pr_recovers_only_with_green_checks_and_ancestry(self):
        self.pr["state"] = "MERGED"
        self.published = False
        self.run_delivery()
        self.store.update.assert_called_once_with("job", blocker="github_delivery_merge_unverified")
        self.store.reset_mock()
        self.published = True
        self.run_delivery()
        self.store.update.assert_called_once_with(
            "job", stage="integrated", blocker="",
            payload=dict(self.job["payload"], github_merge=MERGE, github_pr=123),
        )
