"""Job queue and run history in SQLite.

Webhook deliveries are idempotent (the delivery id is recorded), one job per issue can be pending at a time, and a
job left 'running' by a crash goes back to the queue on start-up. GitHub labels remain the source of truth: the
reconciler rebuilds the queue from them if this database is lost.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY, at REAL);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,            -- issue | revise
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,       -- issue number, or pull request number for revise
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,          -- queued | running | done | failed
    attempts INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    started REAL,
    finished REAL,
    outcome TEXT,                  -- the run status: pr_opened, needs_human, ...
    result TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, not_before);
"""
MAX_ATTEMPTS = 3


@dataclass
class Job:
    id: int
    kind: str
    repo: str
    number: int
    payload: dict[str, Any]
    attempts: int


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def seen(self, delivery: str) -> bool:
        """Record a webhook delivery id; True if it was already processed."""
        with self.lock:
            try:
                self.db.execute("INSERT INTO deliveries VALUES (?, ?)", (delivery, time.time()))
                return False
            except sqlite3.IntegrityError:
                return True

    def enqueue(self, kind: str, repo: str, number: int, payload: dict[str, Any] | None = None) -> int | None:
        with self.lock:
            dup = self.db.execute("SELECT id FROM jobs WHERE kind=? AND repo=? AND number=? AND status IN "
                                  "('queued','running')", (kind, repo, number)).fetchone()  # fmt: skip
            if dup:
                return None
            cur = self.db.execute("INSERT INTO jobs (kind, repo, number, payload, status, created) VALUES "
                                  "(?, ?, ?, ?, 'queued', ?)", (kind, repo, number, json.dumps(payload or {}),
                                                                time.time()))  # fmt: skip
            return cur.lastrowid

    def next(self) -> Job | None:
        with self.lock:
            row = self.db.execute("SELECT id, kind, repo, number, payload, attempts FROM jobs WHERE status='queued' "
                                  "AND not_before<=? ORDER BY id LIMIT 1", (time.time(),)).fetchone()  # fmt: skip
            if not row:
                return None
            self.db.execute("UPDATE jobs SET status='running', started=?, attempts=attempts+1 WHERE id=?",
                            (time.time(), row[0]))  # fmt: skip
            return Job(row[0], row[1], row[2], row[3], json.loads(row[4]), row[5] + 1)

    def finish(self, job: Job, outcome: str, result: dict[str, Any]) -> None:
        with self.lock:
            self.db.execute("UPDATE jobs SET status='done', finished=?, outcome=?, result=? WHERE id=?",
                            (time.time(), outcome, json.dumps(result, default=str), job.id))  # fmt: skip

    def defer(self, job: Job, seconds: float, reason: str) -> None:
        with self.lock:
            status = "queued" if job.attempts < MAX_ATTEMPTS else "failed"
            self.db.execute("UPDATE jobs SET status=?, not_before=?, outcome=? WHERE id=?",
                            (status, time.time() + seconds, f"deferred: {reason}"[:300], job.id))  # fmt: skip

    def recover(self) -> int:
        """Jobs left running by a crash or restart go back to the queue."""
        with self.lock:
            return self.db.execute("UPDATE jobs SET status='queued' WHERE status='running'").rowcount

    def depth(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0])

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT id, kind, repo, number, status, attempts, created, started, finished, outcome, "
                               "result FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()  # fmt: skip
        keys = ["id", "kind", "repo", "number", "status", "attempts", "created", "started", "finished", "outcome"]
        out = []
        for row in rows:
            item = dict(zip(keys, row[:10], strict=True))
            result = json.loads(row[10]) if row[10] else {}
            item.update({k: result.get(k) for k in ("pr_url", "duration_s", "usage", "reason", "trace_id")})
            out.append(item)
        return out
