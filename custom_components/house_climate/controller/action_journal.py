"""Append-only device attempts. Only the dedicated writer touches SQLite."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from queue import Empty, Full, Queue
import sqlite3
from threading import Event, Lock, Thread

from .device_io import Issue, Observation, Outcome, Source


@dataclass(frozen=True)
class _Record:
    action_id: str
    attempt_id: int
    kind: str
    at: datetime
    device: str | None = None
    outcome: Outcome | None = None
    issues: tuple[Issue, ...] = ()
    feedback: Observation[str] | None = None


class ActionJournal:
    """Create once outside dispatch. Submission never waits for queue space or disk."""

    def __init__(self, path: Path, *, capacity=256, max_rows=100_000, debug=False):
        if any(type(n) is not int or n < 1 for n in (capacity, max_rows)):
            raise ValueError("Journal capacity and row limit must be positive integers")
        self._path = path
        self._max_rows = max_rows
        self._debug = debug is True
        self._queue: Queue[_Record] = Queue(maxsize=capacity)
        self._closing = Event()
        self._lock = Lock()
        self._gaps = Counter()
        self._written = 0
        self._thread = Thread(target=self._run, name="home-climate-actions", daemon=True)
        self._thread.start()

    @property
    def diagnostics(self):
        with self._lock:
            return {"written": self._written, "queued": self._queue.qsize(),
                    "gap": bool(self._gaps), "dropped": dict(self._gaps)}

    def _offer(self, record):
        with self._lock:
            if self._closing.is_set():
                self._gaps["closed"] += 1
                return
            try:
                self._queue.put_nowait(record)
            except Full:
                self._gaps["queue_full"] += 1

    def action(self, action_id, attempt_id, at, device):
        self._offer(_Record(action_id, attempt_id, "off", at, device=device))

    def response(self, action_id, attempt_id, at, outcome, issues, feedback):
        self._offer(_Record(action_id, attempt_id, "response", at, outcome=outcome,
                            issues=tuple(issues), feedback=feedback if self._debug else None))

    def late_ack(self, action_id: str, attempt_id: int, proof: Observation[str]):
        """Caller must independently correlate proof. A shadow event is never proof."""
        if (not isinstance(proof, Observation) or proof.source is not Source.DEVICE
                or proof.value != "off" or not isinstance(proof.observed_at, datetime)
                or proof.observed_at.utcoffset() is None):
            raise ValueError("Expected a timestamped device Off acknowledgement")
        self._offer(_Record(action_id, attempt_id, "late_ack", proof.observed_at,
                            outcome=Outcome.CONFIRMED))

    async def aclose(self, *, timeout=2.0) -> bool:
        """Stop accepting rows and drain in order. A stalled writer may outlive the wait."""
        if not isfinite(timeout) or timeout < 0:
            raise ValueError("Expected a finite nonnegative drain timeout")
        with self._lock:
            self._closing.set()
        await asyncio.to_thread(self._thread.join, timeout)
        return not self._thread.is_alive()

    def _append(self, db, row):
        # One writer per journal. The sequence survives restarts, with no eviction.
        with db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
            if last >= self._max_rows:
                return "storage_cap"
            at = row.at.astimezone(timezone.utc).isoformat(timespec="microseconds")
            if row.kind == "late_ack":
                response = db.execute(
                    """SELECT r.outcome, r.at FROM events r
                       JOIN events a USING (action_id, attempt_id)
                       WHERE r.action_id=? AND r.attempt_id=? AND r.kind='response'
                         AND a.kind='off' AND a.seq < r.seq""",
                    (row.action_id, row.attempt_id)).fetchone()
                if not response or response[0] != Outcome.SENT_UNCONFIRMED.name or at <= response[1]:
                    return "uncorrelated_ack"
            db.execute("""INSERT INTO events
                (action_id, attempt_id, kind, at, device, outcome, issues, feedback)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (row.action_id, row.attempt_id, row.kind, at, row.device,
                 row.outcome.name if row.outcome else None,
                 ",".join(issue.name for issue in row.issues),
                 row.feedback.value if row.feedback else None))
        return None

    def _run(self):
        db = None
        try:
            while not self._closing.is_set() or not self._queue.empty():
                try:
                    record = self._queue.get(timeout=.05)
                except Empty:
                    continue
                try:
                    if db is None:
                        db = sqlite3.connect(self._path, timeout=.1)
                        db.execute("""CREATE TABLE IF NOT EXISTS events (
                            seq INTEGER PRIMARY KEY, action_id TEXT NOT NULL,
                            attempt_id INTEGER NOT NULL, kind TEXT NOT NULL,
                            at TEXT NOT NULL, device TEXT, outcome TEXT, issues TEXT,
                            feedback TEXT, UNIQUE(action_id, attempt_id, kind))""")
                    gap = self._append(db, record)
                except Exception:
                    gap = "write_failed"
                    if db is not None:
                        db.close()
                        db = None
                with self._lock:
                    if gap:
                        self._gaps[gap] += 1
                    else:
                        self._written += 1
                self._queue.task_done()
        finally:
            if db is not None:
                db.close()
