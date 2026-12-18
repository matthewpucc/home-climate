"""Ordinary overnight calls should let the head regulate near the room target."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest

from house_climate.bindings import example_bindings
from house_climate.cadence import DecisionCadence
from house_climate.config import Config, Profile, Settings
from house_climate.house_policy import house_configuration
from house_climate.policy import Policy
from tests.test_rooms import states


class HouseComfortTests(unittest.TestCase):
    def setUp(self):
        self.cfg = house_configuration(bindings=example_bindings())
        self.settings = Settings.read({}, self.cfg)
        self.start = datetime(2026, 11, 12, 9, tzinfo=timezone.utc)
        self.head = self.cfg.heads["primary"]

    def tick(self, policy, seconds, temp, *, mode="off", onboard=70):
        now = self.start + timedelta(seconds=seconds)
        data = states(self.cfg, {"primary": temp}, now)
        data[self.head]["state"] = mode
        data[self.head]["attributes"].update(current_temperature=onboard, target_temp_step=.5)
        return policy.decide(data, now, self.settings, monotonic_now=seconds)

    def test_sleep_and_held_targets_ignore_onboard_bias_in_both_directions(self):
        self.assertEqual(self.cfg.head_comfort_fan_mode, "medium")
        self.assertEqual(Config.from_dict(self.cfg.to_dict()).to_dict(), self.cfg.to_dict())
        for target in (68, 70.5):
            if target != 68:
                self.settings.room_profiles["primary"] = Profile(target_f=target, half_band_f=1,
                                                                fan_percentage=40)
            for mode, temp, onboard in (("cool", target + 2, 64), ("heat", target - 1.5, 76)):
                with self.subTest(mode=mode, target=target):
                    plan = self.tick(Policy(self.cfg), 0, temp, onboard=onboard)
                    self.assertEqual(plan.mode, mode)
                    self.assertEqual(plan.head_targets_f["primary"], target)
                    self.assertEqual(plan.head_call_targets_f["primary"], target)
                    self.assertEqual(plan.fans[example_bindings().fans["primary"]], 60 if target == 68 else 40)

    def test_overshoot_back_inside_band_drops_unserved_reversal(self):
        self.settings.room_profiles["primary"] = Profile(target_f=70, half_band_f=1)
        for first, other, sign in (("cool", "heat", 1), ("heat", "cool", -1)):
            with self.subTest(first=first):
                policy = Policy(self.cfg)
                self.assertEqual(self.tick(policy, 0, 70 + 2 * sign).mode, first)
                self.assertEqual(self.tick(policy, 1080, 70, mode=first).mode, "off")
                for at in (1440, 1620):
                    held = self.tick(policy, at, 70 - 1.2 * sign)
                    self.assertEqual(held.mode, "off")
                    self.assertEqual(held.mode_hold_remaining_seconds, 1740 - at)
                # Still shy of target, but back inside the starting edge.
                recovered = self.tick(policy, 1740, 70 - .7 * sign)
                self.assertFalse(recovered.room_targets["primary"][other + "_requested"])
                self.assertEqual(recovered.mode, "off")
                self.assertIsNone(policy.candidate)
                self.assertEqual(self.tick(policy, 1830, 70 - 1.2 * sign).mode, "off")
                self.assertEqual(self.tick(policy, 2130, 70 - 1.2 * sign).mode, other)
                self.assertEqual(self.tick(policy, 2220, 70 - .7 * sign, mode=other).mode, other)

    def test_maintenance_still_stops_at_opposite_edge_and_requires_rearm(self):
        cadence = DecisionCadence(self.cfg)
        self.assertIn("primary", self.tick(cadence, 0, 70).head_targets_f)
        stopped = self.tick(cadence, 15, 67, mode="cool")
        self.assertNotIn("primary", stopped.head_call_targets_f)
        self.assertEqual(stopped.head_constraints["primary"]["cool"]["kind"], "comfort_limit")
        self.assertIn(("primary", "cool"), cadence.policy.head_guard.cutoffs)
        self.tick(cadence, 30, 67.4)
        self.assertIn(("primary", "cool"), cadence.policy.head_guard.cutoffs)
        self.tick(cadence, 45, 67.5)
        self.assertNotIn(("primary", "cool"), cadence.policy.head_guard.cutoffs)

    def test_protection_keeps_forceful_calls_and_bypasses_comfort_wait(self):
        for start, trip, mode in ((70, 64, "heat"), (66.5, 81, "cool")):
            with self.subTest(mode=mode):
                policy = Policy(self.cfg)
                self.assertNotEqual(self.tick(policy, 0, start).mode, mode)
                plan = self.tick(policy, 90, trip)
                self.assertEqual(plan.mode, mode)
                self.assertEqual(plan.head_protections["primary"]["kind"], "emergency")
                self.assertEqual(plan.head_call_targets_f["primary"], 75 if mode == "heat" else 65)

    def test_maintenance_drops_reserved_setpoint_when_reserve_clears(self):
        cadence = DecisionCadence(self.cfg)
        reserve = self.tick(cadence, 0, 65.8)
        self.assertEqual(reserve.head_call_targets_f["primary"], 75)
        ordinary = self.tick(cadence, 15, 66.8, mode="heat")
        self.assertNotIn("primary", ordinary.head_protections)
        self.assertEqual(ordinary.head_call_targets_f["primary"], 68)

    def test_invalid_equipment_settings_fail_validation(self):
        for name, value in (("head_comfort_fan_mode", " "), ("head_protection_call_offset_f", True),
                            ("comfort_switch_confirmation_seconds", -1)):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                replace(self.cfg, **{name: value}).validate()
