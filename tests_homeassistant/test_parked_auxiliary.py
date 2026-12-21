"""A parked heater must not own or stall independent heat-pump control."""
from dataclasses import replace
from datetime import datetime, timezone
import unittest
from unittest.mock import AsyncMock

from custom_components.house_climate.controller.ha import HAActivationDeferred
from custom_components.house_climate.controls import NativeControls
from custom_components.house_climate.power_guard import HeaterPowerGuard
from tests.test_controller import config
from tests_homeassistant import test_power_guard as fixture


class ParkedAuxiliaryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.NativePowerGuardTests.asyncSetUp
    asyncTearDown = fixture.NativePowerGuardTests.asyncTearDown
    use_wall_guard = fixture.NativePowerGuardTests.use_wall_guard
    handle = fixture.NativePowerGuardTests.handle

    async def test_saved_latch_goes_dormant_without_becoming_off_proof(self):
        await self.use_wall_guard()
        b = self.guard.bindings
        self.hass.states.async_set(b.heater_switch, "off")
        self.hass.states.async_set(b.heater, "unavailable")
        self.hass.states.async_remove(b.heater_power)
        await self.guard.async_load()
        legacy = {"binding_identity": self.guard._binding_identity(), "latched": True,
                  "switch_cut_owned": True, "shutdown_fault": True,
                  "manual_recovery_required": True, "emergency_ac_latched": True,
                  "trip_wall": datetime.now(timezone.utc).timestamp()}
        await self.guard._store.async_save(legacy)
        await self.guard.async_close()
        self.guard = HeaterPowerGuard(self.hass, b, live=True, entry_id="wall-test",
                                      notify=lambda: None, auxiliary_disabled=True)
        await self.guard.async_load()
        self.guard.async_start()
        self.guard._observe()
        await self.hass.async_block_till_done()
        d = self.guard.diagnostics
        self.assertEqual(d["reason"], "Auxiliary disabled")
        self.assertTrue(d["blocked"])  # Aux can never activate while parked.
        for name in ("latched", "shutdown_active", "manual_recovery_required", "emergency_ac_latched"):
            self.assertFalse(d[name], name)
        self.assertFalse(await self.guard.async_request_heater_off())
        with self.assertRaisesRegex(HAActivationDeferred, "Auxiliary disabled"):
            self.guard.check_activation(b.heater, {"hvac_mode": "heat"})
        with self.assertRaisesRegex(RuntimeError, "Auxiliary disabled"):
            await self.guard.async_acknowledge_emergency()
        self.assertTrue(await self.guard.async_close())
        self.assertEqual(self.calls, [])
        self.assertEqual(await self.guard._store.async_load(), legacy)
        # Removed only from active control: re-enabling still requires recovery.
        enabled = HeaterPowerGuard(self.hass, b, live=False, entry_id="wall-test", notify=lambda: None)
        await enabled.async_load()
        self.assertTrue(enabled.diagnostics["latched"])
        self.assertTrue(enabled.diagnostics["manual_recovery_required"])

    async def test_restart_can_claim_heads_and_unload_with_parked_aux_cleanup(self):
        b = self.guard.bindings
        cfg = replace(config(), heater_entity=b.heater, auxiliary_disabled=True, fans={}, fan_controls={})
        self.hass.states.async_set(b.heater, "unavailable")
        controls = NativeControls(self.hass, cfg, True, "parked-controller", lambda: None)
        saved = {"devices": [b.heater], "enabled_intent": False, "uncertain_devices": [b.heater]}
        controls.store.async_load = AsyncMock(return_value=saved)
        controls.store.async_save = AsyncMock()
        await controls.async_load()
        self.assertFalse(controls.recovering)
        self.assertEqual(controls.pending_auxiliaries, (b.heater,))
        self.assertFalse(controls.owned)
        controls.active = controls.enabled = controls.enabled_intent = True
        await controls.async_service("input_boolean", "turn_on", {})
        self.assertNotIn(b.heater, controls.owned)
        head = next(iter(cfg.heads.values()))
        self.assertIn(head, controls.owned)
        controls.check_activation(head, {"hvac_mode": "heat"})
        with self.assertRaisesRegex(HAActivationDeferred, "Auxiliary disabled"):
            controls.check_activation(b.heater, {"hvac_mode": "heat"})
        await controls.async_check()
        self.assertEqual(self.calls, [])
        # Independently stopped heads can unload without an aux acknowledgement.
        for entity in cfg.heads.values():
            self.hass.states.async_set(entity, "off", {"hvac_action": "off"})
        self.assertTrue(await controls.async_close())
        durable = controls.store.async_save.call_args.args[0]
        self.assertEqual(durable["pending_auxiliaries"], [b.heater])
        self.assertEqual(durable["uncertain_devices"], [b.heater])
        self.assertEqual(self.calls, [])
