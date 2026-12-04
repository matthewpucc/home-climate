"""Opt-in independent heater load evidence with BLUETTI reserve intact."""
from dataclasses import replace
import unittest
from unittest.mock import patch

from house_climate.bindings import BindingsError, HouseBindings, example_bindings
from tests import test_power_guard as fixture

B = fixture.B
power = fixture.power
METER = "sensor.shelly_heater_watts"


def profile(**changes):
    return replace(B, **({"supply_profile": "shelly_meter", "heater_power": METER,
                         "heater_current": None, "emergency_ac_fallback_enabled": True,
                         "emergency_ac_switch": B.ac_output_switch} | changes))


class ShellyProfileTests(unittest.TestCase):
    def test_profile_is_private_and_opt_in(self):
        raw = example_bindings().to_dict()
        self.assertNotIn("supply_profile", raw["power"])
        raw["power"] = profile().to_dict()
        self.assertEqual(HouseBindings.from_dict(raw).power, profile())
        for fields in ({"heater_power": None}, {"heater_switch": None},
                       {"emergency_ac_fallback_enabled": False},
                       {"ac_output_switch": "switch.other"}, {"supply_profile": True}):
            with self.subTest(fields=fields), self.assertRaises(BindingsError):
                profile(**fields)

    def test_bad_bluetti_watts_are_ignored_but_not_bad_reserve_or_meter(self):
        clock = fixture.Clock()
        states = fixture.measurements(clock, **{METER: (1, "W")})
        states.pop(B.output_power)
        states.pop(B.input_power)
        states[B.ac_output_switch]["attributes"] = {}
        self.assertTrue(power.evaluate_power(states, profile(), clock.wall).safe_to_rearm)
        self.assertIsNotNone(power.evaluate_power(states, B, clock.wall).issue)
        reading = power.evaluate_power(states, profile(), clock.wall)
        self.assertIsNone(reading.output_w)
        self.assertIsNone(reading.input_w)
        self.assertEqual(reading.supply_evidence, "dedicated_meter_report")
        states[B.battery]["state"] = "40"
        self.assertIn("40%", power.evaluate_power(states, profile(), clock.wall).issue)
        states[B.battery]["state"] = "80"
        states[METER]["attributes"]["assumed_state"] = True
        self.assertIsNotNone(power.evaluate_power(states, profile(), clock.wall).issue)


class ShellyCutoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_cloud_off_is_not_proof_after_failed_dedicated_cut(self):
        clock = fixture.Clock()
        hass = fixture.FakeHass(clock)
        hass.ignore_climate = True
        original_call = hass.services.async_call

        async def fail_dedicated_cut(domain, service, data, **kwargs):
            if (domain, service, data["entity_id"]) == ("switch", "turn_off", B.heater_switch):
                hass.calls.append((domain, service, data))
                return  # No physical relay update: the cut did not take.
            return await original_call(domain, service, data, **kwargs)

        hass.services.async_call = fail_dedicated_cut
        guard = power.HeaterPowerGuard(hass, profile(), live=True, entry_id="shelly",
                                        notify=lambda: None, wall_clock=lambda: clock.wall)
        hass.set(B.heater, "heat", {"hvac_action": "heating"})
        hass.set(METER, "1250", {"unit_of_measurement": "W"})
        with patch.object(power, "OFF_ACK_SECONDS", .1), patch.object(power, "SERVICE_TIMEOUT_SECONDS", .1):
            await guard._shed()
            self.assertEqual([(domain, action, data["entity_id"]) for domain, action, data in hass.calls], [
                ("climate", "set_hvac_mode", B.heater), ("switch", "turn_off", B.heater_switch),
                ("switch", "turn_off", B.ac_output_switch)])
            self.assertEqual(hass.data[B.ac_output_switch]["state"], "off")
            self.assertEqual(guard.diagnostics["emergency_ac_status"], "unconfirmed")
            self.assertFalse(guard.shutdown_confirmed)
            self.assertTrue(guard.blocked)
            hass.set(METER, "0", {"unit_of_measurement": "W", "restored": True})
            guard._observe()
            self.assertFalse(guard.shutdown_confirmed)
            hass.set(METER, "1", {"unit_of_measurement": "W"})
            guard._observe()
            self.assertTrue(guard.shutdown_confirmed)
            self.assertEqual(guard.diagnostics["emergency_ac_status"], "heater_load_stopped")
            self.assertTrue(guard.blocked)
            await guard._shed()
            self.assertEqual(len(hass.calls), 3)
            await guard.async_close()
            await hass.settle()
