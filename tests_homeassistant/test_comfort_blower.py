"""Exercise native blower adjustment against HA's synthetic service registry."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
import unittest

from custom_components.house_climate.controller.config import Config
from custom_components.house_climate.controller.ha import HAActivationDeferred
from tests_homeassistant import test_native as native
from tests_homeassistant import test_native_controls as controls


class ComfortBlowerTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = native.NativeTests.asyncSetUp
    asyncTearDown = native.NativeTests.asyncTearDown
    handle = native.NativeTests.handle
    until = native.NativeTests.until
    runtime = controls.NativeControlTests.runtime
    claim = controls.NativeControlTests.claim

    async def setup_head(self, temp=73, *, fan="high", modes=("auto", "medium", "high", "middle")):
        base = Config.from_dict(self.cfg.to_dict())
        cfg = replace(base, heads={"guest": base.heads["guest"]}, zones={"guest": base.zones["guest"]},
                      heater_entity=None, auxiliary_room=None, fans={}, fan_controls={},
                      head_comfort_fan_mode="medium")
        self.head = cfg.heads["guest"]
        for probe in cfg.zones["guest"].probes:
            old = self.hass.states.get(probe.entity_id)
            self.hass.states.async_set(probe.entity_id, str(temp), dict(old.attributes))
        self.report("off", fan_mode=fan, fan_modes=list(modes), temperature=72)
        self.hass.services.async_register("climate", "set_fan_mode", self.handle)
        return await self.runtime(cfg=cfg)

    def report(self, mode, **attrs):
        old = self.hass.states.get(self.head)
        self.hass.states.async_set(self.head, mode, {**old.attributes, **attrs})

    def blower_calls(self):
        return [data for domain, service, data in self.calls
                if domain == "climate" and service == "set_fan_mode"]

    async def test_live_cooling_selects_exact_medium_once_after_target_acknowledgement(self):
        runtime, switch = await self.setup_head()
        runtime.async_start()
        await switch.async_turn_on()
        await self.until(self.blower_calls)
        self.assertEqual(self.hass.states.get(self.head).state, "cool")
        self.assertEqual(self.hass.states.get(self.head).attributes["temperature"], 72)
        self.report("cool", fan_mode="auto")
        await asyncio.sleep(.15)
        self.assertEqual(self.blower_calls(), [{"entity_id": self.head, "fan_mode": "medium"}])
        self.assertTrue(switch.is_on)
        await switch.async_turn_off()
        await self.until(lambda: self.hass.states.get(self.head).state == "off")
        self.assertEqual(len(self.blower_calls()), 1)

    async def test_optional_failure_leaves_heating_running_without_retry(self):
        runtime, switch = await self.setup_head(temp=71)
        async def fail(call):
            self.calls.append((call.domain, call.service, dict(call.data)))
            raise RuntimeError("Synthetic blower failure")
        self.hass.services.async_register("climate", "set_fan_mode", fail)
        runtime.async_start()
        await switch.async_turn_on()
        await self.until(self.blower_calls)
        await asyncio.sleep(.15)
        self.assertEqual(len(self.blower_calls()), 1)
        self.assertEqual(self.hass.states.get(self.head).state, "heat")
        self.assertEqual(runtime.fault_count, 0)
        self.assertTrue(switch.is_on)

    async def test_missing_medium_does_not_fall_back_to_middle(self):
        runtime, switch = await self.setup_head(modes=("auto", "high", "middle"))
        runtime.async_start()
        await switch.async_turn_on()
        await self.until(lambda: self.hass.states.get(self.head).state == "cool")
        await asyncio.sleep(.15)
        self.assertFalse(self.blower_calls())

    async def test_dispatch_requires_same_run_target_capability_and_baseline(self):
        runtime, _ = await self.setup_head()
        await self.claim(runtime)
        for mode, changes in (("off", {}), ("heat", {}), ("cool", {"temperature": 71}),
                              ("cool", {"fan_mode": "auto"}), ("cool", {"restored": True}),
                              ("cool", {"fan_modes": ["auto", "high"]}), ("cool", {"supported_features": 1})):
            attrs = {"fan_mode": "high", "fan_modes": ["high", "auto", "medium"],
                     "temperature": 72, "restored": False, **changes}
            self.report(mode, **attrs)
            with self.subTest(mode=mode, changes=changes), self.assertRaises(HAActivationDeferred):
                await asyncio.to_thread(runtime.api.set_comfort_blower, self.head, "cool", 72, "high")
        self.assertFalse(self.blower_calls())

    async def test_trial_owns_blower_and_unscoped_writes_still_fail(self):
        runtime, _ = await self.setup_head()
        await self.claim(runtime)
        self.report("cool")
        with self.assertRaises(HAActivationDeferred):
            await asyncio.to_thread(runtime.api.service, "climate", "set_fan_mode",
                                    entity_id=self.head, fan_mode="medium")
        manager = runtime.head_fan_trials
        manager.trial = SimpleNamespace(entity_id=self.head, stage="enrolled")
        try:
            await asyncio.to_thread(runtime.api.set_comfort_blower, self.head, "cool", 72, "high")
        finally:
            manager.trial = None
        self.assertFalse(self.blower_calls())
