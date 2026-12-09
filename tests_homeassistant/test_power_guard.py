"""Verify the fixed power guard against HA state events, services, and storage."""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from custom_components.house_climate.controller.bindings import example_bindings

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

import custom_components.house_climate as integration
from custom_components.house_climate import power_guard as power
from custom_components.house_climate.const import DOMAIN
from custom_components.house_climate.house_policy import house_configuration
from custom_components.house_climate.runtime import ControllerRuntime
from custom_components.house_climate.controller.ha import HAActivationDeferred

B = example_bindings().power


class NativePowerGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.directory.name)
        self.hass.states.async_set(B.ac_output_switch, "on", {"device_report": {
            "state": "on", "reported_at": datetime.now(timezone.utc).isoformat()}})
        self.calls = []
        self.ignore_climate = False
        self.ignore_switch = False
        self.wall = None
        self.guard = power.HeaterPowerGuard(self.hass, B, live=True, entry_id="fixed-house", notify=lambda: None)
        self.patchers = [patch.object(power, "OFF_ACK_SECONDS", .025),
                         patch.object(power, "RESTORE_ACK_SECONDS", .04),
                         patch.object(power, "SERVICE_TIMEOUT_SECONDS", .025)]
        for p in self.patchers:
            p.start()
        for domain, names in (("climate", ("set_hvac_mode",)),
                              ("switch", ("turn_off", "turn_on"))):
            for service in names:
                self.hass.services.async_register(domain, service, self.handle)
        for entity, value, unit in (
            (B.circuit_power, 140, "W"), (B.input_power, 130, "W"),
            (B.output_power, 150, "W"), (B.battery, 43, "%"),
            (B.heater_current, .05, "A"),
            (B.wall_phase_a_voltage, 124, "V"), (B.wall_phase_b_voltage, 123, "V"),
        ):
            self.hass.states.async_set(entity, str(value), {"unit_of_measurement": unit})
        self.hass.states.async_set(B.heater, "off", {"hvac_action": "off"})
        self.hass.states.async_set(B.heater_switch, "on")

    async def asyncTearDown(self):
        self.ignore_climate = self.ignore_switch = False
        await self.guard.async_close()
        await self.hass.async_block_till_done()
        await self.hass.async_stop(force=True)
        self.directory.cleanup()
        for p in self.patchers:
            p.stop()

    async def handle(self, call):
        self.calls.append((call.domain, call.service, dict(call.data)))
        stamp = self.wall[0] + .001 if self.wall is not None else None
        if call.domain == "climate":
            if not self.ignore_climate:
                self.hass.states.async_set(B.heater, "off", {"hvac_action": "off"},
                                           force_update=True, timestamp=stamp)
        elif not self.ignore_switch:
            state = "on" if call.service == "turn_on" else "off"
            self.hass.states.async_set(B.heater_switch, state, force_update=True, timestamp=stamp)
            if state == "off":
                self.hass.states.async_set(B.heater, "unavailable", timestamp=stamp)

    async def use_wall_guard(self):
        await self.guard.async_close()
        bindings = replace(B, supply_profile="wall_relay", battery=None,
                           input_power=None, output_power=None, circuit_power=None,
                           wall_phase_a_voltage=None, wall_phase_b_voltage=None,
                           ac_output_switch=None, emergency_ac_switch=None,
                           heater_power="sensor.wall_heater_watts", heater_current=None)
        self.guard = power.HeaterPowerGuard(self.hass, bindings, live=True,
                                           entry_id="wall-test", notify=lambda: None)
        self.guard.async_read_recovery_feedback = AsyncMock(
            side_effect=lambda entity: self.hass.states.get(entity).state)
        self.hass.states.async_remove(B.battery)
        self.hass.states.async_remove(B.ac_output_switch)
        self.hass.states.async_set(bindings.heater_power, "1", {"unit_of_measurement": "W"})
        self.calls.clear()

    async def test_wall_profile_cuts_dedicated_relay_on_no_ack_without_battery(self):
        await self.use_wall_guard()
        self.guard._observe()
        self.assertFalse(self.guard.blocked)
        self.assertIsNone(self.guard.diagnostics["battery_percent"])
        self.assertIsNone(self.guard.diagnostics["battery_reserve_percent"])
        self.ignore_climate = True
        self.hass.states.async_set(B.heater, "heat", {"hvac_action": "heating"})
        self.assertTrue(await self.guard.async_request_heater_off())
        self.assertEqual([(d, s, data["entity_id"]) for d, s, data in self.calls], [
            ("climate", "set_hvac_mode", B.heater), ("switch", "turn_off", B.heater_switch)])
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])
        with self.assertRaisesRegex(RuntimeError, "manual restoration"):
            await self.guard.async_approve_restore(confirm=True)

    async def test_wall_profile_confirmed_native_stop_keeps_relay_on(self):
        await self.use_wall_guard()
        original = self.handle

        async def off_with_meter(call):
            await original(call)
            self.hass.states.async_set(self.guard.bindings.heater_power, "1",
                                       {"unit_of_measurement": "W"}, force_update=True)

        self.hass.services.async_register("climate", "set_hvac_mode", off_with_meter)
        self.hass.states.async_set(B.heater, "heat", {"hvac_action": "heating"})
        self.assertTrue(await self.guard.async_request_heater_off())
        self.assertEqual([(d, s) for d, s, _ in self.calls], [("climate", "set_hvac_mode")])
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "on")

    async def test_wall_profile_never_treats_a_relay_service_as_isolation(self):
        await self.use_wall_guard()
        self.ignore_climate = self.ignore_switch = True
        self.hass.states.async_set(B.heater, "heat", {"hvac_action": "heating"})
        self.assertFalse(await self.guard.async_request_heater_off())
        self.assertEqual([(d, s) for d, s, _ in self.calls], [
            ("climate", "set_hvac_mode"), ("switch", "turn_off")])
        self.assertFalse(self.guard.power_cut_confirmed)
        self.assertIn("isolation unconfirmed", self.guard.diagnostics["reason"])

    async def test_wall_generic_switch_still_cuts_without_a_device_reader(self):
        await self.use_wall_guard()
        self.guard.async_read_recovery_feedback = None
        self.ignore_climate = True
        self.hass.states.async_set(B.heater, "heat", {"hvac_action": "heating"})
        self.assertFalse(await self.guard.async_request_heater_off())
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")
        self.assertIn(("switch", "turn_off", {"entity_id": B.heater_switch}), self.calls)
        self.assertFalse(self.guard.power_cut_confirmed)

    async def test_wall_generic_switch_and_meter_recover_after_manual_restore(self):
        await self.use_wall_guard()
        self.guard.async_read_recovery_feedback = None
        self.guard.recovery_controller_off = lambda: True
        self.guard._store = Mock(async_save=AsyncMock())
        self.use_source_clock()
        self.guard._manual_recovery_required = self.guard._identity_mismatch = True
        self.guard._manual_recovery_wall = self.origin
        self.guard._cut_owned = True
        self.guard._schedule_check = Mock()  # Isolate integration events from the watchdog.
        self.guard.async_start()
        watts = self.guard.bindings.heater_power
        with self.assertRaisesRegex(RuntimeError, "relay On transition"):
            await self.guard.async_acknowledge_emergency()
        await self.report(.1, {B.heater_switch: ("unavailable", {})}, only=(B.heater_switch,))
        await self.report(.2, {B.heater_switch: ("on", {})}, only=(B.heater_switch,))
        await self.report(.3, {B.heater: ("off", {"hvac_action": "off"}),
                              watts: ("1", {"unit_of_measurement": "W"})}, only=(B.heater, watts))
        with self.assertRaisesRegex(RuntimeError, "relay On transition"):
            await self.guard.async_acknowledge_emergency()
        await self.report(1, {B.heater_switch: ("off", {})}, only=(B.heater_switch,))
        await self.report(2, {B.heater_switch: ("on", {"assumed_state": True})},
                          only=(B.heater_switch,))
        with self.assertRaisesRegex(RuntimeError, "relay On transition"):
            await self.guard.async_acknowledge_emergency()
        await self.report(3, {B.heater_switch: ("off", {})}, only=(B.heater_switch,))
        await self.report(4, {B.heater_switch: ("on", {})}, only=(B.heater_switch,))
        with self.assertRaisesRegex(RuntimeError, "fresh thermostat Off"):
            await self.guard.async_acknowledge_emergency()
        await self.report(5, {B.heater: ("off", {"hvac_action": "off"})}, only=(B.heater,))
        with self.assertRaisesRegex(RuntimeError, "Fresh low dedicated heater load"):
            await self.guard.async_acknowledge_emergency()
        await self.report(6, {watts: ("1", {"unit_of_measurement": "W"})}, only=(watts,))
        self.guard.async_read_recovery_feedback = AsyncMock(return_value="off")
        with self.assertRaisesRegex(RuntimeError, "contradicts"):
            await self.guard.async_acknowledge_emergency()
        self.guard.async_read_recovery_feedback = None
        self.assertTrue(await self.guard.async_acknowledge_emergency())
        self.assertFalse(self.guard.diagnostics["binding_identity_mismatch"])
        self.assertEqual(self.calls, [])

    async def test_wall_recovery_with_live_watchdog_recuts_relay_before_evidence(self):
        """Reproduce the wiring migration lockout with the actual observer running."""
        await self.use_wall_guard()
        self.use_source_clock()
        self.guard.recovery_controller_off = lambda: True
        self.guard._store = Mock(async_save=AsyncMock())
        self.guard._manual_recovery_required = self.guard._identity_mismatch = True
        self.guard._latched = self.guard._shutdown_fault = True
        self.guard._manual_recovery_wall = self.origin
        self.ignore_climate = True
        watts = self.guard.bindings.heater_power
        await self.report(1, {B.heater_switch: ("off", {}),
                              B.heater: ("unavailable", {}),
                              watts: ("unavailable", {})}, only=(B.heater_switch, B.heater, watts))
        self.guard.async_start()
        await self.hass.async_block_till_done()
        self.calls.clear()

        await self.report(2, {B.heater_switch: ("on", {})}, only=(B.heater_switch,))
        await asyncio.sleep(.1)
        await self.hass.async_block_till_done()

        self.assertIn(("switch", "turn_off", {"entity_id": B.heater_switch}), self.calls)
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])
        self.assertFalse(any(domain == "switch" and service == "turn_on"
                             for domain, service, _ in self.calls))

    async def prepare_isolated_wall_recovery(self):
        """Fixture for the late arm gate: relay Off, heater and meter silent."""
        await self.use_wall_guard()
        self.use_source_clock()
        self.guard.recovery_controller_off = Mock(return_value=True)
        self.guard._store = Mock(async_save=AsyncMock())
        self.guard._manual_recovery_required = self.guard._identity_mismatch = True
        self.guard._latched = self.guard._shutdown_fault = True
        self.guard._manual_recovery_wall = self.origin
        meter = self.guard.bindings.heater_power
        await self.report(1, {B.heater_switch: ("off", {}),
                              B.heater: ("unavailable", {}),
                              meter: ("unavailable", {})}, only=(B.heater_switch, B.heater, meter))
        self.calls.clear()

    async def assert_unarmed_wall_recovery(self, code,
                                           message="Could not establish wall relay recovery while verified Off"):
        with self.assertLogs(power.__name__, level="WARNING") as logs:
            with self.assertRaisesRegex(RuntimeError, message):
                await self.guard.async_supervised_recovery(
                    confirm=True, operator_present=True, local_cutoff_available=True)
        self.assertIn(f"Wall relay recovery did not arm: {code}", "\n".join(logs.output))
        recovery = self.guard.shutdown_observations.guard_current["supervised_recovery"]
        self.assertEqual(recovery["failure_code"], code)
        self.assertEqual(recovery["status"], "failed")
        self.assertFalse(recovery["active"])
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])
        self.assertTrue(self.guard.diagnostics["shutdown_fault"])
        self.assertTrue(self.guard.blocked)
        self.assertIsNone(self.guard._supervised_recovery_task)
        self.assertEqual(self.calls, [])

    async def test_wall_arm_accepts_unchanged_retained_uncertainty_without_clearing_it(self):
        await self.prepare_isolated_wall_recovery()
        snapshot = (True, 7, 3)
        self.guard.wall_controller_snapshot = Mock(return_value=snapshot)
        self.guard.wall_reconcile_uncertainty = AsyncMock()
        self.guard.recovery_controller_off.return_value = False

        self.assertTrue(await self.guard.async_supervised_recovery(
            confirm=True, operator_present=True, local_cutoff_available=True))
        recovery = self.guard.diagnostics["supervised_recovery"]
        self.assertEqual(recovery["status"], "armed")
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])
        self.assertTrue(self.guard.blocked)
        self.guard.wall_reconcile_uncertainty.assert_not_awaited()
        self.assertEqual(self.calls, [])

    async def test_wall_arm_names_snapshot_change_with_retained_uncertainty(self):
        await self.prepare_isolated_wall_recovery()
        self.guard.wall_controller_snapshot = Mock(return_value=(True, 7, 3))
        self.guard.wall_reconcile_uncertainty = AsyncMock()

        async def save(data):
            self.assertTrue(data["manual_recovery_required"])
            self.guard.wall_controller_snapshot.return_value = (True, 8, 3)

        self.guard._store.async_save.side_effect = save
        await self.assert_unarmed_wall_recovery("controller_not_stopped")
        self.guard.wall_reconcile_uncertainty.assert_not_awaited()

    async def test_wall_arm_rejects_cached_off_if_native_feedback_is_lost_on_save(self):
        await self.prepare_isolated_wall_recovery()
        self.guard.wall_controller_snapshot = Mock(return_value=(True, 7, 3))
        self.guard.wall_reconcile_uncertainty = AsyncMock()

        async def save(data):
            self.assertTrue(data["manual_recovery_required"])
            self.hass.states.async_set(B.heater_switch, "off", {}, force_update=True, timestamp=self.wall[0] + .01)

        self.guard._store.async_save.side_effect = save
        await self.assert_unarmed_wall_recovery("relay_feedback_unconfirmed")
        self.guard.wall_reconcile_uncertainty.assert_not_awaited()

    async def test_wall_lockout_suppresses_retries_only_during_verified_isolation(self):
        await self.prepare_isolated_wall_recovery()
        self.guard._blocked = True
        self.assertTrue(self.guard.wall_recovery_handles_off)
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])
        watts = self.guard.bindings.heater_power
        await self.report(2, {watts: ("150", {"unit_of_measurement": "W"})}, only=(watts,))
        self.assertFalse(self.guard.wall_recovery_handles_off)
        await self.report(3, {watts: ("unavailable", {})}, only=(watts,))
        self.hass.states.async_set(B.heater_switch, "off", {}, force_update=True, timestamp=self.wall[0] + .01)
        self.assertFalse(self.guard.wall_recovery_handles_off)
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])

    async def test_wall_arm_names_failed_persistent_lockout_after_verified_off(self):
        await self.prepare_isolated_wall_recovery()
        self.guard._store.async_save.side_effect = OSError("synthetic failure")
        await self.assert_unarmed_wall_recovery("lockout_persistence_failed")
        self.guard.async_read_recovery_feedback.assert_awaited_once_with(B.heater_switch)
        self.guard.recovery_controller_off.assert_called_once()
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")

    async def test_wall_arm_names_controller_change_during_lockout_save(self):
        await self.prepare_isolated_wall_recovery()

        async def save(data):
            self.assertTrue(data["manual_recovery_required"])
            self.guard.recovery_controller_off.return_value = False

        self.guard._store.async_save.side_effect = save
        await self.assert_unarmed_wall_recovery("controller_not_stopped")
        self.assertEqual(self.guard.recovery_controller_off.call_count, 2)
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")

    async def test_wall_arm_action_preserves_error_and_exposes_late_controller_blocker(self):
        await self.prepare_isolated_wall_recovery()
        config = house_configuration(bindings=example_bindings())
        runtime = ControllerRuntime(self.hass, config, True)
        runtime.power_guard = self.guard
        runtime.controls = SimpleNamespace(active=True, _closing=False, _claiming=False,
                                           auxiliary_inflight=0, stop_jobs=lambda _: (),
                                           _auxiliary_uncertainty_revision=0,
                                           command_generation=lambda _: 0)
        runtime.async_setup_controls = AsyncMock()
        runtime.async_stop = AsyncMock()
        runtime.async_start = AsyncMock()
        self.guard.recovery_controller_off = runtime._recovery_controller_off
        entry = SimpleNamespace(entry_id="wall-arm-fixture", data={"live": True}, options={},
                                title="Home Climate", async_on_unload=Mock(), add_update_listener=Mock())
        with (patch.object(integration, "entry_configuration", return_value=config),
              patch.object(integration, "validate_actuators"),
              patch.object(integration, "ControllerRuntime", return_value=runtime),
              patch.object(integration, "async_at_started", return_value=lambda: None),
              patch.object(self.hass, "config_entries",
                           SimpleNamespace(async_forward_entry_setups=AsyncMock()))):
            self.assertTrue(await integration.async_setup_entry(self.hass, entry))

        async def save(data):
            self.assertTrue(data["manual_recovery_required"])
            runtime._configuration_reload_pending = True

        self.guard._store.async_save.side_effect = save
        with self.assertLogs(power.__name__, level="WARNING"):
            with self.assertRaisesRegex(HomeAssistantError,
                                        "Could not establish wall relay recovery while verified Off"):
                await self.hass.services.async_call(DOMAIN, "supervised_heater_restore", {
                    "confirm": True, "operator_present": True, "local_cutoff_available": True},
                    blocking=True)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["failure_code"],
                         "controller_not_stopped")
        self.assertFalse(self.guard.diagnostics["supervised_recovery"]["active"])
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])
        self.assertEqual(self.calls, [])

    async def test_wall_arm_names_deadline_expiry_during_lockout_save(self):
        await self.prepare_isolated_wall_recovery()

        async def save(data):
            self.assertTrue(data["manual_recovery_required"])
            self.wall[0] += power.WALL_RECOVERY_WINDOW_SECONDS + 1

        self.guard._store.async_save.side_effect = save
        await self.assert_unarmed_wall_recovery("arming_deadline_expired")
        self.guard.recovery_controller_off.assert_called_once()
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")

    async def test_wall_arm_names_relay_feedback_loss_and_preserves_cutoff(self):
        await self.prepare_isolated_wall_recovery()
        schedule_cut = Mock()
        self.guard._schedule_compensating_cut = schedule_cut

        async def save(data):
            self.assertTrue(data["manual_recovery_required"])
            self.hass.states.async_set(B.heater_switch, "unavailable")

        self.guard._store.async_save.side_effect = save
        await self.assert_unarmed_wall_recovery("relay_not_observed_off")
        schedule_cut.assert_called_once()

    async def test_wall_arm_names_window_interrupted_during_lockout_save(self):
        await self.prepare_isolated_wall_recovery()

        async def save(data):
            self.assertTrue(data["manual_recovery_required"])
            self.guard._fail_wall_recovery("Synthetic observed interruption")

        self.guard._store.async_save.side_effect = save
        await self.assert_unarmed_wall_recovery("window_interrupted")
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["reason"],
                         "Synthetic observed interruption")

    async def test_wall_arm_names_direct_feedback_contradiction(self):
        await self.prepare_isolated_wall_recovery()
        self.guard.async_read_recovery_feedback.return_value = "on"
        self.guard.async_read_recovery_feedback.side_effect = None
        await self.assert_unarmed_wall_recovery("relay_feedback_on", "fresh dedicated relay Off")

    async def arm_live_wall_recovery(self, *, direct_read=True, manual=False):
        await self.use_wall_guard()
        if manual:
            self.guard.manual_override = lambda: True
        if not direct_read:
            self.guard.async_read_recovery_feedback = None
        self.use_source_clock()
        self.guard.recovery_controller_off = lambda: True
        self.guard._store = Mock(async_save=AsyncMock())
        self.guard._manual_recovery_required = self.guard._identity_mismatch = True
        self.guard._latched = self.guard._shutdown_fault = True
        self.guard._manual_recovery_wall = self.origin
        self.ignore_climate = True
        meter = self.guard.bindings.heater_power
        await self.report(1, {B.heater_switch: ("off", {}),
                              B.heater: ("unavailable", {}),
                              meter: ("unavailable", {})}, only=(B.heater_switch, B.heater, meter))
        self.guard.async_start()
        await asyncio.sleep(.08)
        await self.hass.async_block_till_done()
        self.calls.clear()
        await self.guard.async_supervised_recovery(
            confirm=True, operator_present=True, local_cutoff_available=True)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "armed")
        self.assertTrue(self.guard._store.async_save.await_args.args[0]["manual_recovery_required"])
        await self.report(2, {B.heater_switch: ("on", {})}, only=(B.heater_switch,))
        return meter

    async def test_wall_window_waits_for_real_off_and_power_then_acknowledges(self):
        meter = await self.arm_live_wall_recovery(direct_read=False)
        await asyncio.sleep(.15)
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "on")
        with self.assertRaises(HAActivationDeferred):
            self.guard.check_activation(B.heater, {"hvac_mode": "heat"})
        with self.assertRaisesRegex(RuntimeError, "verified feedback"):
            await self.guard.async_acknowledge_emergency()
        await self.report(3, {B.heater: ("off", {"hvac_action": "off"}),
                              meter: ("1", {"unit_of_measurement": "W"})}, only=(B.heater, meter))
        await asyncio.sleep(.15)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "ready")
        self.assertTrue(await self.guard.async_acknowledge_emergency())
        self.assertFalse(self.guard.diagnostics["manual_recovery_required"])
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "passed")
        self.assertEqual(self.calls, [])

    async def test_wall_window_recovers_without_releasing_manual_ownership(self):
        meter = await self.arm_live_wall_recovery(manual=True)
        self.assertTrue(self.guard.manual_control)
        with self.assertRaises(HAActivationDeferred):
            self.guard.check_activation(B.heater, {"hvac_mode": "heat"})
        with self.assertRaisesRegex(RuntimeError, "verified feedback"):
            await self.guard.async_acknowledge_emergency()
        await self.report(3, {B.heater: ("off", {"hvac_action": "off"}),
                              meter: ("1", {"unit_of_measurement": "W"})}, only=(B.heater, meter))
        await asyncio.sleep(.15)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "ready")
        self.assertTrue(await self.guard.async_acknowledge_emergency())
        self.assertFalse(self.guard.diagnostics["manual_recovery_required"])
        self.assertTrue(self.guard.manual_control)
        self.assertEqual(self.calls, [])

    async def test_wall_window_manual_ownership_change_recuts_relay(self):
        await self.arm_live_wall_recovery(manual=True)
        self.guard.manual_override = lambda: False
        await asyncio.sleep(.2)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "failed")
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])
        self.assertFalse(any(s == "turn_on" for _, s, _ in self.calls))

    async def test_wall_window_timeout_with_missing_meter_recuts_and_retains_lockout(self):
        await self.arm_live_wall_recovery()
        await self.report(91, {B.heater: ("off", {"hvac_action": "off"})}, only=(B.heater,))
        await asyncio.sleep(.2)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "failed")
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])
        self.assertFalse(any(s == "turn_on" for _, s, _ in self.calls))

    async def test_wall_window_high_load_recuts_even_before_native_report(self):
        meter = await self.arm_live_wall_recovery(manual=True)
        await self.report(3, {meter: ("300", {"unit_of_measurement": "W"})}, only=(meter,))
        await asyncio.sleep(.15)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "failed")
        self.assertIn("load above", self.guard.diagnostics["supervised_recovery"]["reason"])
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])

    async def test_wall_window_losing_verified_meter_recuts_and_rejects_ack(self):
        meter = await self.arm_live_wall_recovery()
        await self.report(3, {B.heater: ("off", {"hvac_action": "off"}),
                              meter: ("1", {"unit_of_measurement": "W"})}, only=(B.heater, meter))
        await asyncio.sleep(.15)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "ready")
        await self.report(4, {meter: ("unavailable", {})}, only=(meter,))
        await asyncio.sleep(.15)
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "failed")
        with self.assertRaises(RuntimeError):
            await self.guard.async_acknowledge_emergency()
        self.assertTrue(self.guard.diagnostics["manual_recovery_required"])

    async def test_wall_window_reload_recuts_and_does_not_rearm(self):
        await self.arm_live_wall_recovery()
        await self.guard.async_close()
        await asyncio.sleep(.1)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "failed")
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")
        self.assertTrue(self.guard._saved_state()["manual_recovery_required"])
        self.assertFalse(self.guard._saved_state()["supervised_recovery"]["active"])

    def use_source_clock(self):
        """Advance actual HA report timestamps without sleeping for qualification."""
        self.origin = round(datetime.now(timezone.utc).timestamp(), 3)
        self.wall = [self.origin]
        monotonic = self.guard._clock()
        self.guard._wall_clock = lambda: self.wall[0]
        self.guard._clock = lambda: monotonic + self.wall[0] - self.origin

    async def report(self, elapsed, changes=None, *, only=None):
        self.wall[0] = self.origin + elapsed
        changes = changes or {}
        # Keep explicit source packets ordered instead of depending on a
        # frozenset's per-process iteration order. Other source refreshes are
        # separate events, not an atomic whole-device snapshot.
        entities = (only if only is not None else
                    (*changes, *(entity for entity in sorted(self.guard.entity_ids)
                                  if entity not in changes)))
        for entity in entities:
            old = self.hass.states.get(entity)
            if old is None:
                continue
            value, attrs = changes.get(entity, (old.state, old.attributes))
            if entity in (B.ac_output_switch, B.heater_switch):
                attrs = {**attrs, "device_report": {"state": str(value),
                    "reported_at": datetime.fromtimestamp(self.wall[0], timezone.utc).isoformat()}}
            self.hass.states.async_set(entity, str(value), attrs,
                                       force_update=True, timestamp=self.wall[0])
        await self.hass.async_block_till_done()

    async def high_wall(self, elapsed, *, entity=None, watts=1600):
        # Grid input supplies the enforced wall-load operating budget; circuit
        # telemetry is advisory and cannot manufacture a heater trip.
        await self.report(elapsed, {(entity or B.input_power):
                                   (watts, {"unit_of_measurement": "W"})})

    async def start(self):
        await self.guard.async_load()
        self.guard.async_start()
        await self.hass.async_block_till_done()

    async def test_real_interval_checks_expiry_without_state_events(self):
        wall = [datetime.now(timezone.utc).timestamp()]
        self.guard._wall_clock = lambda: wall[0]
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        callback_errors = []
        loop.set_exception_handler(lambda _loop, context: callback_errors.append(context))
        try:
            with patch.object(power, "CHECK_SECONDS", .01), patch.object(
                self.guard, "_observe", wraps=self.guard._observe
            ) as observe:
                await self.start()
                self.assertFalse(self.guard.blocked)
                initial_checks = observe.call_count
                # No state event follows this clock advance: only HA's actual
                # interval helper, which supplies a datetime, can notice expiry.
                wall[0] += power.TELEMETRY_MAX_AGE_SECONDS + 1
                deadline = loop.time() + 2
                while observe.call_count < initial_checks + 3 and loop.time() < deadline:
                    await asyncio.sleep(.01)
                self.assertEqual(len(callback_errors), 0,
                                 [str(error.get("exception")) for error in callback_errors[:3]])
                self.assertGreaterEqual(observe.call_count, initial_checks + 3)
                self.assertTrue(self.guard.blocked)
                self.assertIn("reading not current", self.guard.diagnostics["reason"])
                self.assertFalse(self.guard.diagnostics["latched"])
                self.assertEqual(self.calls, [])
                await self.guard.async_close()
                closed_checks = observe.call_count
                await asyncio.sleep(.04)
                self.assertEqual(observe.call_count, closed_checks)
                self.assertEqual(len(callback_errors), 0,
                                 [str(error.get("exception")) for error in callback_errors[:3]])
        finally:
            await self.guard.async_close()
            loop.set_exception_handler(previous_handler)

    async def test_state_events_preserve_manual_on_off_ownership(self):
        self.hass.states.async_set(B.heater_switch, "off")
        store = Mock(async_load=AsyncMock(return_value={
            "latched": True, "switch_cut_owned": True, "restore_attempts": 0,
            "trip_wall": datetime.now(timezone.utc).timestamp(),
            "binding_identity": self.guard._binding_identity(),
        }), async_save=AsyncMock())
        with patch("homeassistant.helpers.storage.Store", return_value=store):
            await self.start()
        self.assertTrue(self.guard.switch_cut_owned)
        self.hass.states.async_set(B.heater_switch, "on")
        await self.hass.async_block_till_done()
        self.assertTrue(self.guard._manual_power_seen)
        self.assertTrue(self.guard.switch_cut_owned)
        self.hass.states.async_set(B.heater_switch, "off")
        await self.hass.async_block_till_done()
        self.assertTrue(self.guard.switch_cut_owned)
        self.assertTrue(self.guard._manual_recovery_required)
        self.assertTrue(self.guard.diagnostics["latched"])
        self.assertEqual(self.guard.diagnostics["restore_attempts"], 0)

    async def test_manual_heat_is_shed_without_enabling_comfort_controller(self):
        self.use_source_clock()
        await self.report(0)
        await self.start()
        self.ignore_climate = True
        self.hass.states.async_set(B.heater, "heat", {"hvac_action": "heating"})
        await self.report(1, {B.battery: (40, {"unit_of_measurement": "%"})})
        self.assertTrue(self.guard.blocked)
        self.assertTrue(self.guard.power_cut_confirmed)
        self.assertEqual({c[2]["entity_id"] for c in self.calls}, {B.heater, B.heater_switch})
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")

    async def test_activation_rechecks_new_supply_before_listener_runs(self):
        await self.start()
        self.guard.check_activation(B.heater, {"hvac_mode": "heat"})
        self.hass.states.async_set(B.output_power, "unavailable")
        with self.assertRaises(HAActivationDeferred):
            self.guard.check_activation(B.heater, {"hvac_mode": "heat"})

    async def test_shadow_never_sends_off_or_restoration_services(self):
        self.guard.live = False
        await self.start()
        self.hass.states.async_set(B.heater, "heat", {"hvac_action": "heating"})
        self.hass.states.async_set(B.battery, "39", {"unit_of_measurement": "%"})
        await self.hass.async_block_till_done()
        self.assertTrue(self.guard.blocked)
        self.assertEqual(self.calls, [])

    async def test_shadow_teardown_does_not_cut_persisted_owned_power(self):
        self.guard.live = False
        store = Mock(async_load=AsyncMock(return_value={"latched": True,
                     "switch_cut_owned": True, "trip_wall": 1800000000}), async_save=AsyncMock())
        with patch("homeassistant.helpers.storage.Store", return_value=store):
            await self.guard.async_load()
        self.assertTrue(await self.guard.async_close())
        self.assertEqual(self.calls, [])

    async def test_malformed_restore_counter_inhibits_instead_of_breaking_setup(self):
        store = Mock(async_load=AsyncMock(return_value={"latched": True, "restore_attempts": "bad"}),
                     async_save=AsyncMock())
        with patch("homeassistant.helpers.storage.Store", return_value=store):
            await self.guard.async_load()
        self.assertTrue(self.guard.blocked)
        self.assertEqual(self.guard.diagnostics["restore_attempts"], 3)

    async def test_normal_restart_keeps_real_cutoff_ownership_and_restores_safely(self):
        self.use_source_clock()
        await self.report(0, {B.heater_switch: ("off", {})})
        old = self.origin - 600
        store = Mock(async_load=AsyncMock(return_value={"latched": True,
                     "switch_cut_owned": True, "restore_attempts": 0,
                     "binding_identity": self.guard._binding_identity(),
                     "trip_wall": old, "cut_changed": old, "cut_request_wall": old - 1}),
                     async_save=AsyncMock())
        with patch("homeassistant.helpers.storage.Store", return_value=store):
            await self.guard.async_load()
        self.guard._observe()
        await self.hass.async_block_till_done()
        self.assertTrue(self.guard.switch_cut_owned)
        self.assertTrue(self.guard.blocked)
        self.assertEqual(self.calls, [])
        # A saved claim does not authenticate a startup-recreated Off state.
        # A real post-load relay report starts the new safe-load interval.
        await self.report(1, only=(B.heater_switch,))
        self.guard._observe()
        await self.hass.async_block_till_done()
        self.guard.recovery_controller_off = lambda: True
        await self.guard.async_approve_restore(confirm=True)
        sensors = tuple(entity for entity in sorted(self.guard.entity_ids)
                        if entity.startswith("sensor.") or entity == B.ac_output_switch)
        for elapsed in (31, 60):
            await self.report(elapsed, only=sensors)
            self.guard._observe()
            await self.hass.async_block_till_done()
            self.assertTrue(self.guard.blocked)
        await self.report(62, only=sensors)
        self.guard._observe()
        await self.hass.async_block_till_done()
        self.assertFalse(self.guard.blocked)
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "on")
        self.assertEqual(self.hass.states.get(B.heater).state, "off")

    async def test_restore_intent_must_be_durable_before_power_on(self):
        self.hass.states.async_set(B.heater_switch, "off")
        self.guard._latched = self.guard._cut_owned = True
        self.guard._store = Mock(async_save=AsyncMock(side_effect=OSError("storage failed")))
        self.guard._restore_approved_until = self.guard._clock() + 120
        await self.guard._restore()
        await self.hass.async_block_till_done()
        self.assertTrue(self.guard.blocked)
        self.assertTrue(self.guard.power_cut_confirmed)
        self.assertNotIn("turn_on", [c[1] for c in self.calls])

    async def test_failed_final_clear_cannot_reclaim_later_manual_off_on_restart(self):
        self.hass.states.async_set(B.heater_switch, "off")
        self.guard._latched = self.guard._cut_owned = True
        self.guard._tripped_at = self.guard._clock() - 600
        self.guard._trip_wall = datetime.now(timezone.utc).timestamp() - 600
        saved = {}

        async def save(data):
            if not data["latched"]:
                raise OSError("final clear failed")
            saved.clear()
            saved.update(data)

        self.guard._store = Mock(async_save=save)
        self.guard._restore_approved_until = self.guard._clock() + 120
        await self.guard._restore()
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "on")
        self.assertFalse(saved["switch_cut_owned"])
        self.hass.states.async_set(B.heater_switch, "off")
        await self.guard.async_close()
        self.guard = power.HeaterPowerGuard(self.hass, B, live=True, entry_id="fixed-house", notify=lambda: None)
        store = Mock(async_load=AsyncMock(return_value=dict(saved)), async_save=AsyncMock())
        with patch("homeassistant.helpers.storage.Store", return_value=store):
            await self.guard.async_load()
        previous_ons = sum(c[1] == "turn_on" for c in self.calls)
        self.guard._observe()
        await self.hass.async_block_till_done()
        self.assertFalse(self.guard.switch_cut_owned)
        self.assertEqual(sum(c[1] == "turn_on" for c in self.calls), previous_ons)

    async def test_physical_off_requires_feedback_and_defers_close_if_unconfirmed(self):
        await self.start()
        self.ignore_climate = self.ignore_switch = True
        self.hass.states.async_set(B.circuit_power, "0", {"unit_of_measurement": "W"})
        self.hass.states.async_set(B.heater, "heat", {"hvac_action": "heating"})
        self.hass.states.async_set(B.battery, "40", {"unit_of_measurement": "%"})
        await self.hass.async_block_till_done()
        self.assertFalse(self.guard.power_cut_confirmed)
        self.assertFalse(await self.guard.async_close())
        self.ignore_switch = False
        self.assertTrue(await self.guard.async_close())

    async def test_high_aggregate_watts_and_missing_upstream_never_cut_heat(self):
        self.use_source_clock()
        await self.report(0)
        await self.start()
        self.hass.states.async_set(B.heater, "heat", {"hvac_action": "heating"})
        for elapsed in (1, 16, 31, 61, 120, 181, 300):
            await self.report(elapsed, {
                B.output_power: (5000, {"unit_of_measurement": "W"}),
                B.input_power: (5000, {"unit_of_measurement": "W"}),
                B.circuit_power: ("unavailable", {}),
                B.wall_phase_a_voltage: ("unavailable", {}),
            })
            self.guard.check_activation(B.heater, {"hvac_mode": "heat"})
            self.assertFalse(self.guard.blocked)
            self.assertEqual(self.calls, [])

    async def test_fresh_corroboration_qualifies_without_renewing_physical_ac_feedback(self):
        self.use_source_clock()
        await self.report(0)
        await self.start()
        cached = self.hass.states.get(B.ac_output_switch)
        await self.report(181, only=tuple(e for e in self.guard.entity_ids if e != B.ac_output_switch))
        self.hass.states.async_set(B.ac_output_switch, "on", cached.attributes,
                                   force_update=True, timestamp=self.wall[0])
        self.guard._observe()
        self.assertFalse(self.guard.blocked)
        self.assertEqual(self.guard.diagnostics["supply_evidence"], "corroborating_reports")
        self.assertEqual(self.hass.states.get(B.ac_output_switch).attributes["device_report"],
                         cached.attributes["device_report"])
        self.assertEqual(self.calls, [])

    async def test_battery_reserve_still_stops_manual_heat(self):
        await self.start()
        self.hass.states.async_set(B.heater, "heat", {"hvac_action": "heating"})
        self.hass.states.async_set(B.battery, "40", {"unit_of_measurement": "%"})
        await self.hass.async_block_till_done()
        self.assertTrue(self.guard.blocked)
        self.assertEqual(self.hass.states.get(B.heater).state, "off")
        self.assertFalse(self.guard._shutdown_fault)

    async def passive_meter_trip(self):
        """A reserve hold with genuine native Off and low current."""
        self.use_source_clock()
        await self.report(0)
        await self.start()
        self.ignore_climate = True
        await self.report(1, {B.battery: (40, {"unit_of_measurement": "%"})})
        self.assertTrue(self.guard.diagnostics["latched"])
        self.assertTrue(self.guard.shutdown_confirmed)
        self.assertEqual(self.guard.diagnostics["shutdown_confirmation"], "state_only")
        self.assertEqual(self.calls, [])

    async def assert_untrusted_passive_current_holds_latch(self, flag):
        await self.passive_meter_trip()
        # The meter still has a low, numerically fresh value, but the source
        # explicitly says it is not trustworthy. Fresh native Off alone must
        # not replace configured electrical evidence at ordinary recovery.
        for elapsed in (46, 106, 166, 226, 286, 332):
            await self.report(elapsed, {
                B.battery: (90, {"unit_of_measurement": "%"}),
                B.heater_current: (.05, {"unit_of_measurement": "A", flag: True}),
            })
            self.assertTrue(self.guard.diagnostics["latched"])
            self.assertTrue(self.guard.blocked)
            self.assertFalse(self.guard.shutdown_confirmed)
            self.assertEqual(self.guard.diagnostics["shutdown_confirmation"], "unconfirmed")
            self.assertEqual(self.calls, [])

    async def test_assumed_passive_current_cannot_clear_cooldown_latch(self):
        await self.assert_untrusted_passive_current_holds_latch("assumed_state")

    async def test_restored_passive_current_cannot_clear_cooldown_latch(self):
        await self.assert_untrusted_passive_current_holds_latch("restored")

    async def test_recovered_passive_current_requires_new_stable_safe_interval(self):
        await self.assert_untrusted_passive_current_holds_latch("assumed_state")
        # Five minutes of numeric low current that is explicitly untrusted
        # cannot bank the safe-load interval. Its first real packet starts a
        # new continuously trusted sixty seconds after cooldown has elapsed.
        await self.report(333, {
            B.heater_current: (.05, {"unit_of_measurement": "A"}),
        })
        self.assertTrue(self.guard.diagnostics["latched"])
        self.assertTrue(self.guard.blocked)
        self.assertTrue(self.guard.shutdown_confirmed)
        await self.report(392)
        self.assertTrue(self.guard.diagnostics["latched"])
        await self.report(393)
        self.assertFalse(self.guard.diagnostics["latched"])
        self.assertFalse(self.guard.blocked)
        self.assertEqual(self.calls, [])

    async def test_pre_boundary_passive_current_cannot_clear_cooldown_latch(self):
        await self.passive_meter_trip()
        boundary = self.guard._wall_observed_off_wall
        self.assertIsNotNone(boundary)
        # Shorten cooldown only, retaining normal freshness, to distinguish a
        # fresh-but-out-of-order current packet from a simply expired one.
        with patch.object(power, "COOLDOWN_SECONDS", 45), patch.object(power, "SAFE_LOAD_SECONDS", 15):
            self.wall[0] = self.origin + 46
            self.hass.states.async_set(B.heater_current, ".05", {"unit_of_measurement": "A"},
                                       force_update=True, timestamp=boundary - 1)
            await self.hass.async_block_till_done()
            # Wall input is still high at this point. Repeated qualification
            # must not adopt the older meter packet as a new passive boundary.
            self.assertEqual(self.guard._wall_observed_off_wall, boundary)
            self.assertFalse(self.guard.shutdown_confirmed)
            for elapsed in (46, 61, 77):
                await self.report(elapsed, {B.battery: (90, {"unit_of_measurement": "%"})},
                                  only=tuple(entity for entity in sorted(self.guard.entity_ids)
                                             if entity != B.heater_current))
                self.assertTrue(self.guard.diagnostics["latched"])
                self.assertTrue(self.guard.blocked)
                self.assertFalse(self.guard.shutdown_confirmed)
                self.assertEqual(self.guard.diagnostics["shutdown_confirmation"], "unconfirmed")
                self.assertEqual(self.calls, [])

    async def test_stale_passive_current_cannot_clear_cooldown_latch(self):
        await self.passive_meter_trip()
        for elapsed in (181, 211, 241, 271, 301, 332):
            await self.report(elapsed, {B.battery: (90, {"unit_of_measurement": "%"})},
                              only=tuple(entity for entity in sorted(self.guard.entity_ids)
                                         if entity != B.heater_current))
            self.assertTrue(self.guard.diagnostics["latched"])
            self.assertEqual(self.calls, [])
        self.assertTrue(self.guard.blocked)
        self.assertFalse(self.guard.shutdown_confirmed)
        self.assertEqual(self.guard.diagnostics["shutdown_confirmation"], "unconfirmed")

    async def test_high_current_revokes_passive_off_and_requests_shutdown(self):
        await self.passive_meter_trip()
        self.ignore_switch = True
        await self.report(46, {
            B.battery: (90, {"unit_of_measurement": "%"}),
            B.heater_current: (10, {"unit_of_measurement": "A"}),
        })
        self.assertTrue(self.guard.diagnostics["latched"])
        self.assertTrue(self.guard.blocked)
        self.assertTrue(self.guard._shutdown_contradicted)
        self.assertFalse(self.guard.shutdown_confirmed)
        self.assertEqual(self.guard.diagnostics["shutdown_confirmation"], "unconfirmed")
        # Late contradictory current preserves the existing immediate
        # dedicated-cutoff path rather than trusting the passive Off report.
        self.assertIn(("switch", "turn_off"), [call[:2] for call in self.calls])


if __name__ == "__main__":
    unittest.main()
