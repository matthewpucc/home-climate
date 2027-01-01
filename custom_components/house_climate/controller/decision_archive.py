"""Pull committed thermal decisions through the existing authenticated listener."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from .thermal_history import SCHEMA, encode

LIMIT = 4 * 1024**2
ROWS = 256
CURSOR = "decision_archive_v1"


class DecisionArchive:
    def __init__(self, path, reclaim=False):
        self.uri = Path(path).resolve().as_uri()
        self.reclaim = reclaim

    def _batch(self, db, retired, count):
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA:
            raise ValueError("Unsupported history schema")
        state = db.execute("SELECT value FROM metadata WHERE key=?", (CURSOR,)).fetchone()
        if not state:
            raise ValueError("Decision export not initialized")
        cursor = json.loads(state[0])
        where, args = "", ()
        if retired:
            if not self.reclaim:
                raise ValueError("Local reclaim disabled")
            if not cursor:
                return b"", []
            where = "WHERE d.at < ? AND (d.at,d.entry,d.session) <= (?,?,?)"
            args = (time.time() - 86400, *cursor)
        elif cursor:
            where, args = "WHERE (d.at,d.entry,d.session) > (?,?,?)", cursor
        rows = db.execute(f"""
            SELECT d.at,d.entry,d.session,d.regime,d.payload,r.metadata
            FROM decisions d LEFT JOIN regimes r ON d.regime=r.id
            {where} ORDER BY d.at,d.entry,d.session LIMIT ?
        """, (*args, count))
        body = bytearray()
        keys = []
        for at, entry, session, regime, payload, metadata in rows:
            if metadata is None:
                raise ValueError("Missing decision regime")
            line = (encode([1, entry, session, at.hex(), regime, payload, metadata]) + "\n").encode()
            if len(line) > LIMIT:
                raise ValueError("Decision exceeds export limit")
            if len(body) + len(line) > LIMIT:
                break
            body.extend(line)
            keys.append((at, entry, session))
        return bytes(body), keys

    def batch(self, retired=False):
        with closing(sqlite3.connect(self.uri + "?mode=ro", uri=True, timeout=.1)) as db:
            db.execute("BEGIN")
            return self._batch(db, retired, ROWS)[0]

    def ack(self, receipt, retired=False):
        # Bind the receipt to both the operation and exact prefix, including
        # regime metadata. Concurrent appends cannot change the acknowledged set.
        if not isinstance(receipt, dict):
            return False
        count = receipt.get("count")
        if type(count) is not int or not 1 <= count <= ROWS:
            return False
        with closing(sqlite3.connect(self.uri + "?mode=rw", uri=True, timeout=.1)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            body, keys = self._batch(db, retired, count)
            mode = "retired" if retired else "copy"
            digest = hashlib.sha256(mode.encode() + b"\n" + body).hexdigest()
            if len(keys) != count or receipt != {"count":count, "sha256":digest}:
                return False
            if retired:
                db.executemany("DELETE FROM decisions WHERE at=? AND entry=? AND session=?", keys)
            else:
                db.execute("UPDATE metadata SET value=? WHERE key=?", (encode(keys[-1]), CURSOR))
            return True
