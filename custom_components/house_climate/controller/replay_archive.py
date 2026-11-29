"""Opt-in raw policy evidence. No dependency on HA's HTTP server or recorder."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, time
import gzip
import hashlib
import json
import logging
from pathlib import Path
import queue
import re
import shutil
import sqlite3
from threading import Event
import uuid

LIMIT = 16 * 1024 * 1024
ROWS = 256
TICK_LIMIT = 256 * 1024
MAX_LOCAL_BYTES = 4 * 1024**3
RESERVE_BYTES = 1024**3
SCHEMA = 1
_LOGGER = logging.getLogger(__name__)


def encode(value):
    def convert(item):
        if isinstance(item, (date, datetime, time)):
            return item.isoformat()
        if isinstance(item, (set, frozenset)):
            return sorted(item)
        raise TypeError(f"Unsupported archive type: {type(item).__name__}")
    return json.dumps(value, default=convert, separators=(",", ":"), allow_nan=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Spool:
    """One contiguous stream per source DB generation. Never age out locally."""
    def __init__(self, path, *, cap=MAX_LOCAL_BYTES, allow_reclaim=False):
        self.path = Path(path)
        self.cap = cap
        self.allow_reclaim = allow_reclaim

    def connect(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def initialize(self):
        db = self.connect()
        try:
            db.execute("PRAGMA journal_mode=WAL")
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS archive (id INTEGER PRIMARY KEY AUTOINCREMENT, data BLOB NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS cursor (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.executemany("INSERT OR IGNORE INTO cursor VALUES (?,?)",
                               (("stream", uuid.uuid4().hex), ("ack", "0"), ("digest", "")))
        finally:
            db.close()

    def physical_bytes(self):
        return sum(p.stat().st_size for p in (self.path, self.path.with_name(self.path.name+"-wal"))
                       if p.exists())

    def add(self, db, raw):
        pages = db.execute("PRAGMA page_count").fetchone()[0] - db.execute("PRAGMA freelist_count").fetchone()[0]
        live_bytes = pages * db.execute("PRAGMA page_size").fetchone()[0]
        wal = self.path.with_name(self.path.name+"-wal")
        wal_bytes = wal.stat().st_size if wal.exists() else 0
        if live_bytes + wal_bytes >= self.cap or shutil.disk_usage(self.path.parent).free < RESERVE_BYTES:
            raise OSError("archive spool budget reached")
        if len(raw) > TICK_LIMIT:
            raise ValueError("tick exceeds archive size limit")
        with db:
            db.execute("INSERT INTO archive(data) VALUES (?)", (gzip.compress(raw, compresslevel=3, mtime=0),))

    def reclaim_acknowledged(self, db):
        if not self.allow_reclaim:
            return 0
        with db:
            db.execute("BEGIN IMMEDIATE")
            _, ack, _ = self.status(db)
            count = db.execute("""DELETE FROM archive WHERE id IN
                (SELECT id FROM archive WHERE id<=? ORDER BY id LIMIT 256)""", (ack,)).rowcount
        return count

    def status(self, db):
        row = dict(db.execute("SELECT key,value FROM cursor"))
        return row["stream"], int(row["ack"]), row["digest"]

    def batch(self, db):
        stream, after, _ = self.status(db)
        # Each row was capped before compression. Read bounded rows incrementally.
        rows, size = [], 0
        for seq, data in db.execute("SELECT id,data FROM archive WHERE id>? ORDER BY id LIMIT ?", (after, ROWS)):
            raw = gzip.decompress(data)
            if len(raw) > TICK_LIMIT:
                raise ValueError("oversized spool record")
            if size + len(raw) > LIMIT // 2 and rows:
                break
            if seq != after + len(rows) + 1:
                raise ValueError("gap in spool sequence")
            rows.append(raw)
            size += len(raw)+1
        if not rows:
            return None
        header = encode({"schema": SCHEMA, "stream":stream, "first":after+1, "last":after+len(rows),
                         "count":len(rows), "records_sha256":sha(b"\n".join(rows)+b"\n")})
        return header+b"\n"+b"\n".join(rows)+b"\n"

    def ack(self, db, receipt):
        # Reconcile ACK against the exact body persisted by the collector. New
        # writes can enlarge a small tail batch, so rebuild just the stated range.
        if (not isinstance(receipt, dict) or set(receipt) != {"stream","first","last","sha256"}
                or type(receipt["first"]) is not int or type(receipt["last"]) is not int
                or not isinstance(receipt["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"])):
            return False
        with db:
            db.execute("BEGIN IMMEDIATE")
            stream, last_ack, old_sha = self.status(db)
            first, last = receipt["first"], receipt["last"]
            if receipt["stream"] != stream:
                return False
            if last == last_ack and receipt["sha256"] == old_sha:
                return first > 0 and first <= last
            if first != last_ack+1 or not first <= last < first+ROWS:
                return False
            rows, size = [], 0
            for row_id, compressed in db.execute(
                    "SELECT id,data FROM archive WHERE id BETWEEN ? AND ? ORDER BY id", (first,last)):
                data = gzip.decompress(compressed)
                size += len(data)+1
                if row_id != first+len(rows) or size > LIMIT//2+TICK_LIMIT:
                    return False
                rows.append(data)
            if len(rows) != last-first+1:
                return False
            payload = b"\n".join(rows)+b"\n"
            header = encode({"schema":SCHEMA, "stream":stream, "first":first, "last":last,
                             "count":len(rows), "records_sha256":sha(payload)})
            if sha(header+b"\n"+payload) != receipt["sha256"]:
                return False
            db.executemany("UPDATE cursor SET value=? WHERE key=?",
                           ((str(last),"ack"),(receipt["sha256"],"digest")))
            return True


class Capture:
    """The controller queues records; SQLite and compression run separately."""
    def __init__(self, spool, config, policy_version):
        self.spool = spool
        self.config = config
        self.policy_version = policy_version
        self.queue = queue.Queue(maxsize=64)
        self.stop = Event()
        self.dropped = 0
        self.number = 0
        self.session = uuid.uuid4().hex
        self.error = None
        self.last_commit = None
        self.health = {}

    @property
    def diagnostics(self):
        return {"enabled":True, "error":self.error, "dropped":self.dropped,
                "last_commit":self.last_commit, **self.health}

    def refresh_health(self, db):
        _, ack, _ = self.spool.status(db)
        highest = db.execute("SELECT max(id) FROM archive").fetchone()[0] or 0
        freelist = db.execute("PRAGMA freelist_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
        self.health = {"pending":max(0, highest-ack), "acknowledged":ack,
                       "storage_bytes":max(0,self.spool.physical_bytes()-freelist),
                       "storage_cap":self.spool.cap}

    def drop(self, reason):
        self.dropped += 1
        if self.error != reason:
            _LOGGER.warning("Home Climate raw replay capture failed (%s); control is unaffected", reason)
        self.error = reason

    def submit(self, record):
        self.number += 1
        try:
            self.queue.put_nowait({**record, "session":self.session, "tick":self.number,
                                    "config":self.config, "policy_version":self.policy_version})
        except queue.Full:
            self.drop("queue_full")

    def run(self):
        import time as clock
        db = None
        try:
            db = self.spool.connect()
            next_health = 0
            while not self.stop.is_set() or not self.queue.empty():
                if clock.monotonic() >= next_health:
                    self.spool.reclaim_acknowledged(db)
                    self.refresh_health(db)
                    next_health = clock.monotonic()+30
                try:
                    row = self.queue.get(timeout=.25)
                except queue.Empty:
                    continue
                try:
                    row["settings"] = asdict(row["settings"])
                    self.spool.add(db, encode(row))
                    self.last_commit = clock.time()
                    if self.error is not None:
                        _LOGGER.info("Home Climate raw replay capture resumed; dropped records: %s", self.dropped)
                    self.error = None
                except (OSError, sqlite3.Error, ValueError, TypeError):
                    self.drop("write_failed")
                finally:
                    self.queue.task_done()
        except (OSError, sqlite3.Error, ValueError):
            self.drop("spool_unavailable")
        finally:
            if db is not None:
                db.close()


def policy_projection(plan):
    """Compare policy outputs before executor safety/dispatch mutations."""
    from copy import deepcopy
    return deepcopy({key:getattr(plan, key) for key in (
        "mode", "room_targets", "head_targets_f", "head_call_targets_f", "heater_on",
        "inhibited_heads", "reasons", "warnings")})


def replay(records):
    """Replay a contiguous recorded stream offline; refuse gaps or cold guesses.

    Reconstructs the policy, not physical device behavior. To replay a window
    that starts inside a run, include its preceding reset as warm-up.
    """
    from .cadence import DecisionCadence
    from .config import Config, Profile, Settings

    cadence = None
    session = None
    expected = None
    config = None
    saved_source = None
    stamp = float("-inf")

    def clock():
        return stamp

    for row in records:
        sequence = row["tick"]
        if row["session"] != session:
            if sequence != 1 and not row["reset"]:
                raise ValueError("Archive has no starting policy state")
            session, expected, cadence = row["session"], sequence, None
            stamp = float("-inf")
        if sequence != expected:
            raise ValueError(f"Missing tick before {sequence}")
        expected += 1
        next_stamp = row["clock"]["monotonic_now"]
        now = datetime.fromisoformat(row["at"])
        if now.utcoffset() is None or next_stamp < stamp:
            raise ValueError("Invalid archive clocks")
        stamp = next_stamp
        if cadence is None or row["reset"]:
            config = Config.from_dict({**row["config"], "timezone":row["timezone"]})
            cadence = DecisionCadence(config, clock=clock)
            saved_source = (row["config"], row["timezone"], row["policy_version"])
        elif (row["config"], row["timezone"], row["policy_version"]) != saved_source:
            raise ValueError("Policy context changed without a recorded reset")
        source = row["settings"]
        settings = Settings(**{**source,
            "times":{key:time.fromisoformat(value) for key,value in source["times"].items()},
            "room_profiles":{key:Profile(**value) for key,value in source["room_profiles"].items()},
            "protection_only_rooms":frozenset(source["protection_only_rooms"])})
        if row["revoked"]:
            cadence.policy.reserve_attempt.stage = "fallback"
        kwargs = {**row["clock"]}
        if proof := kwargs.get("reserve_proof"):
            kwargs["reserve_proof"] = {**proof,
                "repair_epochs":tuple(tuple(pair) for pair in proof["repair_epochs"])}
        plan = cadence.decide(row["states"], now, settings, row["unit"], **kwargs)
        actual = json.loads(encode(policy_projection(plan)))
        yield {"session":session, "tick":sequence, "at":row["at"],
               "matches":actual == row["decision"],
               "different":sorted(k for k in actual if actual[k] != row["decision"].get(k))}


def archive_records(paths, policy_version):
    """Read gzip batches in filename order; verify digest and ordinal coverage."""
    stream, expected = None, None
    for path in sorted(paths):
        with gzip.open(path, "rb") as source:
            raw = source.read(LIMIT+1)
        if len(raw) > LIMIT or not raw.endswith(b"\n"):
            raise ValueError("Invalid batch size")
        header, _, body = raw.partition(b"\n")
        m = json.loads(header)
        if (m["schema"] != SCHEMA or sha(body) != m["records_sha256"]
                or not 1 <= m["first"] <= m["last"] < m["first"]+ROWS
                or m["count"] != m["last"]-m["first"]+1
                or (stream is not None and (m["stream"] != stream or m["first"] != expected))):
            raise ValueError("Invalid batch or archive gap")
        stream, expected = m["stream"], m["last"]+1
        lines = body.splitlines()
        if len(lines) != m["count"]:
            raise ValueError("Archive row count mismatch")
        for line in lines:
            row = json.loads(line)
            if row["policy_version"] != policy_version:
                raise ValueError("Checkout must match the recorded policy version")
            yield row


def main():
    import argparse
    from importlib.metadata import version
    parser = argparse.ArgumentParser(description="Replay verified raw Home Climate records without HA")
    parser.add_argument("batches", nargs="+", type=Path)
    args = parser.parse_args()
    count = failures = 0
    for result in replay(archive_records(args.batches, version("home-climate-controller"))):
        count += 1
        if not result["matches"]:
            failures += 1
            print(json.dumps(result))
    print(f"{count} ticks replayed; {failures} mismatches")
    return not count or bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
