"""Synthetic 527K events with real HA registries. No broker, device or guard writes."""
import asyncio
from datetime import datetime, timedelta, timezone
import tempfile
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.house_climate.controller.bindings import PowerBindings
from custom_components.house_climate.power_guard import HeaterPowerGuard
from custom_components.house_climate.dyson_shadow import DysonShadow, UnverifiedEvent

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
TOPIC = "527K/example/status/current"
OFF = ("OFF", "OFF", "OFF")
REPORT = {"msg": "CURRENT-STATE", "product-state": dict(zip(("fpwr", "hmod", "hsta"), OFF))}


class ShadowFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.hass = HomeAssistant(directory)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        await self.hass.config_entries.async_initialize()
        dr.async_setup(self.hass)
        await dr.async_load(self.hass)
        await er.async_load(self.hass, load_empty=True)
        self.owner, heater = self.entity("hass_dyson", "climate", "527K", "example")
        _, meter = self.entity("meter", "sensor", "meter", "watts")
        self.bindings = PowerBindings(
            heater=heater, heater_power=meter, heater_switch="switch.synthetic", supply_profile="wall_relay",
            battery=None, circuit_power=None, input_power=None, output_power=None, heater_current=None,
            wall_phase_a_voltage=None, wall_phase_b_voltage=None,
        )
        self.entry = Mock()
        self.provider = SimpleNamespace(
            serial_number="example", mqtt_prefix="527K", connection_type="local_only",
            connection_status="Local", add_message_callback=Mock(), remove_message_callback=Mock(),
            add_connection_callback=Mock(), remove_connection_callback=Mock(),
        )
        self.coordinator = SimpleNamespace(device=self.provider)
        self.hass.data["hass_dyson"] = {self.owner.entry_id: self.coordinator}
        self.climate("off", "off")
        self.meter("0")
        self.enterContext(patch("custom_components.house_climate.dyson_shadow.utcnow", return_value=NOW))

    async def asyncTearDown(self):
        await self.hass.async_stop()

    def entity(self, platform, domain, model, serial):
        entry = ConfigEntry(
            version=1, minor_version=1, domain=platform, entry_id=platform, title="Synthetic",
            data={}, options={}, source="user", unique_id=serial, state=ConfigEntryState.LOADED,
            discovery_keys=MappingProxyType({}), subentries_data=None,
        )
        self.hass.config_entries._entries[entry.entry_id] = entry
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(platform, serial)}, model=model)
        entity = er.async_get(self.hass).async_get_or_create(
            domain, platform, f"{serial}_{domain}", suggested_object_id=serial,
            config_entry=entry, device_id=device.id)
        return entry, entity.entity_id

    def climate(self, mode, action, stamp=NOW, **attrs):
        entity = self.bindings.heater
        self.hass.states.async_set(entity, mode, {"hvac_action": action, **attrs})
        self.hass.states.get(entity).last_reported = stamp

    def meter(self, value, stamp=NOW, unit="W", **attrs):
        entity = self.bindings.heater_power
        self.hass.states.async_set(entity, value, {"unit_of_measurement": unit, **attrs})
        self.hass.states.get(entity).last_reported = stamp

