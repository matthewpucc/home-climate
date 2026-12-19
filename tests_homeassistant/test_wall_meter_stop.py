"""Ordinary wall-relay stops using real HA events and controlled report timestamps."""
import asyncio
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock, patch

from custom_components.house_climate import power_guard as power
from custom_components.house_climate.controller.ha import HAActivationDeferred
from tests_homeassistant import test_power_guard as fixture

B = fixture.B
W = {"unit_of_measurement": "W"}


class WallMeterStopTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.NativePowerGuardTests.asyncSetUp
    asyncTearDown = fixture.NativePowerGuardTests.asyncTearDown
    use_wall_guard = fixture.NativePowerGuardTests.use_wall_guard
    use_source_clock = fixture.NativePowerGuardTests.use_source_clock
    handle = fixture.NativePowerGuardTests.handle

    def emit(self, elapsed, entity, state, attrs, *, force=True):
        self.wall[0] = round(self.origin + elapsed, 6)
        self.hass.states.async_set(entity, str(state), attrs, timestamp=self.wall[0], force_update=force)

    def watts(self, elapsed, value, **kwargs):
        self.emit(elapsed, self.meter, value, W, **kwargs)

    async def begin(self, *, listen=True, seconds=.65, before=572.259):
        await self.use_wall_guard()
        self.use_source_clock()
        self.meter = self.guard.bindings.heater_power
        self.emit(.01, B.heater, "heat", {"hvac_action": "heating"})
        self.watts(.04, before)
        self.wall[0] = self.origin + .75
        if listen:
            self.guard.async_start()
            await self.hass.async_block_till_done()
        else:
            self.guard._observe()
        self.assertFalse(self.guard.blocked)
        dispatched = asyncio.Event()

        async def command(call):
            self.calls.append((call.domain, call.service, dict(call.data)))
            dispatched.set()

        self.hass.services.async_register("climate", "set_hvac_mode", command)
        self.timer = patch.object(power, "OFF_ACK_SECONDS", seconds)
        self.timer.start()
        self.addCleanup(self.timer.stop)
        self.request = asyncio.create_task(self.guard.async_request_heater_off())
        await asyncio.wait_for(dispatched.wait(), 1)
        self.emit(.752, B.heater, "off", {"hvac_action": "heating"})
        self.emit(1.034, B.heater, "off", {"hvac_action": "off"})

    async def finish(self, *, cut):
        await asyncio.wait_for(self.request, 2)
        await self.hass.async_block_till_done()
        self.assertIsNone(self.guard._wall_stop)
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off" if cut else "on")
        self.assertEqual(self.guard.diagnostics["manual_recovery_required"], cut)
        self.assertEqual(self.guard.diagnostics["latched"], cut)
        self.assertEqual(sum(domain == "switch" for domain, _, _ in self.calls), int(cut))
        if not cut:
            self.assertTrue(self.guard.shutdown_confirmed)
            self.assertTrue(self.guard.diagnostics["electrical_stop_confirmed"])
            self.assertFalse(self.guard.blocked)

    async def test_overlapping_sample_then_low(self):
        await self.begin()
        self.watts(1.086, 779.377)
        await asyncio.sleep(.13)  # Both the event handler and stop loop see the high.
        self.assertFalse(self.guard.diagnostics["latched"])
        self.assertFalse(self.guard.shutdown_confirmed)
        self.assertFalse(self.guard.diagnostics["electrical_stop_confirmed"])
        self.assertEqual(self.guard.diagnostics["shutdown_evidence"], "awaiting_meter_followup")
        with self.assertRaises(HAActivationDeferred):
            self.guard.check_activation(B.heater, {"hvac_mode": "heat"})
        self.watts(2.063, 55.573)
        await self.finish(cut=False)

    async def test_polling_alone_cannot_consume_same_sample_twice(self):
        await self.begin(listen=False)
        self.watts(1.086, 779)
        await asyncio.sleep(.22)
        self.assertFalse(self.request.done())
        self.watts(4.085, 99.9)
        await self.finish(cut=False)

    async def test_unchanged_second_high_is_a_new_report(self):
        await self.begin()
        self.watts(1.086, 779)
        await asyncio.sleep(.02)
        self.watts(2.10, 779, force=False)
        await asyncio.sleep(.02)
        self.watts(2.15, 0)
        await self.finish(cut=True)

    async def test_coalesced_second_high_cannot_be_erased_by_low(self):
        await self.begin()
        self.watts(1.086, 779)
        self.watts(2.11, 100)
        self.watts(2.12, 20)
        await self.finish(cut=True)

    async def test_repeated_off_does_not_extend_three_seconds(self):
        await self.begin()
        self.watts(1.086, 779)
        self.emit(3, B.heater, "off", {"hvac_action": "off"})
        self.watts(4.086, 0)
        await self.finish(cut=True)

    async def test_meter_stops_reporting_while_powered(self):
        await self.begin()
        self.watts(1.086, 779)
        await asyncio.sleep(.02)
        self.wall[0] = self.origin + 4.087
        await self.finish(cut=True)

    async def test_original_deadline_wins(self):
        await self.begin(seconds=.08)
        self.watts(1.086, 779)
        await asyncio.wait_for(self.finish(cut=True), .5)

    async def test_invalid_intervening_sample_fails_closed(self):
        await self.begin()
        self.watts(1.086, 779)
        self.emit(2, self.meter, 1, {**W, "restored": True})
        self.watts(2.01, 1)
        await self.finish(cut=True)

    async def test_fresh_heat_after_off_fails_closed(self):
        await self.begin()
        self.watts(1.086, 779)
        self.emit(1.4, B.heater, "heat", {"hvac_action": "heating"})
        self.emit(1.5, B.heater, "off", {"hvac_action": "off"})
        self.watts(2, 1)
        await self.finish(cut=True)

    async def test_late_first_high_is_not_an_overlapping_sample(self):
        await self.begin()
        self.watts(2.4, 779)
        await asyncio.sleep(.02)
        self.watts(2.5, 0)
        await self.finish(cut=True)

    async def test_high_after_confirmed_stop_still_trips(self):
        await self.begin()
        self.watts(1.086, 0)
        await self.finish(cut=False)
        self.watts(1.30, 700)
        await self.hass.async_block_till_done()
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])

    async def test_no_prior_draw_does_not_get_an_exception(self):
        await self.begin(before=1)
        self.guard.alerts = Mock()
        self.watts(1.086, 779)
        await self.finish(cut=True)
        alerts = [call.args[3] for call in self.guard.alerts.update.call_args_list
                  if call.args[0] == "auxiliary_shutdown_fault" and call.args[1]]
        self.assertTrue(alerts)
        for message in alerts:
            self.assertIn("manual recovery", message)
            self.assertNotIn("60 seconds", message)

    async def test_caller_disappears_while_waiting_for_meter(self):
        await self.begin()
        self.watts(1.086, 779)
        await asyncio.sleep(.02)
        self.request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.request
        self.assertTrue(self.guard.blocked)
        self.watts(2.1, 780)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])

    async def test_wall_clock_cannot_extend_monotonic_followup(self):
        await self.begin(seconds=5)
        self.watts(1.086, 779)
        await asyncio.sleep(.02)
        stop = self.guard._wall_stop
        self.assertAlmostEqual(stop.deadline - asyncio.get_running_loop().time(), 3, delta=.15)
        # Simulate the monotonic deadline passing with a stalled wall clock.
        stop.deadline = asyncio.get_running_loop().time() - .01
        self.watts(2.1, 0)
        await self.finish(cut=True)

    async def test_relay_cycle_cannot_reuse_old_off(self):
        await self.begin()
        self.watts(1.086, 779)
        self.emit(1.4, B.heater_switch, "off", {})
        self.emit(1.5, B.heater_switch, "on", {})
        self.watts(2, 1)
        await self.finish(cut=True)

    async def test_silent_meter_after_verified_cut_needs_no_refresh_to_stay_isolated(self):
        await self.begin()
        self.watts(1.086, 779)
        self.watts(2.1, 780)
        await self.finish(cut=True)
        self.watts(3, 0)
        # The meter goes silent. Only the relay provides a new physical report.
        stamp = datetime.fromtimestamp(self.origin + 200, timezone.utc).isoformat()
        self.emit(200, B.heater_switch, "off",
                  {"device_report": {"state": "off", "reported_at": stamp}})
        await self.hass.async_block_till_done()
        d = self.guard.diagnostics
        self.assertTrue(d["power_cut_confirmed"])
        self.assertTrue(d["heater_meter_silence_expected"])
        self.assertFalse(d["electrical_stop_confirmed"])
        self.assertTrue(d["manual_recovery_required"])
        self.assertTrue(d["blocked"])
        self.assertTrue(self.guard.wall_recovery_handles_off)
        self.assertNotIn("turn_on", [service for _, service, _ in self.calls])

    async def test_post_cut_high_withdraws_isolation_proof(self):
        await self.begin()
        self.watts(1.086, 779)
        self.watts(2.1, 780)
        await self.finish(cut=True)
        stamp = datetime.fromtimestamp(self.origin + 3, timezone.utc).isoformat()
        self.emit(3, B.heater_switch, "off",
                  {"device_report": {"state": "off", "reported_at": stamp}})
        self.watts(4, 100)
        self.assertFalse(self.guard.power_cut_confirmed)
        self.assertFalse(self.guard._meter_silence_expected())
        self.assertFalse(self.guard.wall_recovery_handles_off)
