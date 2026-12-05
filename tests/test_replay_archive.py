import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from house_climate.cadence import DecisionCadence
from house_climate.config import Config, Settings
from house_climate.replay_archive import Spool, encode, policy_projection, replay, sha
from dataclasses import asdict
from tests.test_rooms import NOW, configuration, states


class ReplayTests(unittest.TestCase):
    def records(self):
        config = Config.from_dict(configuration())
        cadence = DecisionCadence(config)
        for i in range(3):
            now = NOW + timedelta(seconds=i*15)
            inputs = states(config, {"alpha":74-i,"beta":71,"gamma":68})
            settings = Settings.read({}, config)
            clock = {"monotonic_now": 100+i*15}
            plan = cadence.decide(inputs, now, settings, **clock)
            yield json.loads(encode({"session":"f"*32, "tick":i+1,"at":now.isoformat(),
                "states":inputs,"settings":asdict(settings),"clock":clock,"unit":"°F",
                "config":config.to_dict(), "timezone":config.timezone,"policy_version":"test",
                "reset":i==0,"revoked":False,"decision":policy_projection(plan)}))

    def test_contiguous_replay(self):
        rows = list(self.records())
        self.assertEqual([r["matches"] for r in replay(rows)], [True,True,True])
        with self.assertRaisesRegex(ValueError, "Missing tick"):
            list(replay(rows[::2]))
        with self.assertRaisesRegex(ValueError, "no starting"):
            list(replay(rows[1:]))
        rows[1]["decision"]["mode"] = "different"
        self.assertEqual(list(replay(rows))[1]["different"], ["mode"])

    def test_ack_commits_only_verified_contiguous_batch_and_allows_tail_growth(self):
        with TemporaryDirectory() as tmp:
            spool = Spool(Path(tmp)/"spool.sqlite")
            spool.initialize()
            db = spool.connect()
            try:
                rows = list(self.records())
                spool.add(db, encode(rows[0]))
                old = spool.batch(db)
                manifest = json.loads(old.splitlines()[0])
                spool.add(db, encode(rows[1]))
                ack = {k:manifest[k] for k in ("stream","first","last")}
                self.assertFalse(spool.ack(db, {**ack, "sha256":"0"*64}))
                self.assertFalse(spool.ack(db, {**ack,"first":2,"last":2,"sha256":sha(old)}))
                self.assertTrue(spool.ack(db, {**ack,"sha256":sha(old)}))
                self.assertTrue(spool.ack(db, {**ack,"sha256":sha(old)}))
                self.assertEqual(json.loads(spool.batch(db).splitlines()[0])["first"], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM archive").fetchone()[0], 2)
            finally:
                db.close()

    def test_gated_reclaim_preserves_unacknowledged_ticks_and_sequence(self):
        with TemporaryDirectory() as tmp:
            spool = Spool(Path(tmp)/"spool.sqlite")
            spool.initialize()
            db = spool.connect()
            try:
                for row in self.records():
                    spool.add(db, encode(row))
                batch = spool.batch(db)
                m = json.loads(batch.splitlines()[0])
                receipt = {**{k:m[k] for k in ("stream","first","last")}, "sha256":sha(batch)}
                self.assertEqual(spool.reclaim_acknowledged(db), 0)
                spool.allow_reclaim = True
                self.assertEqual(spool.reclaim_acknowledged(db), 0)
                self.assertTrue(spool.ack(db,receipt))
                spool.add(db, encode(next(self.records())))
                self.assertEqual(spool.reclaim_acknowledged(db), 3)
                self.assertEqual(json.loads(spool.batch(db).splitlines()[0])["first"], 4)
                self.assertTrue(spool.ack(db,receipt))
            finally:
                db.close()
