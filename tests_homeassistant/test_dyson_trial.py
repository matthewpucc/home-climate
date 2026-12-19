"""The local observer has no equipment authority, including during a cold start."""
import asyncio
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import voluptuous as vol

from custom_components.house_climate import dyson_trial as trial
from custom_components.house_climate.const import DOMAIN
from custom_components.house_climate.power_guard import HeaterPowerGuard
from tests_homeassistant.test_dyson_shadow import NOW, REPORT, TOPIC, ShadowFixture


class TrialTests(ShadowFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.version = self.enterContext(patch.object(
            trial, "async_get_loaded_integration", return_value=SimpleNamespace(version="0.40.1")))
        self.enterContext(patch.object(trial, "utcnow", return_value=NOW))
        self.hass.auth = SimpleNamespace(async_get_user=AsyncMock(
            side_effect=lambda key: SimpleNamespace(is_admin=key == "admin")))
        self.runtime = SimpleNamespace(power_bindings=self.bindings, stop_event=asyncio.Event(),
            status={"power_guard": {"latched": True, "blocked": True, "power_cut_confirmed": True,
                    "manual_recovery_required": True, "supervised_recovery": {"status": "idle"}}})
        self.hass.data[DOMAIN] = self.runtime
        self.unload = []
        self.entry.async_on_unload.side_effect = self.unload.append
        self.calls = []
        for domain, service in (("climate", "set_hvac_mode"), ("switch", "turn_on"),
                                ("switch", "turn_off"), ("homeassistant", "reload_config_entry")):
            self.hass.services.async_register(domain, service, self.record)
        trial.register(self.hass, self.entry, self.runtime)

    async def record(self, call):
        self.calls.append((call.domain, call.service))
        if call.domain == "switch" and call.service == "turn_off":
            self.hass.states.async_set(self.bindings.heater_switch, "off", timestamp=self.wall)

    async def asyncTearDown(self):
        while self.unload:
            self.unload.pop()()
        await asyncio.sleep(0)
        await super().asyncTearDown()

    async def action(self, operation, user="admin", parent=None, **extra):
        return await self.hass.services.async_call(
            DOMAIN, trial.SERVICE, {"operation": operation, **extra}, blocking=True,
            context=Context(user_id=user, parent_id=parent), return_response=True)

    async def transition(self, *states):
        for state in states:
            self.owner._async_set_state(self.hass, state, None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    async def deliver(self, payload=REPORT):
        receive = self.provider.add_message_callback.call_args.args[0]
        await asyncio.to_thread(receive, TOPIC, payload)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    async def test_opt_in_admin_only_strict_schema_and_no_side_effects(self):
        self.assertFalse((await self.action("status"))["active"])
        for user, parent in (("other", None), (None, None), ("admin", "script")):
            with self.assertRaises(HomeAssistantError):
                await self.action("start", user=user, parent=parent)
        for operation, data in (("arm", {}), ("start", {"hours": 48}), ("start", {"restore": True})):
            with self.assertRaises(vol.Invalid):
                await self.action(operation, **data)
        self.version.return_value.version = "0.41.0"
        with self.assertRaisesRegex(HomeAssistantError, "reviewed"):
            await self.action("start")
        self.runtime.power_bindings = None
        with self.assertRaisesRegex(HomeAssistantError, "watt meter"):
            await self.action("start")
        self.runtime.stop_event.set()
        with self.assertRaisesRegex(HomeAssistantError, "unavailable"):
            await self.action("start")
        self.provider.add_message_callback.assert_not_called()
        self.assertFalse(self.calls)

    async def test_wait_through_retries_one_deadline_then_attach_and_stop(self):
        await self.transition(ConfigEntryState.SETUP_RETRY)
        self.hass.states.async_set(self.bindings.heater, "unavailable")
        self.hass.states.async_set(self.bindings.heater_power, "unavailable")
        initial = await self.action("start")
        self.assertEqual(initial["status"], "waiting_for_provider")
        self.assertTrue(initial["guard_latched"])
        self.assertTrue(initial["power_cut_confirmed"])
        self.assertIsNone(initial["latest"])
        self.assertEqual(initial["expires_at"], (NOW + timedelta(hours=24)).isoformat())
        await self.transition(ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.SETUP_RETRY)
        self.provider.add_message_callback.assert_not_called()
        waiting = await self.action("start")
        self.assertEqual(initial["expires_at"], waiting["expires_at"])
        self.assertEqual(waiting["last_provider_setup_attempt_at"], NOW.isoformat())
        await self.transition(ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.LOADED)
        self.climate("off", "off")
        self.meter("1")
        await self.deliver()
        result = await self.action("start")
        self.provider.add_message_callback.assert_called_once()
        self.assertEqual(result["expires_at"], initial["expires_at"])
        self.assertEqual(result["status"], "listening")
        self.assertEqual(result["updates"], 1)
        self.assertEqual(result["latest"]["unverified_event"]["fpwr"], "OFF")
        self.assertIsNone(result["latest"]["native"])
        self.assertIsNone(result["latest"]["native_matches_load"])
        self.assertEqual(result["latest"]["watts"], 1)
        self.assertTrue(result["manual_recovery_required"])
        self.assertFalse((await self.action("stop"))["active"])
        await self.deliver()
        self.assertNotIn("recent", await self.action("status"))
        self.provider.remove_message_callback.assert_called_once()
        self.assertFalse(self.calls)

    async def test_sanitized_history_bounded_and_never_native_on_stock(self):
        await self.action("start")
        for _ in range(trial.RECENT_LIMIT + 3):
            await self.deliver({"msg": "STATE-CHANGE", "private": "secret",
                                "product-state": {"fpwr": ["OFF", "ON"], "hmod": "secret"}})
        response = await self.action("status")
        self.assertEqual(len(response["recent"]), trial.RECENT_LIMIT)
        self.assertGreater(response["updates"], trial.RECENT_LIMIT)
        for value in ("example", "secret", "sensor.", "climate.", "status/current"):
            self.assertNotIn(value, json.dumps(response))
        self.provider.connection_status = "Disconnected"
        self.provider.add_connection_callback.call_args.args[0]()
        self.assertIsNone((await self.action("status"))["latest"]["unverified_event"])
        self.assertFalse(self.calls)

    async def test_expiry_detaches_even_with_no_events_and_no_automatic_restart(self):
        with patch.object(trial, "TRIAL_SECONDS", .04):
            await self.action("start")
            await asyncio.sleep(.08)
        self.provider.remove_message_callback.assert_called_once()
        self.assertEqual((await self.action("status"))["status"], "expired")
        await self.transition(ConfigEntryState.LOADED)
        self.provider.add_message_callback.assert_called_once()
        await self.transition(ConfigEntryState.SETUP_RETRY)
        with patch.object(trial, "TRIAL_SECONDS", .04):
            await self.action("start")
            await asyncio.sleep(.08)
        await self.transition(ConfigEntryState.LOADED)
        self.assertEqual((await self.action("status"))["status"], "expired")
        self.provider.add_message_callback.assert_called_once()
        self.assertFalse(self.calls)

    async def test_reload_on_either_side_ends_trial_even_during_setup_retry(self):
        await self.transition(ConfigEntryState.SETUP_RETRY)
        await self.action("start")
        await self.transition(ConfigEntryState.NOT_LOADED, ConfigEntryState.LOADED)
        self.assertFalse((await self.action("status"))["active"])
        self.provider.add_message_callback.assert_not_called()
        await self.action("start")
        await self.transition(ConfigEntryState.UNLOAD_IN_PROGRESS, ConfigEntryState.LOADED)
        self.assertFalse((await self.action("status"))["active"])
        self.provider.remove_message_callback.assert_called_once()
        await self.action("start")
        while self.unload:
            self.unload.pop()()
        self.assertFalse((await self.action("status"))["active"])
        self.assertEqual(self.provider.remove_message_callback.call_count, 2)
        self.assertFalse(self.calls)

    async def test_route_and_registry_changes_fail_closed(self):
        self.provider.connection_type = "local_cloud_fallback"
        self.assertFalse((await self.action("start"))["active"])
        self.provider.add_message_callback.assert_not_called()
        self.provider.connection_type = "local_only"
        await self.action("start")
        er.async_get(self.hass).async_remove(self.bindings.heater_power)
        await self.hass.async_block_till_done()
        self.assertFalse((await self.action("status"))["active"])
        self.provider.remove_message_callback.assert_called_once()
        self.assertFalse(self.calls)

    async def report(self, seconds, entity, value, **attributes):
        self.wall = NOW.timestamp() + seconds
        if entity == self.bindings.heater_switch:
            attributes["device_report"] = {"state": value, "reported_at": (NOW + timedelta(seconds=seconds)).isoformat()}
        self.hass.states.async_set(entity, value, attributes, timestamp=self.wall, force_update=True)
        await self.hass.async_block_till_done()

    async def prepare_recovery(self):
        """Use the real wall guard and synthetic HA state, with a prior cutoff."""
        await self.transition(ConfigEntryState.SETUP_RETRY)
        b = self.bindings
        self.wall = NOW.timestamp()
        def clock():
            return NOW + timedelta(seconds=self.wall - NOW.timestamp())
        self.enterContext(patch.object(trial, "utcnow", side_effect=clock))
        self.enterContext(patch("custom_components.house_climate.dyson_shadow.utcnow", side_effect=clock))
        await self.report(0, b.heater_switch, "off")
        await self.report(0, b.heater, "unavailable")
        await self.report(0, b.heater_power, "unavailable")
        guard = self.guard = HeaterPowerGuard(
            self.hass, b, live=True, entry_id="trial", notify=Mock(),
            clock=lambda: self.wall - NOW.timestamp(), wall_clock=lambda: self.wall)
        self.addAsyncCleanup(guard.async_close)
        guard._manual_recovery_required = guard._latched = guard._shutdown_fault = True
        guard._cut_owned = guard._blocked = True
        guard._manual_recovery_wall = guard._cut_request_wall = self.wall - 1
        guard._tripped_at, guard._trip_wall = -600, self.wall - 600
        guard._store = Mock(async_save=AsyncMock())
        guard._store.async_load = AsyncMock(side_effect=lambda: guard._store.async_save.await_args.args[0])
        self.enterContext(patch("custom_components.house_climate.power_guard.OFF_ACK_SECONDS", .03))
        guard.wall_controller_snapshot = lambda: (False, 0, 0)
        guard.async_start()
        await self.hass.async_block_till_done()
        self.runtime.status["power_guard"] = guard.diagnostics
        result = await self.action("start")
        self.assertEqual(result["status"], "waiting_for_provider")
        self.assertTrue(result["manual_recovery_required"])
        self.assertTrue(guard.diagnostics["latched"])
        self.assertFalse(self.calls)
        # Only an explicit, independently supervised guard action opens the window.
        await guard.async_supervised_recovery(
            confirm=True, operator_present=True, local_cutoff_available=True)
        self.runtime.status["power_guard"] = guard.diagnostics
        self.assertEqual((await self.action("status"))["supervised_recovery"], "armed")
        self.assertFalse(self.calls)
        await self.report(1, b.heater_switch, "on")
        await self.report(3, b.heater_power, "2", unit_of_measurement="W")

    async def test_slow_boot_at_70_seconds_then_ack_and_safe_interval(self):
        await self.prepare_recovery()
        b, guard = self.bindings, self.guard
        await self.report(65, b.heater_power, "2", unit_of_measurement="W")
        self.assertTrue(guard.blocked)
        with self.assertRaisesRegex(RuntimeError, "verified feedback"):
            await guard.async_acknowledge_emergency()
        await self.transition(ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.LOADED)
        await self.deliver()
        # The unverified MQTT hint cannot substitute for a fresh HA Off report.
        self.assertTrue((await self.action("status"))["active"])
        with self.assertRaisesRegex(RuntimeError, "verified feedback"):
            await guard.async_acknowledge_emergency()
        await self.report(70, b.heater, "off", hvac_action="off")
        await asyncio.sleep(.16)
        self.runtime.status["power_guard"] = guard.diagnostics
        observation = await self.action("status")
        self.assertEqual(observation["supervised_recovery"], "ready")
        self.assertEqual(observation["last_startup"], {
            "relay_on_at": (NOW + timedelta(seconds=1)).isoformat(),
            "provider_loaded_seconds": 64, "low_watts_seconds": 2,
            "ha_off_seconds": 69, "callback_seconds": 64,
        })
        self.assertTrue(guard.blocked)
        self.assertTrue(await guard.async_acknowledge_emergency())
        guard._observe()
        self.assertFalse(guard.diagnostics["manual_recovery_required"])
        self.assertTrue(guard.diagnostics["latched"])
        await self.report(129, b.heater_power, "2", unit_of_measurement="W")
        guard._observe()
        self.assertTrue(guard.blocked)
        await self.report(131, b.heater_power, "2", unit_of_measurement="W")
        guard._observe()
        self.runtime.status["power_guard"] = guard.diagnostics
        self.assertFalse(guard.blocked)
        self.assertFalse((await self.action("status"))["guard_latched"])
        self.assertTrue((await self.action("status"))["active"])
        self.assertFalse(self.calls)

    async def test_wifi_reconnect_in_third_minute_can_be_acknowledged(self):
        await self.prepare_recovery()
        b = self.bindings
        await self.report(150, b.heater_power, "2", unit_of_measurement="W")
        await asyncio.sleep(.15)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "observing")
        self.assertTrue(self.guard.blocked)
        await self.transition(ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.LOADED)
        await self.report(160, b.heater, "off", hvac_action="off")
        await asyncio.sleep(.15)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "ready")
        self.assertEqual((await self.action("status"))["last_startup"]["ha_off_seconds"], 159)
        self.assertTrue(await self.guard.async_acknowledge_emergency())
        self.assertTrue(self.guard.diagnostics["latched"])
        self.assertFalse(self.calls)

    async def test_wifi_missing_at_three_minutes_low_watts_cannot_hold_power(self):
        await self.prepare_recovery()
        await self.report(179, self.bindings.heater_power, "2", unit_of_measurement="W")
        await asyncio.sleep(.15)
        self.assertEqual(self.guard.diagnostics["supervised_recovery"]["status"], "observing")
        self.assertFalse(self.calls)
        await self.report(180, self.bindings.heater_power, "2", unit_of_measurement="W")
        await asyncio.sleep(.2)
        self.runtime.status["power_guard"] = self.guard.diagnostics
        result = await self.action("status")
        self.assertTrue(result["active"])
        self.assertTrue(result["manual_recovery_required"])
        self.assertTrue(result["guard_latched"])
        self.assertEqual(result["supervised_recovery"], "failed")
        self.assertNotIn("ha_off_seconds", result["last_startup"])
        self.assertEqual(result["last_startup"]["relay_off_seconds"], 179)
        self.assertEqual(self.hass.states.get(self.bindings.heater_switch).state, "off")
        self.assertIn(("switch", "turn_off"), self.calls)
        self.assertNotIn(("switch", "turn_on"), self.calls)
        self.assertNotIn(("homeassistant", "reload_config_entry"), self.calls)
