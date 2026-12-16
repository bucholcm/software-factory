"""Durable project feedback. Only codes, counters and revisions leave a job.

Incidents create repair work, never mutate running factory code or auto-approve
a fix. The normal exact-revision tests/review/checkpoint boundary still applies.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time

from .config import write_json
from .worker import sanitize_result


def observe(store, job, result, *, verified_delivery=False):
    result = sanitize_result(result)
    if result["status"] == "completed":
        # Recovery is evidence about this job/stage, not proof of a general fix.
        with store.connect() as db:
            now = time.time()
            db.execute("UPDATE reliability_affected_jobs SET recovered_at=? WHERE job_id=? AND (stage=? OR ?) AND recovered_at IS NULL",
                       (now, job["id"], job["stage"], verified_delivery))
            db.execute("""UPDATE reliability_incidents SET recovered_at=?
                WHERE signature IN (SELECT signature FROM reliability_affected_jobs WHERE job_id=? AND (stage=? OR ?))
                AND NOT EXISTS (SELECT 1 FROM reliability_affected_jobs AS affected
                    WHERE affected.signature=reliability_incidents.signature AND affected.recovered_at IS NULL)""",
                       (now, job["id"], job["stage"], verified_delivery))
        return
    if result.get("blocker") == "product_decision_required":
        return
    diagnostic = result.get("diagnostic", {})
    key = hashlib.sha256(json.dumps([job["stage"], result["blocker"], diagnostic], sort_keys=True).encode()).hexdigest()
    now = time.time()
    with store.connect() as db:
        inserted = db.execute("INSERT OR IGNORE INTO reliability_observations(job_id,attempt_dir) VALUES(?,?)",
                              (job["id"], job.get("attempt_dir", ""))).rowcount
        if not inserted:
            return
        db.execute("""INSERT INTO reliability_affected_jobs(signature,job_id,stage) VALUES(?,?,?)
            ON CONFLICT(signature,job_id) DO UPDATE SET recovered_at=NULL""", (key, job["id"], job["stage"]))
        db.execute("""INSERT INTO reliability_incidents
            (signature,stage,blocker,diagnostic,occurrences,first_seen,last_seen,last_job_id,revision)
            VALUES(?,?,?,?,1,?,?,?,?) ON CONFLICT(signature) DO UPDATE SET
            occurrences=occurrences+1,last_seen=excluded.last_seen,recovered_at=NULL,
            last_job_id=excluded.last_job_id,revision=excluded.revision""",
            (key, job["stage"], result["blocker"], json.dumps(diagnostic, sort_keys=True), now, now, job["id"], job.get("revision", "")))


def report(config):
    sources = [config["state_dir"], *config.get("reliability_sources", [])]
    incidents, unavailable = [], 0
    for source in sorted(set(str(Path(s).expanduser().resolve()) for s in sources)):
        path = Path(source) / "execution.sqlite3"
        try:
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("SELECT signature,stage,blocker,diagnostic,occurrences,first_seen,last_seen,recovered_at,revision FROM reliability_incidents").fetchall()
            valid = []
            for row in rows:
                item = dict(row)
                item["diagnostic"] = sanitize_result({"status": "failed", "blocker": item["blocker"],
                                                      "diagnostic": json.loads(item["diagnostic"])}).get("diagnostic", {})
                # Source databases are inputs; reject any unrecognized free text.
                if (item["stage"] not in {"implementing", "fixing", "testing", "reviewing"}
                        or not re.fullmatch(r"[a-z_]{1,64}", item["blocker"])
                        or not re.fullmatch(r"[0-9a-f]{64}", item["signature"])
                        or (item["revision"] and not re.fullmatch(r"[0-9a-f]{40}", item["revision"]))):
                    raise ValueError("invalid_reliability_record")
                if type(item["occurrences"]) is not int or not 1 <= item["occurrences"] <= 2**53:
                    raise ValueError("invalid_reliability_count")
                for field in ("first_seen", "last_seen", "recovered_at"):
                    value = item[field]
                    if field == "recovered_at" and value is None:
                        continue
                    if type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= 1e12:
                        raise ValueError("invalid_reliability_timestamp")
                item["project_key"] = hashlib.sha256(source.encode()).hexdigest()[:16]
                valid.append(item)
            incidents.extend(valid)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            unavailable += 1
    return {"incidents": incidents, "unavailable_sources": unavailable}


INCIDENT_LABEL = "factory-reliability"
INCIDENT_KEY = "factory_reliability_key"
TRACKER_SCAN_LIMIT = 1001


def _tracker_issue_key(issue):
    if (not isinstance(issue, dict) or not isinstance(issue.get("id"), str)
            or not issue["id"] or not isinstance(issue.get("status"), str)):
        raise ValueError("invalid_reliability_tracker_issue")
    metadata = issue.get("metadata")
    if metadata is None:
        return None
    if not isinstance(metadata, dict):
        raise ValueError("invalid_reliability_tracker_issue")
    return metadata.get(INCIDENT_KEY)


def _duplicate_issue(issue):
    return any(dependency.get("type", dependency.get("dependency_type")) == "duplicates"
               for dependency in issue.get("dependencies") or [])


def _tracker_incidents(config, bd):
    rows = bd(config, "list", "--all", "--has-metadata-key=" + INCIDENT_KEY,
              f"--limit={TRACKER_SCAN_LIMIT}", json_result=True)
    if not isinstance(rows, list) or len(rows) >= TRACKER_SCAN_LIMIT:
        raise RuntimeError("reliability_tracker_scan_incomplete")
    by_key = {}
    seen_ids = set()
    for issue in rows:
        key = _tracker_issue_key(issue)
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key) or issue["id"] in seen_ids:
            raise ValueError("invalid_reliability_tracker_issue")
        seen_ids.add(issue["id"])
        by_key.setdefault(key, []).append(issue)
    return by_key


def _saved_summary(issue):
    summary = issue["metadata"].get("factory_reliability")
    if isinstance(summary, str):
        try:
            summary = json.loads(summary)
        except ValueError:
            return None
    return summary if isinstance(summary, dict) else None


def _indexed_tracker_issue(config, bd, key, task_id):
    if not isinstance(task_id, str) or not task_id:
        return None
    try:
        rows = bd(config, "show", "--id=" + task_id, json_result=True)
    except RuntimeError:
        # A stale ID and an unavailable tracker can both make show fail. An
        # exact metadata scan can still find the issue. It must succeed first.
        return None
    if not isinstance(rows, list) or len(rows) > 1:
        raise ValueError("invalid_reliability_tracker_issue")
    if rows:
        issue = rows[0]
        if _tracker_issue_key(issue) == key and issue["id"] == task_id and not _duplicate_issue(issue):
            return issue
    return None


def sync(config, bd):
    target = config.get("reliability_tracker_repo")
    if not target:
        return {"status": "local_only", **report(config)}
    directory = Path(config["state_dir"]) / "reliability"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A CLI invocation and the supervisor may export concurrently.
    from .config import git
    tracker_repo = str(Path(target).resolve())
    common = Path(git(tracker_repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    with (common / "factory-reliability-sync.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        report_value = report(config)
        index_path = directory / "beads-index.json"
        try:
            index = json.loads(index_path.read_text())
        except (OSError, ValueError):
            index = {}
        if not isinstance(index, dict):
            index = {}
        target_config = {**config, "repo": tracker_repo}
        exported, unresolved = 0, 0
        groups = {}
        for item in report_value["incidents"]:
            groups.setdefault(item["signature"], []).append(item)
        tracker_incidents = _tracker_incidents(target_config, bd) if groups else {}
        for key, items in sorted(groups.items()):
            summary = {"stage": items[0]["stage"], "blocker": items[0]["blocker"],
                       "diagnostic": items[0]["diagnostic"],
                       "occurrences": sum(i["occurrences"] for i in items),
                       "projects": len(items), "last_seen": max(i["last_seen"] for i in items),
                       "currently_recovered": all(i["recovered_at"] is not None for i in items)}
            fingerprint = hashlib.sha256(json.dumps(summary, sort_keys=True).encode()).hexdigest()
            previous = index.get(key)
            if not isinstance(previous, dict):
                previous = {}
            known_issues = tracker_incidents.get(key, [])
            issue = min((item for item in known_issues if not _duplicate_issue(item)),
                        key=lambda item: (item["status"] == "closed", item.get("created_at") or "", item["id"]),
                        default=None)
            if issue is None and known_issues:
                unresolved += 1
                continue
            task_id = previous.get("task_id")
            cached_here = previous.get("tracker_repo") in (None, tracker_repo)
            if (issue is not None and task_id == issue["id"]
                    and previous.get("tracker_repo") == tracker_repo
                    and previous.get("fingerprint") == fingerprint
                    and _saved_summary(issue) == summary):
                continue
            if issue is not None:
                if cached_here:
                    issue = _indexed_tracker_issue(target_config, bd, key, task_id) or issue
                task_id = issue["id"]
                # Every record with this incident key is evidence of the same
                # occurrence, even if Beads has remapped its duplicate twice.
                last_exports = [
                    value["last_seen"] for prior in [issue, *known_issues]
                    if (value := _saved_summary(prior)) is not None
                    and type(value.get("last_seen")) in (float, int)
                    and math.isfinite(value["last_seen"])
                ]
                if last_exports:
                    recurred = summary["last_seen"] > max(last_exports)
                else:
                    recurred = not (cached_here and task_id == previous.get("task_id")
                                    and previous.get("fingerprint") == fingerprint)
                if issue["status"] == "closed" and recurred and not summary["currently_recovered"]:
                    bd(target_config, "update", task_id, "--status=open")
            else:
                issue = bd(target_config, "create", "--type=bug", "--priority=1",
                           "--title=Factory reliability: " + summary["blocker"],
                           "--description=Repair the factory mechanism behind this sanitized runtime incident. "
                           "Reproduce in a disposable project, add a regression test, run full factory checks and independent exact-revision review. "
                           "Validate a candidate runtime against the affected project before controlled rollout. "
                           "Do not change application requirements, weaken gates or edit a running runtime. Reliability key: " + key,
                           "--labels=" + INCIDENT_LABEL,
                           "--metadata=" + json.dumps({INCIDENT_KEY: key}), json_result=True)
                task_id = issue["id"]
            bd(target_config, "update", task_id, "--set-metadata", "factory_reliability=" + json.dumps(summary, sort_keys=True))
            index[key] = {"task_id": task_id, "fingerprint": fingerprint, "tracker_repo": tracker_repo}
            write_json(index_path, index)
            exported += 1
    return {"status": "partially_synced" if unresolved else "synced", "updated": exported,
            "unresolved_canonical_issues": unresolved, "unavailable_sources": report_value["unavailable_sources"]}


def retire_repair(config_path, source_config_path, job_id, *, superseded_by=None):
    """Release a stopped repair slot referenced by an application config."""
    from .config import command, git, load
    from .store import Store
    from .worker import group_exists, process_matches

    config, source = load(config_path), load(source_config_path)
    target_config = source.get("reliability_repair_config")
    repair_repo = source.get("reliability_factory_repo")
    if (not target_config or Path(target_config).resolve() != Path(config_path).resolve()
            or not repair_repo or source["state_dir"] == config["state_dir"]):
        raise ValueError("repair_project_binding_missing")
    common = lambda repo: git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common(repair_repo) != common(config["repo"]) or common(source["repo"]) == common(config["repo"]):
        raise ValueError("repair_project_binding_missing")
    if (config.get("role") != "factory-repair" or config.get("task_policy") != "source"
            or config.get("integration_policy") != "disabled" or config.get("tracker_enabled")
            or config.get("github_delivery")):
        raise ValueError("factory_repair_service_required")
    store = Store(config["state_dir"])
    with ((store.state_dir / "reliability-dispatch.lock").open("a+") as dispatch_lock,
          (store.state_dir / "github-delivery.lock").open("a+") as delivery_lock):
        fcntl.flock(dispatch_lock, fcntl.LOCK_EX)
        fcntl.flock(delivery_lock, fcntl.LOCK_EX)
        job = store.get(job_id)
        if not job or job["stage"] not in {"ready", "blocked", "failed", "retired"}:
            raise ValueError("repair_job_not_stopped")
        worktree = Path(job["worktree"]).resolve()
        if (worktree.parent != store.state_dir / "worktrees" or not job["branch"].startswith("factory/")
                or common(worktree) != common(config["repo"])):
            raise ValueError("repair_job_origin_mismatch")
        if job["stage"] == "retired":
            if job["outcome"].get("repair_retirement", {}).get("superseded_by") != superseded_by:
                raise ValueError("repair_retirement_already_recorded")
            return job
        if job["pid"] and (process_matches(job["pid"], job["process_identity"]) or group_exists(job["pid"])):
            raise ValueError("repair_worker_still_running")
        if superseded_by is None:
            if job["stage"] == "ready":
                raise ValueError("ready_repair_requires_superseding_revision")
        else:
            base = job["payload"].get("base_revision", "")
            if (not re.fullmatch(r"[a-f0-9]{40}", superseded_by)
                    or not re.fullmatch(r"[a-f0-9]{40}", base) or superseded_by == base
                    or command(["git", "cat-file", "-t", superseded_by],
                               cwd=config["repo"]).stdout.strip() != "commit"
                    or command(["git", "merge-base", "--is-ancestor", base, superseded_by],
                               cwd=config["repo"]).returncode
                    or command(["git", "merge-base", "--is-ancestor", superseded_by, config["base_branch"]],
                               cwd=config["repo"]).returncode):
                raise ValueError("superseding_revision_not_on_repair_base")
        origin = job["payload"].get("origin")
        candidates = report(source)["incidents"]
        if origin is not None:
            owned = any(origin == {"incident_signature": item["signature"], "project_key": item["project_key"]}
                        and job["task_id"] == "factory-reliability-" + item["signature"][:24]
                        for item in candidates)
        elif job["stage"] == "ready" and superseded_by:
            # Older manually enqueued repair jobs lack origin metadata.
            # Accept a reviewed one only if the replacement history names it.
            task = re.escape(job["task_id"])
            reviewed = (job["tests_passed"] and job["review_result"] == "approved"
                        and job["reviewed_revision"] == job["revision"] and job["revision"])
            message = git(config["repo"], "show", "-s", "--format=%B", superseded_by)
            owned = False
            if reviewed and re.search(rf"(?<![\w.-]){task}(?![\w.-])", message):
                reviewed_paths = command(
                    ["git", "diff", "--name-only", "-z", base, job["revision"]], cwd=config["repo"], text=False
                )
                delivered_paths = command(
                    ["git", "diff-tree", "--no-commit-id", "--name-only", "-z", "-r", superseded_by],
                    cwd=config["repo"], text=False
                )
                if reviewed_paths.returncode or delivered_paths.returncode:
                    raise RuntimeError("git_operation_failed")
                reviewed = set(reviewed_paths.stdout.split(b"\0")) - {b""}
                delivered = set(delivered_paths.stdout.split(b"\0")) - {b""}
                owned = bool(reviewed) and reviewed <= delivered
        else:
            project_key = hashlib.sha256(source["state_dir"].encode()).hexdigest()[:16]
            owned = any(item["project_key"] == project_key
                        and job["task_id"] == "factory-reliability-" + item["signature"][:24]
                        for item in candidates)
        if not owned:
            raise ValueError("repair_job_origin_mismatch")
        outcome = {**job["outcome"], "repair_retirement": {
            "prior_stage": job["stage"], "superseded_by": superseded_by,
        }}
        return store.update(job_id, expected_updated_at=job["updated_at"], stage="retired", outcome=outcome)


def dispatch(config):
    """Send bounded repair work to a separate, explicitly configured factory.

    Its checkout, execution state and supervisor are separate from application
    projects. Source integration is disabled: delivery ends at exact-SHA review.
    """
    path = config.get("reliability_repair_config")
    if not path:
        return {"status": "repair_dispatch_unconfigured"}
    from .config import load
    from .cli import enqueue, status
    from .store import Store
    target = load(path)
    if (target.get("role") != "factory-repair" or target.get("task_policy") != "source"
            or target.get("integration_policy") != "disabled"
            or Path(target["state_dir"]).resolve() == Path(config["state_dir"]).resolve()
            or target.get("max_active_jobs", 1) != 1):
        raise ValueError("unsafe_reliability_repair_configuration")
    from .config import git
    factory_repo = config.get("reliability_factory_repo")
    if not factory_repo or not Path(factory_repo).is_absolute():
        raise ValueError("reliability_factory_repository_required")
    common = lambda repo: Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    if common(target["repo"]) != common(factory_repo) or common(target["repo"]) == common(config["repo"]):
        raise ValueError("repair_requires_separate_factory_repository")
    allowed = target.get("reliability_repair_paths")
    if not isinstance(allowed, list) or not allowed:
        raise ValueError("reliability_repair_scope_required")
    from .scope import scopes_valid
    if not scopes_valid(allowed):
        raise ValueError("invalid_reliability_repair_scope")
    health = status(target)
    if health.get("status") != "running" or health.get("ready") is not True:
        return {"status": "repair_supervisor_not_ready"}
    store = Store(target["state_dir"])
    with (store.state_dir / "reliability-dispatch.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Ready branches still reserve their scope until a human resolves them.
        if any(j["stage"] not in {"integrated", "retired"} for j in store.jobs()):
            return {"status": "repair_capacity_reserved"}
        for item in sorted(report(config)["incidents"], key=lambda x: x["last_seen"]):
            if item["recovered_at"] is not None:
                continue
            task_id = "factory-reliability-" + item["signature"][:24]
            if any(j["task_id"] == task_id for j in store.jobs()):
                continue  # No blind resume or duplicate models for the same incident.
            # Ordinary failing project tests are not themselves proof of a
            # factory defect. Escalate their repeated failure, not each red test.
            if item["blocker"] in {"quality_gate_failed", "security_gate_failed", "agent_reported_failure"} and item["occurrences"] < 3:
                continue
            evidence = {k: item[k] for k in ("stage", "blocker", "diagnostic", "occurrences", "signature")}
            job = enqueue(target, task_id,
                          "Improve software-factory reliability for this sanitized project incident: " + json.dumps(evidence, sort_keys=True) +
                          ". Inspect the factory mechanism first; reproduce with synthetic data. "
                          "If the cause is only a missing project dependency, improve preflight/bootstrap and safe recovery; "
                          "do not fabricate an application code defect. Do not modify any live service, installation, "
                          "private project configuration or application state. Do not suppress failing checks.",
                          acceptance="A synthetic regression reproduces the incident and passes with the fix. "
                          "Full factory checks and independent exact-revision review pass. "
                          "Deliver a reviewed branch; installation remains a separate controlled rollout.",
                          allowed_paths=allowed,
                          origin={'incident_signature': item['signature'], 'project_key': item['project_key']})
            return {"status": "repair_dispatched", "job_id": job["id"], "task_id": task_id}
    return {"status": "no_new_repair_work"}
