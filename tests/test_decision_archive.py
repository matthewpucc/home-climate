import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from house_climate.decision_archive import DecisionArchive
from house_climate.thermal_history import ThermalHistory, DAY


def receipt(body, mode="copy"):
    return {"count":body.count(b"\n"),
            "sha256":hashlib.sha256(mode.encode()+b"\n"+body).hexdigest()}


class DecisionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = ThermalHistory(Path(tmp.name)/"store")
        self.store.open()
        self.addCleanup(self.store.close)
        self.archive = DecisionArchive(self.store.path)
        self.append(100.125)
        self.append(100.125, "b")
        with self.store.db as db:
            db.execute("INSERT INTO metadata VALUES ('decision_archive_v1','[]')")

    def append(self, at, session="a"):
        self.store.append("entry", session, at, {"rooms":{}}, {"event":"live"})

    def test_retry_exact_prefix_and_late_insert(self):
        with patch("house_climate.decision_archive.ROWS", 1):
            first = self.archive.batch()
        self.assertEqual(json.loads(first)[3], (100.125).hex())
        self.append(101)
        self.assertFalse(self.archive.ack(dict(receipt(first), sha256="bad")))
        self.assertTrue(self.archive.ack(receipt(first)))
        self.assertFalse(self.archive.ack(receipt(first)))
        batch = DecisionArchive(self.store.path).batch()
        self.assertEqual(batch.count(b"\n"), 2)
        self.assertTrue(self.archive.ack(receipt(batch)))
        self.assertFalse(self.archive.batch())
        self.append(99)
        self.assertEqual(self.archive.batch().count(b"\n"), 4)

    def test_retention_and_reclaim_are_independent(self):
        self.append(time.time())
        self.store.cleanup(time.time()+40*DAY)
        body = self.archive.batch()
        self.assertEqual(body.count(b"\n"), 3)
        allowed = DecisionArchive(self.store.path, True)
        self.assertFalse(allowed.batch(True))
        self.assertTrue(self.archive.ack(receipt(body)))
        with self.assertRaises(ValueError):
            self.archive.batch(True)
        old = allowed.batch(True)
        self.assertEqual(old.count(b"\n"), 2)
        self.assertFalse(allowed.ack(receipt(old), True))
        self.assertTrue(allowed.ack(receipt(old, "retired"), True))
        self.assertFalse(allowed.batch(True))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM decisions").fetchone()[0], 1)

    def test_only_exact_reverified_bytes_can_retire(self):
        allowed = DecisionArchive(self.store.path, True)
        self.archive.ack(receipt(self.archive.batch()))
        old = allowed.batch(True)
        with self.store.db as db:
            db.execute("UPDATE decisions SET payload='{}'")
        self.assertFalse(allowed.ack(receipt(old, "retired"), True))
        self.assertEqual(allowed.batch(True).count(b"\n"), 2)