class ShadowTests(ShadowFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service = self.enterContext(patch.object(type(self.hass.services), "async_call"))

    async def asyncTearDown(self):
        self.service.assert_not_called()
        await super().asyncTearDown()

    def start(self, *, frames=False, **options):
        if frames:
            self.read = Mock(return_value=(1, "Local", NOW, *OFF))
            self.close = Mock()
            self.provider.open_heater_frames = Mock(return_value=(self.read, self.close))
        shadow = DysonShadow(self.hass, self.entry, self.bindings, max_age=35, **options)
        self.addCleanup(shadow.close)
        return shadow

    async def test_disabled_by_default_and_refuses_fallback_routes(self):
        self.assertIsNone(self.start(frames=True).snapshot())
        for route in ("local_cloud_fallback", "cloud_only"):
            self.provider.connection_type = route
            self.assertIsNone(self.start(enabled=True).snapshot())
        self.provider.open_heater_frames.assert_not_called()
        self.provider.add_message_callback.assert_not_called()

    async def test_stock_callback_can_never_supply_native_proof(self):
        shadow = self.start(enabled=True)
        callback = self.provider.add_message_callback.call_args.args[0]
        await asyncio.to_thread(callback, TOPIC, REPORT)
        callback(TOPIC, REPORT)
        sample = shadow.snapshot(dispatched_at=NOW - timedelta(seconds=6))
        self.assertEqual(sample.unverified_event, UnverifiedEvent("CURRENT-STATE", *OFF))
        self.assertIsNone(sample.native)
        self.assertIsNone(sample.climate_matches)
        self.assertIsNone(sample.load_matches)
        self.assertEqual(sample.frame_timing, "timeout")
        self.assertNotIn("example", repr(sample))
        self.assertIsNone(shadow.snapshot(now=NOW + timedelta(seconds=36)).unverified_event)
        self.provider.add_connection_callback.call_args.args[0]()
        self.assertIsNone(shadow.snapshot().unverified_event)

    async def test_only_sanitized_changes_from_bound_topic(self):
        shadow = self.start(enabled=True)
        callback = self.provider.add_message_callback.call_args.args[0]
        callback("527K/wrong/status/current", REPORT)
        callback(TOPIC, {"msg": "STATE-SET", "product-state": REPORT["product-state"]})
        self.assertIsNone(shadow.snapshot().unverified_event)
        change = {"msg": "STATE-CHANGE", "product-state": {"fpwr": ["OFF", "ON"],
                  "hmod": "private", "other": "private"}}
        callback(TOPIC, change)
        change["product-state"]["fpwr"][1] = "OFF"
        sample = shadow.snapshot()
        self.assertEqual(sample.unverified_event, UnverifiedEvent("STATE-CHANGE", "ON", None, None))
        self.assertNotIn("private", repr(sample))
        self.assertIsNone(sample.native)
        self.provider.connection_status = "Disconnected"
        self.assertIsNone(shadow.snapshot().unverified_event)

    async def test_off_fan_idle_and_active_heat_with_watts(self):
        shadow = self.start(enabled=True, frames=True)
        for fields, mode, action, watts in (
            (OFF, "off", "off", "0"),
            (("ON", "OFF", "OFF"), "fan_only", "fan", "0.025"),
            (("ON", "HEAT", "OFF"), "heat", "idle", "0.04"),
            (("ON", "HEAT", "HEAT"), "heat", "heating", "1.2"),
        ):
            with self.subTest(mode=mode, action=action):
                self.read.return_value = (1, "Local", NOW, *fields)
                self.climate(mode, action)
                self.meter(watts, unit="kW")
                sample = shadow.snapshot()
                self.assertEqual(sample.native, (mode, action))
                self.assertIs(sample.climate_matches, True)
                self.assertIs(sample.load_matches, True)
                self.assertEqual(sample.watts, float(watts) * 1000)
        self.climate("heat", "idle")
        self.meter("0")
        self.assertIs(shadow.snapshot().climate_matches, False)
        self.assertIs(shadow.snapshot().load_matches, False)

    async def test_timing_never_confirms_a_command_or_hides_contradiction(self):
        shadow = self.start(enabled=True, frames=True)
        self.meter("100")
        for seconds, timing in ((-1, "timeout"), (0, "timeout"), (1, "in_window"),
                                (5, "in_window"), (5.1, "late"), (30, "late")):
            self.read.return_value = (1, "Local", NOW + timedelta(seconds=seconds), *OFF)
            sample = shadow.snapshot(now=NOW + timedelta(seconds=31), dispatched_at=NOW)
            self.assertEqual(sample.frame_timing, timing)
            self.assertFalse(sample.load_matches)
            self.assertFalse(hasattr(sample, "outcome"))
        self.read.return_value = None
        self.assertEqual(shadow.snapshot(dispatched_at=NOW).frame_timing, "pending")
        self.assertIsNone(shadow.snapshot().native)
        self.assertIsNone(shadow.snapshot().load_matches)

    async def test_expiry_and_bad_evidence_are_independent(self):
        shadow = self.start(enabled=True, frames=True)
        later = NOW + timedelta(seconds=36)
        self.assertEqual(shadow.snapshot(now=later).native_age, 36)
        self.assertIsNone(shadow.snapshot(now=later).native)
        for attrs in (dict(restored=True), dict(assumed_state=True), dict(stamp=later),
                      dict(stamp=NOW - timedelta(seconds=36))):
            self.climate("off", "off", **attrs)
            self.meter("0", **attrs)
            sample = shadow.snapshot()
            self.assertIsNone(sample.climate_matches)
            self.assertIsNone(sample.load_matches)
        for value, unit in (("NaN", "W"), ("-1", "W"), ("0", "V"), ("unknown", "W")):
            self.meter(value, unit=unit)
            self.assertIsNone(shadow.snapshot().watts)
        for frame in ((2, "Cloud", NOW, *OFF), (2, "Local", later, *OFF),
                      (2, "Local", NOW, "OFF", "HEAT", "OFF")):
            self.read.return_value = frame
            self.assertIsNone(shadow.snapshot().native)

    async def test_provider_replacement_and_late_callback(self):
        shadow = self.start(enabled=True, frames=True)
        callback = self.provider.add_message_callback.call_args.args[0]
        self.coordinator.device = SimpleNamespace(**vars(self.provider))
        self.assertIsNone(shadow.snapshot())
        self.provider.remove_message_callback.assert_called_once_with(callback)
        self.close.assert_called_once()
        callback(TOPIC, REPORT)
        self.assertIsNone(shadow.snapshot())
        self.read.assert_not_called()

    async def test_unload_from_either_side_detaches_once(self):
        shadow = self.start(enabled=True, frames=True)
        await self.owner._async_process_on_unload(self.hass)
        self.assertIsNone(shadow.snapshot())
        self.entry.async_on_unload.call_args.args[0]()
        self.provider.remove_message_callback.assert_called_once()
        self.provider.remove_connection_callback.assert_called_once()
        self.close.assert_called_once()

    async def test_guard_can_see_off_before_a_single_native_report(self):
        guard = HeaterPowerGuard(self.hass, self.bindings, live=False, entry_id="example",
                                 notify=Mock(), wall_clock=lambda: NOW.timestamp())
        dispatched = NOW - timedelta(seconds=2)
        guard._off_request_wall = dispatched.timestamp()
        shadow = self.start(enabled=True, frames=True)
        self.read.return_value = None
        self.assertTrue(guard._heater_off(fresh=True))
        self.assertIs(guard._heater_meter_stopped(), True)
        sample = shadow.snapshot(dispatched_at=dispatched)
        self.assertEqual(sample.frame_timing, "pending")
        self.assertEqual(sample.climate_timing, "in_window")
        self.assertEqual(sample.meter_timing, "in_window")
        self.assertIsNone(sample.native)
        self.read.return_value = (2, "Local", NOW, *OFF)
        self.meter("0", stamp=dispatched)
        self.assertIsNone(guard._heater_meter_stopped())
        sample = shadow.snapshot(dispatched_at=dispatched)
        self.assertEqual(sample.meter_timing, "pending")
        self.assertEqual(sample.frame_timing, "in_window")
        self.meter("100")
        self.assertIs(guard._heater_meter_stopped(), False)
        self.assertIs(shadow.snapshot().load_matches, False)
        self.assertFalse(guard._off_confirmed)
        self.assertEqual(guard._off_request_wall, dispatched.timestamp())

    async def test_mismatched_device_and_changed_meter_are_rejected(self):
        self.provider.serial_number = "other"
        self.assertIsNone(self.start(enabled=True).snapshot())
        self.provider.add_message_callback.assert_not_called()
        self.provider.serial_number = "example"
        shadow = self.start(enabled=True, frames=True)
        er.async_get(self.hass).async_remove(self.bindings.heater_power)
        self.assertIsNone(shadow.snapshot())
        self.close.assert_called_once()

    async def test_mqtt_thread_wakes_waiter_and_bursts_coalesce(self):
        shadow = self.start(enabled=True)
        receive = self.provider.add_message_callback.call_args.args[0]
        waiter = asyncio.create_task(shadow.next_snapshot(timeout=1))
        await asyncio.to_thread(receive, TOPIC, REPORT)
        self.assertEqual((await waiter).unverified_event.fpwr, "OFF")
        for _ in range(100):
            receive(TOPIC, REPORT)
        receive(TOPIC, {"msg": "STATE-CHANGE", "product-state": {"fpwr": ["OFF", "ON"]}})
        self.assertEqual((await shadow.next_snapshot(timeout=1)).unverified_event.fpwr, "ON")
        with self.assertRaises(TimeoutError):
            await shadow.next_snapshot(timeout=.01)

    async def test_disconnect_fences_queued_notifications_and_unload_wakes_waiter(self):
        shadow = self.start(enabled=True)
        self.provider.add_message_callback.call_args.args[0](TOPIC, REPORT)
        self.provider.add_connection_callback.call_args.args[0]()
        self.assertIsNone((await shadow.next_snapshot(timeout=1)).unverified_event)
        with self.assertRaises(TimeoutError):
            await shadow.next_snapshot(timeout=.01)
        waiter = asyncio.create_task(shadow.next_snapshot(timeout=1))
        await asyncio.sleep(0)
        shadow.close()
        self.assertIsNone(await waiter)

    async def test_guard_is_the_only_off_writer_during_shadow_replay(self):
        # Exercise the existing guard's real dispatch path against a synthetic HA
        # service. Compress only its sleep budget. Report timestamps use the
        # production five-second window and the simulated wall clock below.
        for case, expected in (("timely", True), ("no_frame", True), ("timeout", False),
                               ("late", False), ("contradiction", False), ("reload", True)):
            with self.subTest(case=case):
                self.climate("heat", "heating")
                self.meter("1200")
                clock = NOW
                guard = HeaterPowerGuard(
                    self.hass, self.bindings, live=True, entry_id="example",
                    notify=Mock(), wall_clock=lambda: clock.timestamp())
                shadow = self.start(enabled=True, frames=True)
                self.read.return_value = None

                def report(seconds):
                    nonlocal clock
                    clock = NOW + timedelta(seconds=seconds)
                    self.climate("off", "off", stamp=clock)
                    self.meter("1200" if case == "contradiction" else "0", stamp=clock)
                    if case != "no_frame":
                        self.read.return_value = (1, "Local", clock, *OFF)

                async def service(*args, **kwargs):
                    if case == "reload":
                        self.entry.async_on_unload.call_args.args[0]()
                    if case not in ("timeout", "late"):
                        report(1)

                with (patch.object(type(self.hass.services), "async_call", side_effect=service) as send,
                      patch.object(guard, "_publish")):
                    stopped = await guard._off_ack(.15, require_meter=True)
                    self.assertIs(stopped, expected)
                    if not stopped:
                        clock = NOW + timedelta(seconds=5)
                    if case == "late":
                        report(6)
                    sample = shadow.snapshot(now=clock, dispatched_at=NOW)
                    if case == "reload":
                        self.assertIsNone(sample)
                    elif case == "timeout":
                        self.assertEqual(sample.frame_timing, "timeout")
                    elif case == "no_frame":
                        self.assertIsNone(sample.native)
                        self.assertEqual(sample.climate_timing, "in_window")
                    elif case == "late":
                        self.assertEqual(sample.frame_timing, "late")
                    else:
                        self.assertIs(sample.climate_matches, True)
                        self.assertIs(sample.load_matches, case != "contradiction")
                    self.assertIs(guard._off_confirmed, expected)
                    send.assert_awaited_once_with(
                        "climate", "set_hvac_mode",
                        {"entity_id": self.bindings.heater, "hvac_mode": "off"}, blocking=True)
                shadow.close()
