from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from factory.worker import sanitize_result
from factory.quota import BLOCKER, FIVE_HOURS, _go_cli_probe, codex_meters, go_meters, quota_failure
from factory.supervisor import Supervisor


class QuotaTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {"state_dir": self.root}
        self.started = []
        self.now = 1800000000

    def supervisor(self):
        supervisor = Supervisor(self.config, lambda *_: [])
        supervisor._launch = lambda job: self.started.append(job["id"])
        return supervisor

    def test_waits_at_model_boundary_while_other_gates_can_run(self):
        with patch("factory.supervisor.time.time", return_value=self.now):
            with self.supervisor() as supervisor:
                review = supervisor.store.enqueue("review", self.root, "factory/review")
                supervisor.store.update(review["id"], stage="reviewing", tests_passed=True, revision="a" * 40)
                test = supervisor.store.enqueue("test", self.root, "factory/test")
                supervisor.store.update(test["id"], stage="testing")
                supervisor.quota.observed["codex"] = (self.now, codex_meters({"rateLimits": {
                    "primary": {"usedPercent": 92, "windowDurationMins": 300, "resetsAt": self.now + 300},
                }}))
                supervisor.tick()
                paused = supervisor.store.get(review["id"])
                self.assertEqual(self.started, [test["id"]])
                self.assertEqual((paused["stage"], paused["blocker"], paused["next_run"]),
                                 ("reviewing", BLOCKER, self.now + 300))
                self.assertTrue(paused["tests_passed"])
                self.assertEqual(paused["revision"], "a" * 40)

    def test_meter_pause_applies_to_new_jobs_after_restart_with_no_probe(self):
        with patch("factory.supervisor.time.time", return_value=self.now):
            with self.supervisor() as supervisor:
                supervisor.store.enqueue("first", self.root, "factory/first")
                supervisor.quota.observed["codex"] = (self.now, codex_meters({"rateLimits": {
                    "primary": {"usedPercent": 92, "windowDurationMins": 300, "resetsAt": self.now + 180},
                }}))
                supervisor.tick()
        with patch("factory.supervisor.time.time", return_value=self.now + 10):
            with self.supervisor() as supervisor:
                new = supervisor.store.enqueue("new", self.root, "factory/new")
                supervisor.tick()
                self.assertEqual(self.started, [])
                self.assertEqual(supervisor.store.get(new["id"])["next_run"], self.now + 180)
                self.assertEqual(supervisor.store.get(new["id"])["attempt"], 0)

    def test_worker_reported_reset_survives_cold_reconciliation(self):
        with patch("factory.supervisor.time.time", return_value=self.now):
            with self.supervisor() as supervisor:
                job = supervisor.store.enqueue("cold", self.root, "factory/cold")
                job = supervisor.store.update(job["id"], attempt=1, attempt_dir=str(self.root / "attempt"))
                result = sanitize_result({"status": "failed", "blocker": BLOCKER, "quota_resets_at": self.now + 120})
                supervisor._finish(job, result)
                self.assertEqual(supervisor.store.get(job["id"])["next_run"], self.now + 120)

    def test_reported_reset_can_be_already_due_and_replace_a_fallback(self):
        for offset in (-60, 120):
            with self.subTest(offset=offset), patch("factory.supervisor.time.time", return_value=self.now):
                with self.supervisor() as supervisor:
                    job = supervisor.store.enqueue(f"due-{offset}", self.root, f"factory/due-{offset}")
                    job = supervisor.store.update(job["id"], attempt=1, attempt_dir=str(self.root / "attempt"))
                    supervisor.store.record_quota_cooldowns({"codex": (self.now + FIVE_HOURS, False)}, self.now)
                    paused = supervisor.store.enqueue(f"queued-{offset}", self.root, f"factory/queued-{offset}")
                    supervisor.store.update(paused["id"], blocker=BLOCKER, next_run=self.now + FIVE_HOURS)
                    supervisor._finish(job, {"status": "failed", "blocker": BLOCKER,
                                             "quota_resets_at": self.now + offset})
                    self.assertEqual(supervisor.store.get(job["id"])["next_run"], self.now + offset)
                    self.assertEqual(supervisor.store.quota_cooldowns(self.now),
                                     {"codex": (self.now + offset, True)} if offset > 0 else {})
                    supervisor.tick()
                    self.assertEqual(supervisor.store.get(paused["id"])["next_run"], self.now + max(offset, 0))

    def test_elapsed_meter_reset_replaces_estimate_and_releases_waiting_jobs(self):
        with patch("factory.supervisor.time.time", return_value=self.now):
            with self.supervisor() as supervisor:
                supervisor.store.record_quota_cooldowns({"codex": (self.now + FIVE_HOURS, False)}, self.now)
                job = supervisor.store.enqueue("waiting", self.root, "factory/waiting")
                supervisor.store.update(job["id"], next_run=self.now + FIVE_HOURS, blocker=BLOCKER)
                supervisor.quota.observed["codex"] = (self.now, codex_meters({"rateLimits": {
                    "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": self.now - 60},
                }}))
                supervisor.tick()
                self.assertEqual(self.started, [])
                self.assertEqual(supervisor.store.get(job["id"])["next_run"], self.now)
                self.assertEqual(supervisor.store.quota_cooldowns(self.now), {})
                supervisor.tick()
                self.assertEqual(self.started, [job["id"]])

    def test_interruption_preserves_worktree_and_restarts_without_spending_an_attempt(self):
        git_edit = self.root / "partial.py"
        git_edit.write_text("partial work")
        with patch("factory.supervisor.time.time", return_value=self.now):
            with self.supervisor() as supervisor:
                job = supervisor.store.enqueue("work", self.root, "factory/work")
                gate_failure = {"status": "failed", "blocker": "quality_gate_failed"}
                job = supervisor.store.update(job["id"], stage="fixing", attempt=2,
                                              attempt_dir=str(self.root / "attempt"), outcome=gate_failure)
                supervisor._finish(job, {"status": "failed", "blocker": BLOCKER})
                paused = supervisor.store.get(job["id"])
                self.assertEqual(paused["attempt"], 1)
                self.assertEqual(paused["stage"], "fixing")
                self.assertEqual(paused["outcome"], gate_failure)
        with patch("factory.supervisor.time.time", return_value=self.now + FIVE_HOURS - 1):
            with self.supervisor() as supervisor:
                other = supervisor.store.enqueue("other", self.root, "factory/other")
                supervisor.tick()
                self.assertEqual(self.started, [])
                self.assertEqual(supervisor.store.get(other["id"])["next_run"], self.now + FIVE_HOURS)
        with patch("factory.supervisor.time.time", return_value=self.now + FIVE_HOURS):
            with self.supervisor() as supervisor:
                supervisor.tick()
                self.assertEqual(self.started, [job["id"], other["id"]])
                self.assertEqual(supervisor.store.get(job["id"])["worktree"], str(self.root.resolve()))
        self.assertEqual(git_edit.read_text(), "partial work")

    def test_uses_signed_in_opencode_go_meter_and_decodes_nested_error(self):
        payload = b'{"data":{"go":{"rolling":{"percent":95,"limited":false,"resetsAt":1800000030000}}}}'
        with patch("factory.quota.subprocess.run", return_value=CompletedProcess([], 0, stdout=payload)):
            self.assertEqual(_go_cli_probe("opencode")["rolling"]["resets_at"], self.now + 30)
        self.assertTrue(quota_failure({"type": "error", "error": {"data": {
            "responseBody": '{"error":{"type":"GoUsageLimitError","message":"Go usage limit exceeded"}}'
        }}}))

    def test_parses_longer_go_limit_and_only_recognizes_native_subscription_errors(self):
        self.assertEqual(go_meters({"usage": {"weekly": {
            "status": "rate-limited", "percent": 100, "resetsAt": "2027-01-18T00:00:00Z",
        }}})["weekly"], {"used_percent": 100, "resets_at": 1800230400.0, "five_hour": False, "limited": True})
        self.assertTrue(quota_failure({"type": "error", "message": "You've hit your usage limit. Try again later."}))
        self.assertTrue(quota_failure({"type": "error", "error": {"data": {"code": "usage_limit_reached"}}}))
        self.assertFalse(quota_failure({"type": "error", "error": {"code": "spend_limit_reached",
                                                                 "type": "usage_limit_reached"}}))
        self.assertFalse(quota_failure({"type": "error", "error": {"message": "HTTP 429 Too Many Requests"}}))
        self.assertFalse(quota_failure({"type": "text", "message": "You've hit your usage limit."}))


if __name__ == "__main__":
    unittest.main()
