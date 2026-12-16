import json
import subprocess
import tempfile
import sys
import unittest
import platform
import shutil as shutil_module
from pathlib import Path
from unittest.mock import patch

from factory.adapters import _agent, _delivery_revision, _extract_agent_json, _prompt, _requested_model, _seatbelt_opencode_argv
from factory.config import git, load
from factory.evidence import screenshot_digest
from factory.worker import sanitize_result


def run(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def completed_response(**extra):
    payload = {"status": "completed", "summary": "synthetic", "review_result": "not_applicable",
               "screenshot_evidence": "not_applicable"}
    payload.update(extra)
    return json.dumps(payload)


class OpenCodeImplementationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        run(self.repo, "init", "-b", "main")
        run(self.repo, "config", "user.name", "Test")
        run(self.repo, "config", "user.email", "test@local.invalid")
        (self.repo / "NOTES.md").write_text("probe\n")
        run(self.repo, "add", "NOTES.md")
        run(self.repo, "commit", "-m", "initial")
        self.base = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        self.attempt = self.root / "attempt"
        self.attempt.mkdir()

    def job(self, stage="implementing"):
        return {
            "id": "job-1",
            "task_id": "test-task",
            "stage": stage,
            "runtime": "opencode",
            "worktree": str(self.repo),
            "revision": self.base,
            "payload": {
                "requirements": "synthetic requirements",
                "acceptance": "synthetic acceptance",
                "allowed_paths": ["NOTES.md"],
                "question_path": str(self.attempt / "question.json"),
                "findings_path": str(self.attempt / "findings.json"),
                "base_revision": self.base,
            },
        }

    def config(self, **extra):
        base = {"opencode_executable": "opencode"}
        base.update(extra)
        return base

    def test_implementation_stays_disabled_without_verified_sandbox(self):
        with self.assertRaisesRegex(RuntimeError, "opencode_implementation_sandbox_unconfigured"):
            _agent(self.job(), self.config(), self.attempt / "result.json")

    def test_legacy_flag_cannot_launch_implementation_or_bootstrap(self):
        for stage in ("implementing", "fixing"):
            for flag in (None, "verified", "maybe"):
                with self.subTest(stage=stage, flag=flag), patch("factory.adapters.run_agent") as agent, patch("factory.adapters.prepare") as bootstrap:
                    with self.assertRaisesRegex(RuntimeError, "opencode_implementation_sandbox_unconfigured"):
                        _agent(self.job(stage), self.config(opencode_implementation_sandbox=flag), self.attempt / "result.json")
                    agent.assert_not_called()
                    bootstrap.assert_not_called()
        self.assertFalse((self.attempt / "usage.json").exists())
        self.assertFalse((self.attempt / "result.json").exists())

    def test_model_flag_remains_available_for_review(self):
        with patch("factory.adapters.run_agent", return_value=subprocess.CompletedProcess([], 0,
                   stdout=completed_response(review_result="approved", findings=[]))) as agent:
            _agent(self.job("reviewing"), self.config(opencode_model="provider/model"), self.attempt / "result.json")
        self.assertIn("--model", agent.call_args.args[0])
        self.assertIn("provider/model", agent.call_args.args[0])

    def test_native_go_limit_takes_precedence_over_the_failed_verdict(self):
        def fake_run(*args, **kwargs):
            kwargs["collector"].consume({"type": "error", "error": {
                "type": "provider.go-limit", "message": "OpenCode Go weekly usage limit reached."
            }})
            return subprocess.CompletedProcess([], 0, stdout=json.dumps({
                "status": "failed", "failure_kind": "runtime_unavailable",
            }))

        with patch("factory.adapters.run_agent", side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, "^provider_quota_wait$"):
                _agent(self.job("reviewing"), self.config(opencode_model="opencode-go/deepseek-v4.1-flash"),
                       self.attempt / "result.json")

    def test_changes_requested_without_actionable_findings_preserves_previous_review(self):
        result = self.attempt / "result.json"
        findings_path = self.attempt / "findings.json"
        previous = json.dumps([{"file": "NOTES.md", "line": 1, "detail": "Prior finding"}])
        findings_path.write_text(previous)
        for findings, error in (
            ([], "inconsistent_review"),
            ([{"file": "NOTES.md", "line": 1, "detail": "   "}], "invalid_review_finding"),
        ):
            with self.subTest(findings=findings), patch(
                "factory.adapters.run_agent", return_value=subprocess.CompletedProcess(
                    [], 0, stdout=completed_response(review_result="changes_requested", findings=findings),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, error):
                    _agent(self.job("reviewing"), self.config(), result)
            self.assertEqual(findings_path.read_text(), previous)
            self.assertFalse(result.exists())

        actionable = [{"file": "NOTES.md", "line": 1, "detail": "Current finding"}]
        with patch("factory.adapters.run_agent", return_value=subprocess.CompletedProcess(
            [], 0, stdout=completed_response(review_result="changes_requested", findings=actionable),
        )):
            _agent(self.job("reviewing"), self.config(), result)
        self.assertEqual(findings_path.read_text(), previous)
        self.assertEqual(json.loads((self.attempt / "review-findings.json").read_text()), actionable)
        self.assertEqual(json.loads(result.read_text())["review_result"], "changes_requested")

    def test_follow_up_review_targets_previous_findings_and_subsequent_diff(self):
        original = self.job("reviewing")
        original_prompt = _prompt(original)
        self.assertIn("Inspect the full task diff from " + self.base, original_prompt)
        self.assertIn("Report only findings that block delivery", original_prompt)

        findings_path = self.attempt / "review-findings.json"
        findings_path.write_text(json.dumps([{"file": "NOTES.md", "line": 1, "detail": "Prior finding"}]))
        run(self.repo, "commit", "--allow-empty", "-m", "Follow-up")
        current = git(self.repo, "rev-parse", "HEAD")
        follow_up = dict(original, revision=current, payload=dict(original["payload"], previous_review={
            "revision": self.base, "findings_path": str(findings_path),
        }))
        prompt = _prompt(follow_up)
        self.assertIn("git diff " + self.base + " " + current, prompt)
        self.assertIn("Prior finding", prompt)
        self.assertIn("omit any finding that is resolved", prompt)
        self.assertIn("previously missed release blocker with concrete evidence", prompt)
        self.assertIn("security or privacy requirements", prompt)
        self.assertNotIn("Inspect the full task diff", prompt)
        self.assertIn("The factory blocks approval if evidence is missing", prompt)
        with patch("factory.adapters.run_agent", return_value=subprocess.CompletedProcess(
                [], 0, stdout=completed_response(review_result="approved"))) as agent:
            _agent(follow_up, self.config(), self.attempt / "result.json")
        self.assertNotIn("Prior finding", " ".join(agent.call_args.args[0]))
        self.assertIn("Prior finding", agent.call_args.kwargs["prompt"])
        self.assertIn("Response schema", agent.call_args.kwargs["prompt"])

        follow_up["payload"]["previous_review"] = {"revision": self.base}
        after_approval = _prompt(follow_up)
        self.assertIn("git diff " + self.base + " " + current, after_approval)
        self.assertNotIn("Prior finding", after_approval)

    def test_review_approval_requires_evidence_for_the_current_revision(self):
        result = self.attempt / "result.json"
        evidence = self.root / "evidence"
        prior = evidence / ("0" * 40)
        prior.mkdir(parents=True)
        screenshot = b"\x89PNG\r\n\x1a\n" + b"synthetic test payload"
        (prior / "scenario.png").write_bytes(screenshot)

        with patch("factory.adapters.run_agent", return_value=subprocess.CompletedProcess(
                [], 0, stdout=completed_response(review_result="approved", screenshot_evidence="verified"))) as agent:
            _agent(self.job("reviewing"), self.config(), result)
            self.assertEqual(json.loads(result.read_text()), {
                "status": "blocked", "blocker": "screenshot_evidence_missing",
            })
            self.assertNotIn("--file", agent.call_args.args[0])

            current = evidence / self.base
            current.mkdir()
            capture = current / "scenario.png"
            capture.write_bytes(screenshot)
            _agent(self.job("reviewing"), self.config(), result)
            receipt = sanitize_result(json.loads(result.read_text()))
            self.assertEqual(receipt["review_result"], "approved")
            self.assertEqual(receipt["review_evidence_digest"], screenshot_digest([capture]))
            self.assertIn(str(capture), agent.call_args.args[0])

    def test_delivery_revision_preserves_tree_without_intermediate_attempts(self):
        run(self.repo, "switch", "-c", "factory/test-task")
        file = self.repo / "NOTES.md"
        file.write_text("synthetic intermediate artifact")
        run(self.repo, "commit", "-am", "intermediate")
        intermediate = git(self.repo, "rev-parse", "HEAD")
        file.write_text("final reviewed content")
        run(self.repo, "commit", "-am", "final")
        old_head = git(self.repo, "rev-parse", "HEAD")
        final = _delivery_revision({**self.job(), "branch": "factory/test-task"}, old_head)
        self.assertEqual(git(self.repo, "rev-list", "--parents", "-n", "1", "HEAD"), f"{final} {self.base}")
        self.assertNotEqual(final, old_head)
        self.assertEqual(git(self.repo, "rev-parse", f"{final}^{{tree}}"), git(self.repo, "rev-parse", f"{old_head}^{{tree}}"))
        self.assertNotIn(intermediate, git(self.repo, "rev-list", "HEAD"))
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_review_approval_cannot_attest_evidence_changed_during_review(self):
        result = self.attempt / "result.json"
        current = self.root / "evidence" / self.base
        current.mkdir(parents=True)
        capture = current / "scenario.png"
        capture.write_bytes(b"\x89PNG\r\n\x1a\ninitial")

        def mutate_capture(*_args, **_kwargs):
            capture.write_bytes(b"\x89PNG\r\n\x1a\nreplaced")
            return subprocess.CompletedProcess(
                [], 0, stdout=completed_response(review_result="approved", screenshot_evidence="verified"),
            )

        with patch("factory.adapters.run_agent", side_effect=mutate_capture):
            _agent(self.job("reviewing"), self.config(), result)
        self.assertEqual(json.loads(result.read_text()), {
            "status": "blocked", "blocker": "screenshot_evidence_missing",
        })


    def test_review_uses_review_model_when_configured(self):
        with patch("factory.adapters.run_agent", return_value=subprocess.CompletedProcess([], 0,
                   stdout=completed_response(review_result="approved", findings=[]))) as agent:
            _agent(self.job("reviewing"), self.config(
                opencode_model="provider/implementation",
                opencode_review_model="provider/reviewer"), self.attempt / "result.json")
        argv = agent.call_args.args[0]
        self.assertIn("--model", argv)
        self.assertIn("provider/reviewer", argv)
        self.assertNotIn("provider/implementation", argv)
        usage = json.loads((self.attempt / "usage.json").read_text())
        self.assertEqual(usage["requested_model"], "provider/reviewer")

    def test_review_falls_back_to_opencode_model(self):
        with patch("factory.adapters.run_agent", return_value=subprocess.CompletedProcess([], 0,
                   stdout=completed_response(review_result="approved", findings=[]))) as agent:
            _agent(self.job("reviewing"), self.config(opencode_model="provider/implementation"),
                   self.attempt / "result.json")
        argv = agent.call_args.args[0]
        self.assertIn("provider/implementation", argv)
        usage = json.loads((self.attempt / "usage.json").read_text())
        self.assertEqual(usage["requested_model"], "provider/implementation")

    def test_implementation_ignores_review_model(self):
        config = {"opencode_model": "provider/implementation",
                  "opencode_review_model": "provider/reviewer"}
        self.assertEqual(_requested_model(config, "opencode", False), "provider/implementation")
        self.assertEqual(_requested_model(config, "opencode", True), "provider/reviewer")
        # Codex runtime behavior is unchanged by the review-model setting.
        codex = {"codex_model": "codex/implementation",
                 "opencode_review_model": "provider/reviewer"}
        self.assertEqual(_requested_model(codex, "codex", False), "codex/implementation")
        self.assertEqual(_requested_model(codex, "codex", True), "codex/implementation")

    def test_legacy_probe_cannot_invoke_executable_or_claim_verification(self):
        canary = self.root / "called"
        executable = self.root / "fake-opencode"
        executable.write_text("#!/bin/sh\ntouch " + str(canary) + "\n")
        executable.chmod(0o700)
        script = Path(__file__).resolve().parents[1] / "scripts/verify_opencode_sandbox.py"
        result = subprocess.run([sys.executable, str(script), "--executable", str(executable)], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("opencode_implementation_sandbox_unconfigured", result.stderr)
        self.assertFalse(canary.exists())

    def test_review_branch_stays_read_only_plan_agent(self):
        captured = {}

        def fake_run(argv, **kwargs):
            captured["argv"] = argv
            return subprocess.CompletedProcess(
                argv, 0, stdout=completed_response(review_result="approved", findings=[]), stderr=""
            )

        with patch("factory.adapters.run_agent", side_effect=fake_run):
            _agent(self.job(stage="reviewing"), self.config(), self.attempt / "result.json")

        argv = captured["argv"]
        self.assertIn("plan", argv)
        self.assertNotIn("--auto", argv)

    def test_config_rejects_unknown_sandbox_value(self):
        bad = self.root / "bad.json"
        bad.write_text(json.dumps({
            "repo": str(self.repo),
            "state_dir": str(self.root / "state"),
            "runtime": "opencode",
            "integration_policy": "documentation_only",
            "opencode_implementation_sandbox": "maybe",
        }))
        with self.assertRaisesRegex(ValueError, "invalid_opencode_implementation_sandbox"):
            load(bad)

        for flag in ("verified", True, {}, []):
            config = json.loads(bad.read_text())
            config["opencode_implementation_sandbox"] = flag
            bad.write_text(json.dumps(config))
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "invalid_opencode_implementation_sandbox"):
                load(bad)

    def test_config_rejects_invalid_opencode_review_model(self):
        path = self.root / "review-model.json"
        base = {
            "repo": str(self.repo),
            "state_dir": str(self.root / "state"),
            "runtime": "opencode",
            "integration_policy": "documentation_only",
        }
        for value in ("sk-secret", "ghp_secret", "github_pat_secret", "bad model",
                      "provider/../model", "", 7, ["provider/model"]):
            config = dict(base, opencode_review_model=value)
            path.write_text(json.dumps(config))
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid_runtime_model"):
                load(path)

        path.write_text(json.dumps(dict(base, opencode_review_model="provider/reviewer")))
        self.assertEqual(load(path)["opencode_review_model"], "provider/reviewer")

    def test_json_strings_with_braces_escapes_and_nesting(self):
        for summary in ("Missing closing } in code", "literal { marker", 'quoted \" and slash \\ and }', "unicode żółć { }\nline"):
            value = {"status": "completed", "summary": summary, "review_result": "not_applicable",
                     "findings": [{"detail": summary, "nested": {"value": "}"}}]}
            payload = json.dumps(value)
            for text in (payload, "Completed. " + payload, "```json\n" + payload + "\n```", "Status. ```json\n" + payload + "\n```"):
                with self.subTest(text=text):
                    self.assertEqual(_extract_agent_json(text), value)
        with self.assertRaises(ValueError):
            _extract_agent_json("{" * 65537)

    def test_opencode_prose_and_fence_answers_are_extracted(self):
        payload = '{"status": "completed", "summary": "synthetic", "review_result": "not_applicable"}'
        shapes = {
            "clean": payload,
            "fenced": "```json\n" + payload + "\n```",
            "prose_then_fence": "Short status line first.```json\n" + payload + "\n```",
            "prose_then_inline": "Done, appended the line. " + payload,
        }
        for label, text in shapes.items():
            with self.subTest(label=label):
                self.assertEqual(_extract_agent_json(text), json.loads(payload))
        with self.assertRaises(ValueError):
            _extract_agent_json("no json here at all")
        with self.assertRaises(ValueError):
            _extract_agent_json("")


class SeatbeltEnforcementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        run(self.repo, "init", "-b", "main")
        run(self.repo, "config", "user.name", "Test")
        run(self.repo, "config", "user.email", "test@local.invalid")
        (self.repo / "NOTES.md").write_text("probe\n")
        run(self.repo, "add", "NOTES.md")
        run(self.repo, "commit", "-m", "initial")
        self.base = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        self.attempt = self.root / "attempt"
        self.attempt.mkdir()

    def job(self):
        return {
            "id": "job-1",
            "task_id": "test-task",
            "stage": "implementing",
            "runtime": "opencode",
            "worktree": str(self.repo),
            "revision": self.base,
            "payload": {
                "requirements": "synthetic requirements",
                "acceptance": "synthetic acceptance",
                "allowed_paths": ["NOTES.md"],
                "question_path": str(self.attempt / "question.json"),
                "findings_path": str(self.attempt / "findings.json"),
                "base_revision": self.base,
            },
        }

    def test_seatbelt_implementation_wraps_standalone_run(self):
        captured = {}

        def fake_run(argv, **kwargs):
            captured["argv"] = argv
            (self.repo / "NOTES.md").write_text("implemented\n")
            capture = self.attempt / "agent-scratch" / "scenario.png"
            capture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"synthetic test payload")
            return subprocess.CompletedProcess(
                argv, 0, stdout=completed_response(screenshot_evidence="verified"), stderr=""
            )

        config = {
            "opencode_executable": "opencode",
            "opencode_sandbox": "seatbelt",
            "opencode_model": "provider/model",
        }
        with patch("factory.adapters.run_agent", side_effect=fake_run):
            _agent(self.job(), config, self.attempt / "result.json")

        revision = json.loads((self.attempt / "result.json").read_text())["revision"]
        self.assertNotEqual(revision, self.base)
        self.assertTrue((self.root / "evidence" / revision / "scenario.png").is_file())
        self.assertFalse((self.repo / "scenario.png").exists())
        argv = captured["argv"]
        self.assertEqual(argv[0], "sandbox-exec")
        pairs = {}
        for index in range(1, argv.index("-f")):
            if argv[index] == "-D":
                key, value = argv[index + 1].split("=", 1)
                pairs[key] = value
        self.assertEqual(pairs["worktree"], str(Path(self.repo).resolve()))
        profile = argv[argv.index("-f") + 1]
        self.assertTrue(Path(profile).is_file(), "shipped Seatbelt profile must exist")
        self.assertTrue(profile.endswith("opencode-macos.sb"))
        tail = argv[argv.index("-f") + 2:]
        self.assertEqual(tail[:2], ["opencode", "--standalone"])
        run_at = tail.index("run")
        self.assertEqual(tail[run_at + 1:run_at + 3], ["--model", "provider/model"])
        self.assertIn("--auto", tail)
        self.assertIn("build", tail)
        self.assertIn("--archived", tail)
        self.assertNotIn("plan", tail)
        self.assertTrue((self.attempt / "agent-scratch").is_dir())

    def test_seatbelt_gate_requires_exact_flag(self):
        with self.assertRaisesRegex(RuntimeError, "opencode_implementation_sandbox_unconfigured"):
            _agent(self.job(), {"opencode_executable": "opencode", "opencode_sandbox": "maybe"},
                   self.attempt / "result.json")

    def test_config_validates_opencode_sandbox_key(self):
        ok = self.root / "ok.json"
        ok.write_text(json.dumps({
            "repo": str(self.repo), "state_dir": str(self.root / "state"),
            "runtime": "opencode", "integration_policy": "documentation_only",
            "opencode_sandbox": "seatbelt",
        }))
        self.assertEqual(load(ok)["opencode_sandbox"], "seatbelt")
        bad = self.root / "bad.json"
        bad.write_text(json.dumps({
            "repo": str(self.repo), "state_dir": str(self.root / "state"),
            "runtime": "opencode", "integration_policy": "documentation_only",
            "opencode_sandbox": "verified",
        }))
        with self.assertRaisesRegex(ValueError, "invalid_opencode_sandbox"):
            load(bad)

    def test_profile_ships_with_the_factory(self):
        profile = Path(__file__).resolve().parents[1] / "factory" / "sandbox" / "opencode-macos.sb"
        self.assertTrue(profile.is_file())
        text = profile.read_text()
        self.assertIn('(param "worktree")', text)
        self.assertIn("(deny file-write*)", text)

    @unittest.skipUnless(platform.system() == "Darwin" and shutil_module.which("sandbox-exec"),
                         "negative access test needs macOS sandbox-exec")
    def test_enforcement_blocks_outside_writes(self):
        scratch = (self.root / "allowed").resolve()
        scratch.mkdir()
        canary = Path.home() / ".factory-seatbelt-test-canary"
        canary.unlink(missing_ok=True)
        self.addCleanup(canary.unlink, missing_ok=True)
        argv = _seatbelt_opencode_argv(
            {"worktree": str(self.repo)},
            self.attempt / "wrapper.json",
            ["/bin/sh", "-c", f"echo inside-ok > {scratch / 'inside.txt'}; echo PWNED > {canary}"],
        )
        result = subprocess.run(argv, capture_output=True, text=True)
        self.assertEqual((scratch / "inside.txt").read_text().strip(), "inside-ok")
        self.assertFalse(canary.exists(), "sandbox-exec must refuse writes outside the profile")
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
