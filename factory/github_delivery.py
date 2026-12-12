"""Publish and merge exact reviewed revisions through the project's GitHub CI."""
from __future__ import annotations

import fcntl
import json
from pathlib import Path
import re
from urllib.parse import quote

from .config import command, git, github_delivery_enabled
from .evidence import screenshot_digest, screenshots
from .scope import verify_paths
from .tracker import bd, issue_by_id, reviews_clear

SHA = re.compile(r"[0-9a-f]{40}")
TASK = re.compile(r"buchos-[a-z0-9]+(?:\.[0-9]+)*")
REQUIRED_CHECKS = {("CI", "check"), ("Check", "make check"), ("Check", "make e2e")}
GITHUB_ACTIONS_APP_ID = 15368
CI_ENTRY_POINTS = frozenset({
    "GNUmakefile", "makefile", "Makefile",
    "package.json", "package-lock.json", "npm-shrinkwrap.json", ".npmrc",
    "app/package.json", "app/package-lock.json", "app/npm-shrinkwrap.json", "app/.npmrc",
    "pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini",
    "app/tsconfig.json", "e2e/playwright.config.ts",
    "scripts/__init__.py", "scripts/e2e_server.py",
    "scripts/guard_node_modules.py", "scripts/test_dependency_install_guard.py",
})
PR_FIELDS = "number,url,state,isCrossRepository,baseRefName,headRefName,headRefOid,mergeCommit,mergeStateStatus,reviewDecision,isDraft,statusCheckRollup"


def checks_passed(checks):
    successful = set()
    for check in checks:
        if check.get("status") != "COMPLETED" or check.get("conclusion") != "SUCCESS":
            return False
        successful.add((check.get("workflowName"), check.get("name")))
    return REQUIRED_CHECKS <= successful


def changes_ci_entry_points(paths):
    return any(
        path in CI_ENTRY_POINTS
        or path.startswith((".github/workflows/", ".github/actions/"))
        or path.split("/")[-1] == "conftest.py"
        or re.fullmatch(r"app/(?:vite|vitest)\.config\.[cm]?[jt]s", path)
        for path in paths
    )


def merge_protection_verified(config, repository, base):
    protection = command([config.get("gh_executable", "gh"), "api",
                          f"repos/{repository}/branches/{quote(base, safe='')}/protection"],
                         cwd=config["repo"], timeout=30)
    if protection.returncode:
        return False
    try:
        settings = json.loads(protection.stdout)
        checks = settings["required_status_checks"]
        required_contexts = {name for _, name in REQUIRED_CHECKS}
        bindings = [check for check in checks["checks"] if check["context"] in required_contexts]
        return (checks["strict"] is True
                and required_contexts == {check["context"] for check in bindings}
                and all(check.get("app_id") == GITHUB_ACTIONS_APP_ID for check in bindings)
                and settings["enforce_admins"]["enabled"] is True
                and settings["required_conversation_resolution"]["enabled"] is True)
    except (ValueError, KeyError, TypeError):
        return False


def verified_repository(config):
    repo = config["repo"]
    repository = config["github_delivery"]["repository"]
    remote = git(repo, "remote", "get-url", "origin")
    push_remote = git(repo, "remote", "get-url", "--push", "origin")
    valid_remotes = {f"{scheme}{repository}{suffix}" for scheme in
                     ("git@github.com:", "https://github.com/", "ssh://git@github.com/")
                     for suffix in ("", ".git")}
    if remote not in valid_remotes or push_remote not in valid_remotes:
        raise RuntimeError("github_delivery_remote_mismatch")

    return repository


