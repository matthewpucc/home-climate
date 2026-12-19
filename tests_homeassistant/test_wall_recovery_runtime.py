"""Exercise supervised recovery across the native guard, watchdog and worker."""
import asyncio
from dataclasses import replace
import time
import unittest
from unittest.mock import patch

from custom_components.house_climate.controller.executor import Executor
from custom_components.house_climate.controller.ha import HAActivationDeferred, HAError
from custom_components.house_climate.controller.policy import Plan
from custom_components.house_climate.controls import NativeControls
from custom_components.house_climate.runtime import ControllerRuntime
from tests.test_controller import config
from tests_homeassistant import test_power_guard as fixture

B = fixture.B


class WallRecoveryRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.NativePowerGuardTests.asyncSetUp
    handle = fixture.NativePowerGuardTests.handle
    use_wall_guard = fixture.NativePowerGuardTests.use_wall_guard
    use_source_clock = fixture.NativePowerGuardTests.use_source_clock
    report = fixture.NativePowerGuardTests.report
    prepare_isolated_wall_recovery = fixture.NativePowerGuardTests.prepare_isolated_wall_recovery

    async def asyncTearDown(self):
        if hasattr(self, "controls"):
            self.controls.active = False
            self.guard.notify = lambda: None
        await fixture.NativePowerGuardTests.asyncTearDown(self)

    async def prepare(self, *, pending=True, uncertain=True):
        await self.prepare_isolated_wall_recovery()
        guard = self.guard
        guard._identity_mismatch = False
        guard._saved_binding_identity = guard._binding_identity()
        guard._cut_owned = guard._blocked = True
        guard._cut_request_wall = guard._trip_wall = self.origin
        guard._tripped_at = guard._clock() - 1
        self.ignore_climate = True
        self.meter = guard.bindings.heater_power
        cfg = replace(config(), heater_entity=B.heater)
        runtime = self.runtime = ControllerRuntime(self.hass, cfg, True, house_policy=True,
                                                   power_bindings=guard.bindings)
        runtime.api.power_guard = runtime.power_guard = guard
        c = self.controls = NativeControls(self.hass, cfg, True, "wall-controller", lambda: None)
        runtime.api.controls = runtime.controls = c
        c.power_guard = guard
        c.repair_gate = runtime.api.repair_gate
        c.pending_device_jobs = lambda entities: (runtime.api.service_jobs(entities)
                                                 or runtime.api.uncertain_service_jobs(entities))
        guard.pending_external_jobs = lambda: c.pending_device_jobs({B.heater})
        guard.wall_controller_snapshot = runtime._wall_recovery_controller_snapshot
        guard.wall_reconcile_uncertainty = runtime._wall_reconcile_uncertainty
        guard.recovery_controller_off = runtime._recovery_controller_off
        guard.manual_override = lambda: c.auxiliary_manual
        guard.notify = runtime._async_power_guard_changed
        c.active = c.enabled = c.enabled_intent = True
        c.heartbeat_monotonic = time.monotonic()
        c.owned = tuple(cfg.heads.values())
        if pending:
            c.pending_auxiliaries = (B.heater,)
        else:
            c.owned += (B.heater,)
        if uncertain:
            c._uncertain_device_jobs.add(B.heater)
        c._auxiliary_heat_possible = True
        await c._save(c.owned, c.pending_fans)
        c._publish()
        self.executor = Executor(cfg, runtime.api, "F")
        guard.async_start()
        await self.hass.async_block_till_done()
        self.calls.clear()

    async def arm(self):
        await self.guard.async_supervised_recovery(
            confirm=True, operator_present=True, local_cutoff_available=True)
        await self.hass.async_block_till_done()
        self.assertEqual(self.status, "armed")

    @property
    def status(self):
        return self.guard.diagnostics["supervised_recovery"]["status"]

    async def relay(self, elapsed, state="on"):
        await self.report(elapsed, {B.heater_switch: (state, {})}, only=(B.heater_switch,))

    async def worker(self, elapsed):
        def poll():
            self.executor.auxiliary(Plan(), self.runtime.api.states(), elapsed)
        await self.hass.async_add_executor_job(poll)
        await self.hass.async_block_till_done()

    async def evidence(self, elapsed):
        await self.report(elapsed, {
            B.heater: ("off", {"hvac_action": "off", "hvac_modes": ["heat", "off"]}),
            self.meter: ("2", {"unit_of_measurement": "W"})}, only=(B.heater, self.meter))
        await asyncio.sleep(.13)
        await self.hass.async_block_till_done()

    async def test_worker_retry_during_wifi_boot_through_reclaim_and_cooldown(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        await self.worker(2)
        await asyncio.sleep(.13)
        self.assertEqual(self.status, "observing", self.calls)
        self.assertFalse(self.calls)
        self.assertFalse(self.executor.recoveries[B.heater].off_receipt)
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)
        await self.evidence(120)
        self.assertEqual(self.status, "ready")
        await self.worker(120)
        self.assertTrue(await self.guard.async_acknowledge_emergency())
        await self.hass.async_block_till_done()
        await self.controls.async_check()
        await self.worker(136)
        self.assertFalse(self.controls.pending_auxiliaries)
        self.assertIn(B.heater, self.controls.owned)
        self.assertNotIn(B.heater, self.executor.recoveries)
        self.assertNotIn(B.heater, (await self.controls.store.async_load()).get("uncertain_devices", []))
        self.assertTrue(self.guard.blocked)
        await self.evidence(181)
        self.assertTrue(self.guard.blocked)
        await self.evidence(301)
        self.assertFalse(self.guard.blocked)
        self.assertFalse(self.calls)

    async def test_owned_uncertain_watchdog_on_first_relay_report(self):
        await self.prepare(pending=False)
        await self.arm()
        await self.relay(2)
        await self.controls.async_check()
        await asyncio.sleep(.13)
        self.assertEqual(self.status, "observing", self.calls)
        self.assertFalse(self.calls)
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)
        self.assertFalse(self.controls._auxiliary_heartbeat_off_ack)
        with self.assertRaises(HAActivationDeferred):
            self.guard.check_activation(B.heater, {"hvac_mode": "heat"})

    async def assert_failed(self, *codes):
        await asyncio.sleep(.14)
        await self.hass.async_block_till_done()
        self.assertEqual(self.status, "failed")
        self.assertIn(self.guard.diagnostics["supervised_recovery"].get("failure_code"), codes)
        self.assertTrue(self.guard.blocked)
        self.assertTrue(self.guard._saved_state()["manual_recovery_required"])
        self.assertEqual(self.hass.states.get(B.heater_switch).state, "off")
        self.assertFalse(any(service == "turn_on" for _, service, _ in self.calls))

    async def test_worker_during_preparation_armed_and_ready_cannot_create_receipts(self):
        await self.prepare()
        async def save(data):
            if self.status == "preparing":
                await self.worker(0)
        self.guard._store.async_save.side_effect = save
        await self.arm()
        await self.worker(16)
        await self.relay(17)
        await self.evidence(33)
        await self.worker(34)
        self.assertEqual(self.status, "ready")
        self.assertFalse(self.calls)
        self.assertEqual(self.controls.observations.counts["off_requested"], 0)
        self.assertFalse(self.executor.recoveries[B.heater].off_receipt)
        self.assertIn(B.heater, (await self.controls.store.async_load())["uncertain_devices"])

    async def test_repeated_on_attributes_preserve_original_edge_with_no_direct_read(self):
        await self.prepare()
        self.guard.async_read_recovery_feedback = None
        await self.arm()
        await self.relay(2)
        edge = self.guard._wall_recovery["edge"]
        await self.evidence(10)
        self.wall[0] = self.origin + 11
        self.hass.states.async_set(B.heater_switch, "on", {"signal": 3}, timestamp=self.wall[0])
        await self.hass.async_block_till_done()
        self.assertEqual(self.guard._wall_recovery["edge"], edge)
        self.assertTrue(await self.guard.async_acknowledge_emergency())
        self.assertFalse(self.calls)

    async def test_second_toggle_never_reuses_window_or_late_feedback(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        await self.relay(3, "off")
        await self.assert_failed("relay_changed")
        self.calls.clear()
        await self.relay(4)
        await self.assert_failed("relay_changed")
        self.assertIn(("switch", "turn_off", {"entity_id": B.heater_switch}), self.calls)
        await self.evidence(5)
        with self.assertRaises(RuntimeError):
            await self.guard.async_acknowledge_emergency()
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)

    async def test_new_uncertainty_with_same_entity_aborts(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        self.controls.activation_job_uncertain(B.heater)
        self.assertFalse(self.guard.wall_recovery_manages_retries)
        # Both the watchdog and the window monitor independently see this.
        await self.assert_failed("shutdown_requested", "controller_work_changed")
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)

    async def test_new_command_generation_during_reconciliation_rolls_back(self):
        await self.check_generation_rollback(monitor_first=False)

    async def test_monitor_detects_new_command_generation_before_rollback(self):
        await self.check_generation_rollback(monitor_first=True)

    async def check_generation_rollback(self, *, monitor_first):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        await self.evidence(3)
        self.assertEqual(self.status, "ready")
        # The monitor and acknowledgement both check the same generation.
        # Choose which sees the change first, independently of disk latency.
        monitor = self.guard._supervised_recovery_task
        paused, resume = asyncio.Event(), asyncio.Event()
        sleep = asyncio.sleep

        async def gate_monitor(delay, result=None):
            if asyncio.current_task() is monitor and not paused.is_set():
                paused.set()
                await resume.wait()
                return result
            return await sleep(delay, result)

        save = self.controls.store.async_save

        async def change(data):
            await save(data)
            if "uncertain_devices" not in data:
                self.controls.auxiliary_generation += 1
                if monitor_first:
                    resume.set()
                    await asyncio.wait_for(asyncio.shield(monitor), 3)

        self.controls.store.async_save = change
        with patch.object(asyncio, "sleep", gate_monitor):
            try:
                await asyncio.wait_for(paused.wait(), 3)
                with self.assertRaisesRegex(RuntimeError, "Auxiliary work changed during recovery"):
                    await self.guard.async_acknowledge_emergency()
            finally:
                resume.set()
        await self.assert_failed("controller_work_changed" if monitor_first else "reconciliation_failed")
        self.assertIn(B.heater, (await self.controls.store.async_load())["uncertain_devices"])
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)

    async def test_explicit_worker_stop_wins_over_observation(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        try:
            await self.hass.async_add_executor_job(lambda: self.runtime.api.service(
                "climate", "set_hvac_mode", entity_id=B.heater, hvac_mode="off"))
        except HAError as exc:
            self.assertIn("shutdown remains unconfirmed", str(exc))
        await self.assert_failed("shutdown_requested")

    async def test_controller_stop_does_not_defer_reconciliation(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        self.runtime.stop_event.set()
        await self.worker(3)
        await self.assert_failed("shutdown_requested", "controller_work_changed")

    async def test_native_heat_mode_cuts_even_while_idle(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        await self.report(3, {B.heater: ("heat", {"hvac_action": "idle"})}, only=(B.heater,))
        await self.assert_failed("heater_active")

    async def test_meter_at_off_limit_cuts_while_native_is_missing(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        await self.report(3, {self.meter: ("0.1", {"unit_of_measurement": "kW"})}, only=(self.meter,))
        await self.assert_failed("high_load")

    async def test_deadline_is_fixed_across_worker_retries(self):
        await self.prepare()
        await self.arm()
        await self.relay(10)
        for t in range(10, 180, 15):
            await self.report(t, only=(self.meter,))
            await self.worker(t)
            await self.controls.async_check()
        self.assertFalse(self.calls)
        await self.report(181, only=(self.meter,))
        await self.assert_failed("deadline_expired")
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)

    async def test_silent_lockout_write_failure_cannot_arm(self):
        await self.prepare()
        self.guard._store.async_load.side_effect = lambda: {}
        with self.assertRaises(RuntimeError):
            await self.arm()
        await self.assert_failed("lockout_persistence_failed")

    async def test_silent_acknowledgement_write_failure_keeps_lockout(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        await self.evidence(3)
        self.guard._store.async_load.side_effect = lambda: {"manual_recovery_required": True}
        with self.assertRaises(RuntimeError):
            await self.guard.async_acknowledge_emergency()
        await self.assert_failed("acknowledgement_persistence_failed")

    async def test_direct_read_disagrees_at_ack(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        await self.evidence(3)
        self.guard.async_read_recovery_feedback.side_effect = lambda _: "off"
        with self.assertRaises(RuntimeError):
            await self.guard.async_acknowledge_emergency()
        await self.assert_failed("relay_feedback_off")
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)

    async def test_live_jobs_and_ownership_transitions_refuse_to_arm(self):
        await self.prepare()
        c = self.controls
        for key, value in (("takeover_pending", True), ("_claiming", True),
                           ("_manual_transition", True), ("recovering", True),
                           ("auxiliary_inflight", 1), ("_closing", True),
                           ("heartbeat_monotonic", -1e5), ("handoff", {"stage": "stopping"})):
            with self.subTest(key=key):
                old = getattr(c, key)
                setattr(c, key, value)
                with self.assertRaisesRegex(RuntimeError, "controller auxiliary work"):
                    await self.arm()
                setattr(c, key, old)
        c._stop_jobs[asyncio.current_task()] = B.heater
        try:
            with self.assertRaisesRegex(RuntimeError, "controller auxiliary work"):
                await self.arm()
        finally:
            c._stop_jobs.clear()
        self.assertFalse(self.calls)

    async def test_live_reload_pending_aborts_even_without_a_state_event(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        self.runtime._configuration_reload_pending = True
        await self.assert_failed("controller_work_changed")

    async def test_existing_isolation_receipt_and_steady_heartbeat(self):
        await self.prepare()
        # Simulate a delegated stop receipt retained from before isolation.
        self.executor._issue(B.heater, "Previous Off", {B.heater: {"state": "unavailable"}}, receipt=True)
        self.assertTrue(self.executor.recoveries[B.heater].off_receipt)
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)
        await self.arm()
        await self.relay(2)
        for elapsed in (16, 32, 48, 64, 80, 96, 112, 128, 144):
            self.controls.confirm_heartbeat()
            await self.worker(elapsed)
        await self.evidence(160)
        self.assertTrue(await self.guard.async_acknowledge_emergency())
        await self.hass.async_block_till_done()
        await self.worker(161)
        self.assertEqual(self.status, "passed")
        self.assertNotIn(B.heater, self.executor.recoveries)
        self.assertEqual(self.controls.observations.counts["off_acknowledged"], 0)
        self.assertEqual(self.controls.auxiliary_authorized_at, 0)
        self.assertFalse(self.calls)

    async def test_owned_without_uncertainty_still_needs_fresh_heat_permission(self):
        await self.prepare(pending=False, uncertain=False)
        await self.arm()
        await self.relay(2)
        await self.controls.async_check()
        await self.worker(3)
        await self.evidence(45)
        await self.guard.async_acknowledge_emergency()
        await self.hass.async_block_till_done()
        await self.worker(48)
        self.assertFalse(self.controls.auxiliary_heartbeat_blocked)
        self.assertFalse(self.controls._auxiliary_heat_possible)
        with self.assertRaises(HAActivationDeferred):
            self.controls.check_activation(B.heater, {"hvac_mode": "heat"})
        self.assertFalse(self.calls)

    async def test_guard_write_race_cannot_publish_success_after_deadline(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        await self.evidence(175)
        async def expire(data):
            if not data["manual_recovery_required"]:
                self.wall[0] = self.origin + 181
        self.guard._store.async_save.side_effect = expire
        with self.assertRaises(RuntimeError):
            await self.guard.async_acknowledge_emergency()
        await self.assert_failed("acknowledgement_changed")
        self.assertTrue(self.guard._store.async_save.await_args.args[0]["manual_recovery_required"])

    async def test_restart_from_real_ownership_and_guard_stores(self):
        """A restored pending heater must survive the normal live claim for other rooms."""
        from homeassistant.helpers.storage import Store
        from custom_components.house_climate.controller.bindings import example_bindings
        from custom_components.house_climate.house_policy import house_configuration
        await self.prepare_isolated_wall_recovery()
        bindings = self.guard.bindings
        self.meter = bindings.heater_power
        await self.guard.async_close()
        cfg = house_configuration(bindings=example_bindings())
        runtime = self.runtime = ControllerRuntime(self.hass, cfg, True, house_policy=True,
                                                   power_bindings=bindings)
        await Store(self.hass, 1, "house_climate.reboot.ownership").async_save({
            "devices": [], "enabled_intent": True, "pending_auxiliaries": [B.heater],
            "uncertain_devices": [B.heater]})
        await Store(self.hass, 1, "house_climate.reboot.power_guard").async_save({
            "supply_policy_version": 1, "latched": True, "switch_cut_owned": True,
            "binding_identity": self.guard._binding_identity(), "manual_recovery_required": True,
            "trip_wall": self.origin - 600, "shutdown_fault": True})
        await runtime.async_setup_controls("reboot")
        self.ignore_climate = True
        self.guard = runtime.power_guard
        self.controls = c = runtime.controls
        self.executor = Executor(cfg, runtime.api, "F")
        self.use_source_clock()
        self.guard.async_read_recovery_feedback = None
        await self.report(1, only=(B.heater_switch,))
        try:
            c.async_start()
            self.guard.async_start()
            await self.hass.async_block_till_done()
            self.assertTrue(c.enabled, c.problem)
            await c.async_service("input_boolean", "turn_on", {})
            await self.hass.async_block_till_done()
            self.assertIn(B.heater, c.pending_auxiliaries)
            self.assertNotIn(B.heater, c.owned)
            self.assertIn(B.heater, c._uncertain_device_jobs)
            await self.worker(0)
            self.assertFalse(self.executor.recoveries[B.heater].off_receipt)
            self.assertFalse(self.calls)
            await self.arm()
            await self.relay(15)
            await self.worker(16)
            await self.evidence(115)
            await self.worker(116)
            self.assertTrue(await self.guard.async_acknowledge_emergency())
            await self.hass.async_block_till_done()
            await self.evidence(176)
            self.assertFalse(self.guard.blocked)
            self.assertIn(B.heater, c.owned)
            self.assertFalse(self.calls)
            ownership = await c.store.async_load()
            self.assertNotIn("pending_auxiliaries", ownership)
            self.assertNotIn("uncertain_devices", ownership)
            self.assertFalse((await self.guard._store.async_load())["manual_recovery_required"])
        finally:
            # End the synthetic claim without invoking unrelated fallback devices.
            c.owned = c.pending_auxiliaries = ()
            c._uncertain_device_jobs.clear()
            c.handoff = None
            await runtime.async_stop()

    async def test_stale_physical_off_resumes_normal_shutdown(self):
        await self.prepare()
        await self.worker(0)
        self.assertFalse(self.executor.recoveries[B.heater].off_receipt)
        self.assertFalse(self.calls)
        self.wall[0] = self.origin + 182
        self.assertFalse(self.guard.wall_recovery_handles_off)
        await self.worker(182)
        self.assertIn(("climate", "set_hvac_mode", {"entity_id": B.heater, "hvac_mode": "off"}), self.calls)
        # The cached switch still says Off. A fresh physical read must
        # re-establish isolation before retry deferral can resume.
        self.guard.async_read_recovery_feedback.assert_awaited_with(B.heater_switch)
        self.assertTrue(self.guard.power_cut_confirmed)
        self.assertTrue(self.guard.wall_recovery_handles_off)
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)

    async def test_fresh_positive_request_cannot_use_the_window(self):
        await self.prepare(pending=False, uncertain=False)
        await self.arm()
        await self.relay(2)
        with self.assertRaises(HAError):
            await self.hass.async_add_executor_job(lambda: self.runtime.api.service(
                "climate", "set_hvac_mode", entity_id=B.heater, hvac_mode="heat"))
        self.assertFalse(any(domain == "climate" and data.get("hvac_mode") == "heat"
                             for domain, _, data in self.calls))
        self.assertTrue(self.guard.blocked)

    async def test_lost_native_off_after_ready_retains_quarantine(self):
        await self.prepare()
        await self.arm()
        await self.relay(2)
        await self.evidence(60)
        await self.report(61, {B.heater: ("off", {"restored": True})}, only=(B.heater,))
        await self.assert_failed("native_off_lost")
        self.assertIn(B.heater, self.controls._uncertain_device_jobs)

    async def test_maintenance_refuses_isolated_trial(self):
        await self.prepare()
        self.guard.auxiliary_disabled = True
        with self.assertRaisesRegex(RuntimeError, "Auxiliary disabled"):
            await self.arm()
        self.assertFalse(self.calls)
        self.assertTrue(self.guard.blocked)
