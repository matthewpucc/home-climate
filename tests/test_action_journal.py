"""Append-only audit tests use synthetic device calls and a real SQLite worker."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from house_climate.action_journal import ActionJournal
from house_climate.device_io import ClimateDevice, CutoffSwitch, Observation, Outcome, Source, Submission


class JournalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "actions.db"
        self.instant = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.commands = []

    def now(self):
        self.instant += timedelta(milliseconds=1)
        return self.instant

    def journal(self, **options):
        journal = ActionJournal(self.path, **options)
        self.addAsyncCleanup(journal.aclose)
        return journal

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM events ORDER BY seq").fetchall()

    def device(self, *states, replies=None, adapter=ClimateDevice):
        states = iter(states)
        replies = iter(replies) if replies else None

        async def send():
            self.commands.append("off")
            return next(replies) if replies else Submission.ACCEPTED

        async def read():
            value = next(states, None)
            return Observation(value, self.now(), Source.DEVICE) if value else None

        return adapter(read, send, now=self.now, max_age=5, retry_interval=.002)

    async def test_retry_keeps_attempts_separate_and_debug_off(self):
        journal = self.journal()
        result = await self.device("heat", "off").request_off(
            timeout=1, max_attempts=2, journal=journal)
        self.assertTrue(result.ok)
        self.assertTrue(await journal.aclose())
        rows = self.rows()
        self.assertEqual({row["action_id"] for row in rows}, {result.action_id})
        self.assertEqual([(r["attempt_id"], r["kind"], r["outcome"]) for r in rows], [
            (1, "off", None), (1, "response", "SENT_UNCONFIRMED"),
            (2, "off", None), (2, "response", "CONFIRMED")])
        self.assertEqual(rows[1]["issues"], "STATE_MISMATCH")
        self.assertEqual(rows[3]["issues"], "")
        self.assertTrue(all(row["feedback"] is None for row in rows))
        self.assertFalse(journal.diagnostics["gap"])

    async def test_rejected_retry_does_not_erase_uncertainty_or_inherit_feedback(self):
        journal = self.journal(debug=True)
        device = self.device("heat", replies=[Submission.ACCEPTED, Submission.REJECTED])
        result = await device.request_off(timeout=1, max_attempts=2, journal=journal)
        self.assertIs(result.outcome, Outcome.SENT_UNCONFIRMED)
        await journal.aclose()
        rows = self.rows()
        self.assertEqual(rows[1]["feedback"], "heat")
        self.assertEqual(rows[3]["outcome"], "REJECTED")
        self.assertIsNone(rows[3]["feedback"])
        self.assertEqual(rows[3]["issues"], "COMMAND_REJECTED")

    async def test_timeout_survives_late_ack_and_restart(self):
        journal = self.journal()
        result = await self.device().request_off(timeout=.05, journal=journal)
        self.assertIs(result.outcome, Outcome.SENT_UNCONFIRMED)
        self.assertTrue(await journal.aclose())
        original = self.rows()
        other = self.journal()
        with self.assertRaises(ValueError):
            other.late_ack(result.action_id, 1, Observation("off", self.now(), Source.ENTITY_REPORT))
        before = self.now() - timedelta(minutes=1)
        other.late_ack(result.action_id, 1, Observation("off", before, Source.DEVICE))
        other.late_ack(result.action_id, 1, Observation("off", self.now(), Source.DEVICE))
        other.late_ack(result.action_id, 2, Observation("off", self.now(), Source.DEVICE))
        self.assertTrue(await other.aclose())
        rows = self.rows()
        self.assertEqual(rows[:2], original)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[-1]["kind"], "late_ack")
        self.assertEqual(rows[-1]["action_id"], result.action_id)
        self.assertEqual(rows[-1]["outcome"], "CONFIRMED")
        self.assertEqual(other.diagnostics["dropped"], {"uncorrelated_ack": 2})

    async def test_cancelled_send_is_uncertain_and_expired_waiter_never_dispatched(self):
        started = asyncio.Event()

        async def send():
            started.set()
            await asyncio.Event().wait()

        journal = self.journal()
        device = CutoffSwitch(None, send, now=self.now, max_age=1)
        pending = asyncio.create_task(device.request_off(timeout=2, journal=journal))
        await started.wait()
        waiting = await device.request_off(timeout=.02, journal=journal)
        self.assertIs(waiting.outcome, Outcome.NOT_SENT)
        self.assertEqual(waiting.attempts, 0)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(await journal.aclose())
        request, response = self.rows()
        self.assertEqual(request["device"], "CutoffSwitch")
        self.assertEqual(response["outcome"], "SENT_UNCONFIRMED")
        self.assertIn("TRANSPORT_UNCERTAIN", response["issues"])

    async def test_stalled_writer_and_full_queue_cannot_delay_off(self):
        entered, release = Event(), Event()
        journal = self.journal(capacity=1)
        append = journal._append

        def stall(db, row):
            entered.set()
            if not release.wait(5):
                raise TimeoutError
            return append(db, row)

        with patch.object(journal, "_append", side_effect=stall):
            try:
                await self.device("off").request_off(timeout=1, journal=journal)
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                # The worker is still writing the first record. Even a full queue
                # must not hold the emergency cutoff behind this heater attempt.
                relay = self.device("off", adapter=CutoffSwitch)
                result = await asyncio.wait_for(relay.request_off(timeout=.5, journal=journal), 1)
                self.assertTrue(result.ok)
                self.assertEqual(self.commands, ["off", "off"])
                self.assertFalse(await journal.aclose(timeout=.01))
                self.assertIn("queue_full", journal.diagnostics["dropped"])
                self.assertEqual(journal.diagnostics["written"], 0)
            finally:
                release.set()
            self.assertTrue(await journal.aclose())
        status = journal.diagnostics
        self.assertEqual(status["written"] + status["dropped"]["queue_full"], 4)

    async def test_row_cap_and_closed_writer_preserve_first_record(self):
        journal = self.journal(max_rows=1)
        self.assertTrue((await self.device("off").request_off(timeout=1, journal=journal)).ok)
        self.assertTrue(await journal.aclose())
        self.assertTrue((await self.device("off").request_off(timeout=1, journal=journal)).ok)
        self.assertEqual(journal.diagnostics["dropped"], {"storage_cap": 1, "closed": 2})
        self.assertEqual([row["kind"] for row in self.rows()], ["off"])

    async def test_unwritable_database_keeps_off_available(self):
        self.path.mkdir()
        journal = self.journal()
        result = await self.device("off").request_off(timeout=1, journal=journal)
        self.assertTrue(result.ok)
        self.assertTrue(await journal.aclose())
        self.assertEqual(journal.diagnostics["dropped"], {"write_failed": 2})
        self.assertTrue(journal.diagnostics["gap"])
