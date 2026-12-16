"""Compact, read-only presentation of factory status for a terminal pane.

Run from the product checkout: python -m scripts.status_panel --config CONFIG.
The status API inspects the supervisor and its execution journal; this view
does not submit tasks or display requirements, agent output or application data.
"""
import argparse
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import sys
import time
import select
import termios
import tty

from factory.cli import status
from factory.config import load
from factory.progress import summary


def duration(seconds):
    if seconds is None:
        return "unknown"
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}h {minutes:02d}m {seconds:02d}s" if hours else f"{minutes:02d}m {seconds:02d}s"


def usage_lines(usage):
    if not usage:
        return ['  Tokens: not collected']
    coverage = usage.get('coverage', 'not_recorded')
    count = usage.get('total_tokens')
    if count is None:
        count = usage.get('known_total_tokens')
    tokens = f'{count:,}' if count is not None else 'unavailable'
    estimate = usage.get('estimated_cost', {})
    amounts = []
    for row in estimate.get('currencies', []):
        value = row.get('amount', row.get('known_amount'))
        if value is not None:
            amounts.append(f"{format(Decimal(value), '.4g')} {row['currency']}")
    cost = ' + '.join(amounts) if amounts else 'unknown'
    assumed = '; assumed model' if estimate.get('assumed_models') else ''
    lines = [f"  Tokens: {tokens} ({coverage}) | Est: {cost} ({estimate.get('status', 'unpriced')}{assumed})"]
    models = usage.get('models', [])
    if models:
        reported = [item['reported_session_model'] for item in models if item.get('reported_session_model')]
        requested = [item['requested_model'] for item in models if item.get('requested_model')]
        if reported:
            name = ', '.join(sorted({item['provider'] + '/' + item['model'] for item in reported}))
            lines += ['  Session model: ' + name[:44] + ('…' if len(name) > 44 else '') + ' (runtime selection)']
        else:
            lines += ['  Observed model: unavailable' + (' | Requested: ' + ', '.join(sorted(set(requested)))[:30] if requested else '')]
    runtime = usage.get('runtime_reported_cost')
    if runtime:
        value = runtime.get('amount', runtime.get('known_amount'))
        lines += [f"  Runtime cost: {format(Decimal(value), '.4g')} {runtime['currency']} ({runtime['coverage']}; not invoice)"]
    return lines


def combine(projects):
    """Merge read-only views; one active repair must remain visible next to a blocked project."""
    if len(projects) == 1:
        name, snapshot = projects[0]
        return snapshot, name
    jobs, services = [], []
    for name, snapshot in projects:
        jobs.extend({**job, "project": name} for job in snapshot.get("jobs", []))
        services.append({"name": name, "status": snapshot.get("status", "unknown"),
                         "ready": snapshot.get("ready") is True})
    healthy = all(s["status"] == "running" and s["ready"] for s in services)
    heartbeats = [snapshot.get("updated_at") for _, snapshot in projects]
    value = {"status": "running" if healthy else "degraded", "ready": healthy,
             "phase": f"monitoring {len(projects)} services", "jobs": jobs,
             "activity": summary(jobs), "projects": services,
             "quota": {f"{name}/{provider}": quota for name, snapshot in projects
                       for provider, quota in snapshot.get("quota", {}).items()}}
    if all(type(t) in {int, float} for t in heartbeats):
        value["updated_at"] = min(heartbeats)
    return value, " + ".join(name for name, _ in projects)


