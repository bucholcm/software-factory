"""Verify manual PR delivery without rewriting the originating job."""
from __future__ import annotations

import json
import re
import subprocess
import time

from .config import command
from .worker import group_exists, process_identity, process_matches


TERMINAL_STAGES = frozenset({"blocked", "failed", "ready"})


def worker_status(job):
    pid = job.get("pid")
    identity = job.get("process_identity", "")
    live = bool(pid and process_matches(pid, identity))
    group_live = bool(not live and pid and job.get("attempt_dir") and identity
                      and process_identity(pid) is None and group_exists(pid))
    return live, group_live


def verified_deliveries(config, jobs):
    """Return verified commit and PR per eligible job. Missing proof keeps the job visible."""
    delivery = config.get("github_delivery") or {}
    repository = delivery.get("repository")
    if not config.get("tracker_enabled") or not repository:
        return {}
    eligible = {job["task_id"]: job for job in jobs
                if job["stage"] in TERMINAL_STAGES and not any(worker_status(job))}
    if not eligible:
        return {}

    deadline = time.monotonic() + 2.0

    def read(argv):
        return command(argv, cwd=config["repo"], timeout=max(0.01, deadline - time.monotonic()))

    try:
        result = read([config.get("bd_executable", "bd"), "list", "--json", "--status=closed",
                       "--has-metadata-key=delivery_commit", "--limit=0", "--id=" + ",".join(eligible)])
        issues = json.loads(result.stdout) if result.returncode == 0 else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    if not isinstance(issues, list):
        return {}

    verified = {}
    for issue in issues:
        if time.monotonic() >= deadline:
            break
        if not isinstance(issue, dict):
            continue
        task_id = issue.get("id")
        job = eligible.get(task_id)
        metadata = issue.get("metadata") or {}
        if (job is None or issue.get("status") != "closed" or not isinstance(metadata, dict)
                or metadata.get("factory_project") != config["state_dir"]
                or metadata.get("factory_job_id") != job["id"]):
            continue
        revision, pr = metadata.get("delivery_commit"), metadata.get("pr")
        if (not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision)
                or not isinstance(pr, str)
                or not re.fullmatch(r"https://github\.com/" + re.escape(repository) + r"/pull/[1-9][0-9]*", pr)):
            continue
        try:
            ancestor = read(["git", "merge-base", "--is-ancestor", revision, config.get("base_branch", "main")])
            if ancestor.returncode:
                continue
            message = read(["git", "show", "-s", "--format=%B", revision])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
        token = r"(?<![\w.-])" + re.escape(task_id) + r"(?![\w.-])"
        if message.returncode == 0 and re.search(token, message.stdout):
            verified[job["id"]] = {"revision": revision, "pr": pr}
    return verified