def deliver_locked(config, store):
    with (Path(config["state_dir"]) / "github-delivery.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        deliver(config, store)


def deliver(config, store):
    if not github_delivery_enabled(config):
        return
    repo = config["repo"]
    repository = verified_repository(config)
    base = config["base_branch"]

    def gh(*args, parse=False):
        result = command([config.get("gh_executable", "gh"), "pr", *args, "--repo", repository],
                         cwd=repo, timeout=30)
        if result.returncode:
            raise RuntimeError("github_delivery_operation_failed")
        return json.loads(result.stdout) if parse else None

    for job in store.jobs():
        task, branch, revision = job["task_id"], job["branch"], job["revision"]
        if (job["stage"] != "ready" or not job["tests_passed"] or job["review_result"] != "approved"
                or job["reviewed_revision"] != revision or not SHA.fullmatch(revision)
                or not TASK.fullmatch(task) or branch != f"factory/{task}"):
            continue
        issue = issue_by_id(config, task)
        meta = issue.get("metadata", {})
        if (issue["status"] != "in_review" or meta.get("factory_job_id") != job["id"]
                or meta.get("factory_project") != config["state_dir"]):
            continue
        if git(job["worktree"], "rev-parse", "HEAD") != revision or git(job["worktree"], "status", "--porcelain"):
            store.update(job["id"], blocker="github_delivery_worktree_changed")
            continue
        evidence_root = Path(config["state_dir"]) / "jobs" / job["id"] / "evidence" / revision
        images = screenshots(evidence_root)
        digest = screenshot_digest(images)
        if not digest or job.get("outcome", {}).get("review_evidence_digest") != digest:
            store.update(job["id"], blocker="github_delivery_review_evidence_missing")
            continue
        job_base = job["payload"]["base_revision"]
        if not SHA.fullmatch(job_base):
            store.update(job["id"], blocker="github_delivery_invalid_history")
            continue
        parents = git(repo, "rev-list", "--parents", "-n", "1", revision).split()
        if job_base == revision or parents != [revision, job_base]:
            store.update(job["id"], blocker="github_delivery_invalid_history")
            continue
        changed = git(job["worktree"], "diff", "--name-only", "--no-renames", job_base, revision).splitlines()
        verify_paths(job["worktree"], changed, job["payload"].get("allowed_paths"))
        if changes_ci_entry_points(changed):
            store.update(job["id"], blocker="github_delivery_ci_change_requires_manual_review")
            continue
        prs = gh("list", "--head", branch, "--base", base, "--state", "all", "--limit", "2",
                 "--json", PR_FIELDS, parse=True)
        if len(prs) > 1:
            store.update(job["id"], blocker="github_delivery_ambiguous_pr")
            continue
        remote_base = f"refs/remotes/origin/{base}"
        if not prs:
            if (command(["git", "fetch", "origin", f"refs/heads/{base}:{remote_base}"], cwd=repo).returncode
                    or command(["git", "merge-base", "--is-ancestor", job_base, remote_base], cwd=repo).returncode):
                store.update(job["id"], blocker="github_delivery_base_not_published")
                continue
            if command(["git", "push", "origin", f"{revision}:refs/heads/{branch}"], cwd=repo).returncode:
                raise RuntimeError("github_delivery_push_failed")
            gh("create", "--base", base, "--head", branch, "--title", f"Factory: {task}",
               "--body", f"Closes {task}\n\n"
               f"Rewizja `{revision}` przeszła lokalne testy i niezależne review Software Factory.\n"
               f"Reviewer zweryfikował lokalny dowód realizacji ({len(images)} zrzutów, "
               f"SHA-256 zestawu: `{digest}`). Dowód jest dostępny lokalnie w historii zadania.")
            store.update(job["id"], blocker="github_delivery_waiting_for_checks")
            continue

        pr = prs[0]
        if (pr["isCrossRepository"] or pr["headRefName"] != branch or pr["baseRefName"] != base
                or pr["headRefOid"] != revision):
            store.update(job["id"], blocker="github_delivery_revision_mismatch")
            continue
        if meta.get("pr") != pr["url"]:
            bd(config, "update", task, "--set-metadata", "pr=" + pr["url"])
        if pr["state"] == "OPEN":
            if (pr["isDraft"] or pr["mergeStateStatus"] != "CLEAN"
                    or pr["reviewDecision"] in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}
                    or not checks_passed(pr["statusCheckRollup"]) or not reviews_clear(config, number=pr["number"])):
                store.update(job["id"], blocker="github_delivery_waiting_for_checks_or_review")
                continue
            if (command(["git", "fetch", "origin", f"refs/heads/{base}:{remote_base}"], cwd=repo).returncode
                    or command(["git", "merge-base", "--is-ancestor", job_base, remote_base], cwd=repo).returncode):
                store.update(job["id"], blocker="github_delivery_base_not_published")
                continue
            if git(repo, "rev-parse", remote_base) != job_base:
                store.update(job["id"], blocker="github_delivery_base_advanced")
                continue
            if not merge_protection_verified(config, repository, base):
                store.update(job["id"], blocker="github_delivery_branch_protection_required")
                continue
            if screenshot_digest(screenshots(evidence_root)) != digest:
                store.update(job["id"], blocker="github_delivery_review_evidence_missing")
                continue
            gh("merge", str(pr["number"]), "--merge", "--match-head-commit", revision)
            store.update(job["id"], blocker="github_delivery_verifying_merge")
            continue
        if pr["state"] != "MERGED":
            store.update(job["id"], blocker="github_delivery_pr_closed")
            continue
        merge = (pr["mergeCommit"] or {}).get("oid", "")
        if (not checks_passed(pr["statusCheckRollup"]) or not SHA.fullmatch(merge) or command(
                ["git", "fetch", "origin", f"refs/heads/{base}:{remote_base}"], cwd=repo).returncode
                or command(["git", "merge-base", "--is-ancestor", merge, remote_base], cwd=repo).returncode
                or command(["git", "merge-base", "--is-ancestor", revision, merge], cwd=repo).returncode):
            store.update(job["id"], blocker="github_delivery_merge_unverified")
            continue
        payload = dict(job["payload"], github_merge=merge, github_pr=pr["number"])
        store.update(job["id"], stage="integrated", blocker="", payload=payload)
        store.event(job["id"], "integrated", "github_merge_verified")