def render(snapshot, project, *, color=False, now=None, show_all=False):
    now = time.time() if now is None else now
    def tint(text, code):
        return f"\033[{code}m{text}\033[0m" if color else text

    lines = [tint("LOCAL SOFTWARE FACTORY", "1;36"), project, "─" * 64]
    healthy = snapshot.get("status") == "running" and snapshot.get("ready") is True
    health = "● RUNNING / READY" if healthy else f"● {snapshot.get('status', 'unknown').upper()}"
    lines += [tint(health, "1;32" if healthy else "1;33"), ""]
    activity = snapshot.get("activity", {})
    state = activity.get("state", "unknown")
    marker = "|/-\\"[int(now) % 4]
    labels = {"working": f"{marker} WORK IN PROGRESS · {activity.get('working', 0)} live worker(s)",
              "waiting": "WAITING / RECONCILING", "stalled": "ACTION NEEDED · blocked or failed work",
              "ready": "DELIVERY READY · reviewed branch", "idle": "IDLE · no work running"}
    lines += [tint(labels.get(state, "Activity unavailable"), "1;36" if state == "working" else "1;33"), ""]
    task_policy = snapshot.get("task_policy", "documentation_only")
    integration = snapshot.get("integration_policy", "documentation_only")
    mode = ("SOURCE INTEGRATE" if integration == "reviewed_code" else "SOURCE REVIEW") if task_policy == "source" else "DOCUMENTATION"
    if snapshot.get("projects"):
        mode = "PER SERVICE"
        lines += [f"Service      {s['name']}: {s['status']} / {'ready' if s['ready'] else 'not ready'}" for s in snapshot["projects"]]
    lines += [f"Mode         {mode}",
              f"Coordinator  {snapshot.get('phase', 'unknown')}",
              f"Workers      {sum(bool(job.get('progress', {}).get('worker_alive') or job.get('progress', {}).get('owned_group_alive')) for job in snapshot.get('jobs', []))} verified live" if activity else f"Workers      {snapshot.get('active', 0)} reported",
              "Activation   explicit release command", ""]
    updated = snapshot.get("updated_at")
    if isinstance(updated, (int, float)):
        lines += [f"Heartbeat    {max(0, int(now - updated))}s ago", ""]
    for provider, quota in snapshot.get("quota", {}).items():
        windows = [f"{name} {meter['used_percent']:g}%" for name, meter in quota["windows"].items()]
        details = ", ".join(windows) if windows else "meter unavailable"
        lines += [f"Limit        {provider} · {details}"]
    all_jobs = snapshot.get("jobs", [])
    jobs = all_jobs if show_all else [job for job in all_jobs
        if job.get("progress", {}).get("activity") != "completed"
        or job.get("progress", {}).get("worker_alive")
        or job.get("progress", {}).get("owned_group_alive")]
    limit = len(jobs) if show_all else 4
    lines += [tint(f"JOBS ({min(len(jobs), limit)}/{len(jobs)} shown; {len(all_jobs) - len(jobs)} completed hidden)", "1;37")]
    if not jobs:
        lines += ["No current jobs. Press a to show history." if all_jobs else "No jobs submitted. Ready for a project ticket."]
    def priority(job):
        activity = job.get("progress", {}).get("activity", "")
        return (0 if activity.startswith(("working", "orphaned_worker")) else 1 if activity in {"queued", "retry_wait", "quota_wait", "reconciling", "supervisor_unavailable"}
                else 2 if activity.startswith(("blocked", "failed")) else 3 if activity == "ready_for_delivery" else 4)
    for job in sorted(reversed(jobs), key=priority)[:limit]:
        progress = job.get("progress", {})
        gate_states = {item["name"]: item["state"] for item in progress.get("milestones", [])}
        tests_label = "passed" if gate_states.get("tests") == "passed" else "pending"
        review_label = "approved" if gate_states.get("review") == "passed" else "pending"
        if review_label != "approved" and job.get("review_result"):
            if job.get("reviewed_revision") != job.get("revision"):
                review_label = "stale"
            elif job["review_result"] == "changes_requested":
                review_label = "changes requested"
        delivery = job.get("external_delivery")
        stage = "delivered" if delivery else job["stage"]
        lines += [f"{job['task_id']}  ·  {stage}",
                  f"  {job.get('project', project)} · {progress.get('activity', 'activity unknown')} · {job.get('runtime', 'unknown')} · attempt {job.get('attempt', 0)}",
                  f"  Attempt: {duration(progress.get('attempt_elapsed_seconds'))} | Total incl. waits: {duration(progress.get('elapsed_seconds'))}",
                  f"  Tests: {tests_label}  |  Review: {review_label}"]
        milestones = progress.get("milestones", [])
        if milestones:
            marks = {"passed": "✓", "current": "▶", "pending": "·"}
            trail = " → ".join(marks[item["state"]] + " " + item["name"] for item in milestones)
            lines += [f"  [{progress['verified_steps']}/{progress['total_steps']} verified] {trail}",
                      f"  Fix cycles: {progress.get('fix_cycles', 0)} | Attempts started: {progress.get('attempts_started', 0)}"]
        if progress.get("retry_in_seconds") is not None:
            label = "Quota reset in" if progress.get("activity") == "quota_wait" else "Retry in"
            lines += [f"  {label}: {duration(progress['retry_in_seconds'])}"]
        if job.get("review_evidence_digest"):
            lines += [f"  Verified evidence: jobs/{job['id']}/evidence/{job['reviewed_revision']}/"]
        lines += usage_lines(job.get('usage')) + ['']
        if delivery:
            lines += [f"  Delivered via PR {delivery['pr']} · {delivery['revision'][:12]}"]
        elif job.get("blocker") and progress.get("activity") not in {"completed", "quota_wait"}:
            lines.append(tint("  Blocker: " + job["blocker"], "33"))
            failure_kind = job.get("diagnostic", {}).get("failure_kind")
            if failure_kind:
                lines.append("  Agent report: " + failure_kind.replace("_", " "))
            lines.append("")
        if progress.get("activity", "").startswith("orphaned_worker"):
            lines += [tint("  Wrapper is gone; its owned process group is still alive.", "33")]
        if progress.get("activity", "").endswith("supervisor_unavailable") and (progress.get("worker_alive") or progress.get("owned_group_alive")):
            lines += [tint("  Worker is alive; supervisor heartbeat is unavailable.", "33")]
    lines += ["", tint("PIPELINE", "1;37"),
              "Implement → Test → Review → Fix → Checkpoint → Integrate",
              "", "─" * 64,
              "Codex       $factory TICKET  /  $factory status",
              "OpenCode    /factory TICKET  /  /factory status", "",
              datetime.fromtimestamp(now).strftime("%H:%M:%S") + "  ·  [r] refresh  [a] show all/fewer  [q] quit"]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, action="append", help="Repeat to monitor related project/repair services together")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--plain", action="store_true")
    parser.add_argument("--interval", type=float, default=5)
    args = parser.parse_args()
    if args.interval < 1:
        parser.error("--interval must be at least 1 second")
    interactive = sys.stdin.isatty() and sys.stdout.isatty() and not args.once
    original = termios.tcgetattr(sys.stdin) if interactive else None
    show_all = False
    next_refresh = 0
    try:
        if interactive:
            tty.setcbreak(sys.stdin.fileno())
        while True:
            if time.monotonic() >= next_refresh:
                projects = []
                for path in dict.fromkeys(args.config):
                    config = load(path)
                    name = config.get("role") or Path(config["repo"]).name
                    projects.append((name, status(config)))
                snapshot, name = combine(projects)
                next_refresh = time.monotonic() + args.interval
            color = sys.stdout.isatty() and not args.plain
            if sys.stdout.isatty() and not args.once:
                print("\033[2J\033[H", end="")
            print(render(snapshot, name, color=color, show_all=show_all), flush=True)
            if args.once:
                break
            if interactive:
                ready, _, _ = select.select([sys.stdin], [], [], min(1, max(0, next_refresh - time.monotonic())))
                if ready:
                    key = sys.stdin.read(1).lower()
                    if key == "q":
                        break
                    if key == "a":
                        show_all = not show_all
                    if key == "r":
                        next_refresh = 0
            else:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        if original is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, original)


if __name__ == "__main__":
    main()
