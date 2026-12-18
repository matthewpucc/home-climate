import asyncio
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from house_climate.device_io import (
    ClimateDevice, CutoffSwitch, Issue, Observation, Outcome, PowerMeter, Source, Submission,
)


class DeviceIOTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.instant = datetime(2026, 12, 8, tzinfo=timezone.utc)
        self.commands = []

    def now(self):
        return self.instant

    def sample(self, value, source=Source.DEVICE):
        self.instant += timedelta(milliseconds=1)
        return Observation(value, self.instant, source)

    def reader(self, value, source=Source.DEVICE):
        async def read():
            return self.sample(value, source)
        return read

    def sender(self, name, response=Submission.ACCEPTED):
        async def send():
            self.commands.append(name)
            if isinstance(response, Exception):
                raise response
            return response
        return send

    def device(self, typ, reader, sender):
        return typ(reader, sender, max_age=10, retry_interval=0.001, now=self.now)

    async def test_external_cutoff_coordinator_uses_distinct_interfaces(self):
        heater = self.device(ClimateDevice, self.reader("heat"), self.sender("heater.off"))
        cutoff = self.device(CutoffSwitch, self.reader("off"), self.sender("relay.off"))
        power = PowerMeter(self.reader(0.0), max_age=10, now=self.now)

        # Orchestration stays outside the three device objects.
        heater_result = await heater.request_off(timeout=0.15)
        self.assertIs(heater_result.outcome, Outcome.SENT_UNCONFIRMED)
        self.assertIn(Issue.STATE_MISMATCH, heater_result.issues)
        self.assertEqual(self.commands, ["heater.off"])
        relay_result = await cutoff.request_off(timeout=1)
        self.assertTrue(relay_result.ok)
        power_result = await power.observe(timeout=1, after=relay_result.observation.observed_at)
        self.assertTrue(power_result.ok)
        self.assertEqual(power_result.observation.value, 0.0)
        self.assertEqual(self.commands, ["heater.off", "relay.off"])

    async def test_ha_acceptance_no_proof_and_no_retry(self):
        switch = self.device(CutoffSwitch, self.reader("off", Source.ENTITY_REPORT),
                             self.sender("relay.off"))
        result = await switch.request_off(timeout=0.15, max_attempts=3)
        self.assertFalse(result.ok)
        self.assertIs(result.outcome, Outcome.SENT_UNCONFIRMED)
        self.assertIn(Issue.UNVERIFIED_FEEDBACK, result.issues)
        self.assertEqual(self.commands, ["relay.off"])

    async def test_cached_off_does_not_confirm_or_retry(self):
        sample = Observation("off", self.instant, Source.DEVICE)

        async def cached():
            return sample

        switch = self.device(CutoffSwitch, cached, self.sender("relay.off"))
        result = await switch.request_off(timeout=0.15, max_attempts=3)
        self.assertIn(Issue.STALE_FEEDBACK, result.issues)
        self.assertIs(result.observation, sample)
        self.assertEqual(result.attempts, 1)
        self.assertIs(result.outcome, Outcome.SENT_UNCONFIRMED)

    async def test_final_read_at_deadline_keeps_prior_sample_without_confirming(self):
        cached = Observation("off", self.instant, Source.DEVICE)
        loop = asyncio.get_running_loop()
        clock = loop.time
        elapsed = 0
        reads = 0

        async def read():
            nonlocal elapsed, reads
            reads += 1
            if reads == 1:
                return cached
            # Cross the deadline inside the reader, before cancellation runs.
            elapsed = 2
            return self.sample("off")

        switch = self.device(CutoffSwitch, read, self.sender("relay.off"))
        with patch.object(loop, "time", lambda: clock() + elapsed):
            result = await switch.request_off(timeout=1, max_attempts=3)
        self.assertEqual(reads, 2)
        self.assertIs(result.observation, cached)
        self.assertIs(result.outcome, Outcome.SENT_UNCONFIRMED)
        self.assertIn(Issue.STALE_FEEDBACK, result.issues)
        self.assertIn(Issue.DEADLINE_EXPIRED, result.issues)
        self.assertEqual(self.commands, ["relay.off"])

    async def test_definite_non_dispatch_and_rejection_vs_uncertainty(self):
        for response, expected in ((Submission.NOT_DISPATCHED, Outcome.NOT_SENT),
                                   (Submission.REJECTED, Outcome.REJECTED),
                                   (OSError(), Outcome.SENT_UNCONFIRMED),
                                   (TimeoutError(), Outcome.SENT_UNCONFIRMED)):
            with self.subTest(expected=expected):
                device = self.device(CutoffSwitch, self.reader("off"), self.sender("off", response))
                result = await device.request_off(timeout=1, max_attempts=3)
                self.assertIs(result.outcome, expected)
                self.assertEqual(result.attempts, 1)

    async def test_fresh_native_on_allows_bounded_off_retry(self):
        async def read():
            return self.sample("off" if len(self.commands) == 2 else "on")

        device = self.device(CutoffSwitch, read, self.sender("off"))
        result = await device.request_off(timeout=1, max_attempts=2)
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(self.commands, ["off", "off"])

    async def test_later_rejection_does_not_erase_an_accepted_attempt(self):
        async def submit():
            self.commands.append("off")
            return Submission.ACCEPTED if len(self.commands) == 1 else Submission.REJECTED

        device = self.device(CutoffSwitch, self.reader("on"), submit)
        result = await device.request_off(timeout=1, max_attempts=2)
        self.assertIs(result.outcome, Outcome.SENT_UNCONFIRMED)
        self.assertIn(Issue.COMMAND_REJECTED, result.issues)

    async def test_deadline_before_and_during_dispatch(self):
        async def send():
            self.commands.append("off")
            await asyncio.Event().wait()

        device = self.device(CutoffSwitch, self.reader("off"), send)
        self.assertIs((await device.request_off(timeout=0)).outcome, Outcome.NOT_SENT)
        self.assertEqual(self.commands, [])
        result = await device.request_off(timeout=0.15)
        self.assertIs(result.outcome, Outcome.SENT_UNCONFIRMED)
        self.assertEqual(self.commands, ["off"])

    async def test_offline_stale_future_and_invalid_meter_are_not_zero(self):
        async def read(value):
            return value

        cases = [
            (None, Issue.OFFLINE),
            (Observation(0.0, self.instant - timedelta(seconds=30), Source.DEVICE),
             Issue.STALE_FEEDBACK),
            (Observation(0.0, self.instant + timedelta(seconds=30), Source.DEVICE),
             Issue.STALE_FEEDBACK),
            (Observation(float("nan"), self.instant, Source.DEVICE), Issue.INVALID_FEEDBACK),
            (Observation(True, self.instant, Source.DEVICE), Issue.INVALID_FEEDBACK),
        ]
        for observation, issue in cases:
            device = PowerMeter(lambda: read(observation), max_age=5, now=self.now)
            result = await device.observe(timeout=1)
            self.assertFalse(result.ok)
            self.assertEqual(result.issues, (issue,))

    async def test_waiting_for_existing_command_never_dispatches_past_deadline(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def send():
            self.commands.append("off")
            entered.set()
            await release.wait()
            return Submission.ACCEPTED

        device = self.device(CutoffSwitch, self.reader("off"), send)
        pending = asyncio.create_task(device.request_off(timeout=2))
        await entered.wait()
        try:
            next_result = await device.request_off(timeout=0.15)
            self.assertIs(next_result.outcome, Outcome.NOT_SENT)
            self.assertEqual(next_result.attempts, 0)
            self.assertEqual(self.commands, ["off"])
        finally:
            release.set()
            await pending

    async def test_external_cancellation_is_not_reported_as_unsent(self):
        entered = asyncio.Event()
        calls = []

        async def send():
            calls.append("off")
            entered.set()
            await asyncio.Event().wait()

        device = self.device(CutoffSwitch, self.reader("off"), send)
        pending = asyncio.create_task(device.request_off(timeout=2, max_attempts=3))
        await entered.wait()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual(calls, ["off"])
