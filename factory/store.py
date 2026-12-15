"""Private, durable execution records; project tasks remain in their tracker."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time
import uuid
from contextlib import contextmanager


STAGES = frozenset({"implementing", "testing", "reviewing", "fixing", "ready", "blocked", "failed", "integrated", "retired"})
FIELDS = frozenset({"stage", "resume_stage", "attempt", "fix_count", "next_run", "pid", "process_identity", "runtime_session_id", "branch", "worktree", "revision", "reviewed_revision", "review_result", "tests_passed", "blocker", "attempt_dir", "started_at", "updated_at", "outcome", "payload"})


class Store:
    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.state_dir, 0o700)
        self.path = self.state_dir / "execution.sqlite3"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, task_id TEXT UNIQUE NOT NULL,
                    runtime TEXT NOT NULL, stage TEXT NOT NULL,
                    resume_stage TEXT NOT NULL DEFAULT '',
                    attempt INTEGER NOT NULL DEFAULT 0,
                    fix_count INTEGER NOT NULL DEFAULT 0,
                    next_run REAL NOT NULL DEFAULT 0,
                    pid INTEGER, process_identity TEXT NOT NULL DEFAULT '',
                    runtime_session_id TEXT NOT NULL DEFAULT '',
                    branch TEXT NOT NULL, worktree TEXT NOT NULL,
                    revision TEXT NOT NULL DEFAULT '',
                    reviewed_revision TEXT NOT NULL DEFAULT '',
                    review_result TEXT NOT NULL DEFAULT '',
                    tests_passed INTEGER NOT NULL DEFAULT 0,
                    blocker TEXT NOT NULL DEFAULT '',
                    attempt_dir TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    outcome TEXT NOT NULL DEFAULT '{}',
                    payload TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL, stage TEXT NOT NULL,
                    code TEXT NOT NULL, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS quota_cooldowns (
                    provider TEXT PRIMARY KEY,
                    resets_at REAL NOT NULL,
                    authoritative INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS reliability_incidents (
                    signature TEXT PRIMARY KEY, stage TEXT NOT NULL,
                    blocker TEXT NOT NULL, diagnostic TEXT NOT NULL,
                    occurrences INTEGER NOT NULL DEFAULT 0,
                    first_seen REAL NOT NULL, last_seen REAL NOT NULL,
                    recovered_at REAL, last_job_id TEXT NOT NULL,
                    revision TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reliability_observations (
                    job_id TEXT NOT NULL, attempt_dir TEXT NOT NULL,
                    PRIMARY KEY(job_id, attempt_dir)
                );
                CREATE TABLE IF NOT EXISTS reliability_affected_jobs (
                    signature TEXT NOT NULL, job_id TEXT NOT NULL,
                    stage TEXT NOT NULL, recovered_at REAL,
                    PRIMARY KEY(signature, job_id)
                );
            """)
            if not any(row["name"] == "authoritative" for row in db.execute("PRAGMA table_info(quota_cooldowns)")):
                db.execute("BEGIN IMMEDIATE")
                if not any(row["name"] == "authoritative" for row in db.execute("PRAGMA table_info(quota_cooldowns)")):
                    db.execute("ALTER TABLE quota_cooldowns ADD COLUMN authoritative INTEGER NOT NULL DEFAULT 0")
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _job(row):
        if row is None:
            return None
        value = dict(row)
        value["tests_passed"] = bool(value["tests_passed"])
        value["outcome"] = json.loads(value["outcome"])
        value["payload"] = json.loads(value["payload"])
        return value

    def enqueue(self, task_id: str, worktree: str | Path, branch: str, runtime: str = "codex", payload: dict | None = None) -> dict:
        if not task_id or len(task_id) > 160 or runtime not in {"codex", "opencode", "fake"}:
            raise ValueError("invalid_job")
        if payload is not None and not isinstance(payload, dict):
            raise ValueError("invalid_job_payload")
        payload_json = json.dumps(payload or {}, sort_keys=True)
        if len(payload_json) > 100000:
            raise ValueError("job_payload_too_large")
        now = time.time()
        with self.connect() as db:
            db.execute("""INSERT OR IGNORE INTO jobs
                (id,task_id,runtime,stage,branch,worktree,created_at,updated_at,payload)
                VALUES(?,?,?,'implementing',?,?,?,?,?)""",
                (uuid.uuid4().hex, task_id, runtime, branch, str(Path(worktree).resolve()), now, now, payload_json))
            row = db.execute("SELECT * FROM jobs WHERE task_id=?", (task_id,)).fetchone()
        return self._job(row)

    def get(self, job_id: str) -> dict | None:
        with self.connect() as db:
            return self._job(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def jobs(self) -> list[dict]:
        with self.connect() as db:
            return [self._job(row) for row in db.execute("SELECT * FROM jobs ORDER BY created_at,id")]

    def update(self, job_id: str, *, expected_updated_at=None, **fields) -> dict:
        if not fields or set(fields) - FIELDS:
            raise ValueError("invalid_job_fields")
        if "stage" in fields and fields["stage"] not in STAGES:
            raise ValueError("invalid_stage")
        fields["updated_at"] = time.time()
        for key in ("outcome", "payload"):
            if key in fields:
                fields[key] = json.dumps(fields[key], sort_keys=True)
        assignments = ",".join(f"{name}=?" for name in fields)
        with self.connect() as db:
            # Identifiers are restricted by FIELDS above; every value is bound.
            changed = db.execute(f"UPDATE jobs SET {assignments} WHERE id=? AND (? IS NULL OR updated_at=?)",  # nosec B608
                                 (*fields.values(), job_id, expected_updated_at, expected_updated_at)).rowcount
            if not changed:
                if expected_updated_at is not None:
                    raise RuntimeError("job_changed")
                raise KeyError("unknown_job")
        return self.get(job_id)

    def quota_cooldowns(self, now):
        with self.connect() as db:
            rows = db.execute("SELECT provider,resets_at,authoritative FROM quota_cooldowns WHERE resets_at>?", (now,))
            return {row["provider"]: (row["resets_at"], bool(row["authoritative"])) for row in rows}

    @staticmethod
    def _record_quota(db, provider, resets_at, authoritative, now):
        db.execute("""INSERT INTO quota_cooldowns(provider,resets_at,authoritative) VALUES(?,?,?)
            ON CONFLICT(provider) DO UPDATE SET resets_at=excluded.resets_at,authoritative=excluded.authoritative
            WHERE quota_cooldowns.resets_at<=?
                OR excluded.authoritative>quota_cooldowns.authoritative
                OR (excluded.authoritative=quota_cooldowns.authoritative AND excluded.resets_at>quota_cooldowns.resets_at)""",
                   (provider, resets_at, authoritative, now))

    def record_quota_cooldowns(self, resets, now):
        with self.connect() as db:
            for provider, (resets_at, authoritative) in resets.items():
                self._record_quota(db, provider, resets_at, authoritative, now)

    def defer_quota(self, job, provider, resets_at, authoritative, blocker):
        now = time.time()
        with self.connect() as db:
            self._record_quota(db, provider, resets_at, authoritative, now)
            reset = db.execute("SELECT resets_at FROM quota_cooldowns WHERE provider=?", (provider,)).fetchone()[0]
            updated = db.execute("""UPDATE jobs SET attempt=?,pid=NULL,process_identity='',attempt_dir='',
                started_at=0,next_run=?,blocker=?,updated_at=? WHERE id=? AND attempt_dir=?""",
                (max(0, job["attempt"] - 1), reset, blocker, now,
                 job["id"], job["attempt_dir"]))
            if not updated.rowcount:
                raise RuntimeError("job_changed")
            db.execute("INSERT INTO events(job_id,stage,code,created_at) VALUES(?,?,'quota_wait',?)",
                       (job["id"], job["stage"], now))

    def event(self, job_id: str, stage: str, code: str):
        # These are internal event codes, never arbitrary agent or shell output.
        if not code or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in code):
            raise ValueError("invalid_event_code")
        with self.connect() as db:
            db.execute("INSERT INTO events(job_id,stage,code,created_at) VALUES(?,?,?,?)", (job_id, stage, code, time.time()))

    def resume(self, job_id: str, *, retest=False) -> dict:
        job = self.get(job_id)
        if job is None or job["stage"] not in {"blocked", "failed"}:
            raise ValueError("job_not_resumable")
        if job["pid"]:
            from .worker import group_exists, process_matches
            if process_matches(job["pid"], job["process_identity"]) or group_exists(job["pid"]):
                raise ValueError("job_still_running")
        stage = job["resume_stage"] or "implementing"
        if stage not in {"implementing", "testing", "reviewing", "fixing"}:
            raise ValueError("invalid_resume_stage")
        extra = {}
        if retest:
            from .config import git
            if stage not in {"testing", "fixing"} or job["review_result"] == "changes_requested" or not job["revision"]:
                raise ValueError("retest_requires_unreviewed_test_failure")
            if git(job["worktree"], "rev-parse", "HEAD") != job["revision"] or git(job["worktree"], "status", "--porcelain"):
                raise ValueError("retest_revision_changed")
            stage = "testing"
            extra = {"tests_passed": False, "reviewed_revision": "", "review_result": ""}
        return self.update(job_id, expected_updated_at=job["updated_at"], stage=stage, attempt=0, blocker="", next_run=0, pid=None,
                           process_identity="", attempt_dir="", started_at=0, **extra)
