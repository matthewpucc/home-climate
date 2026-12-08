"""Prove MQTT-shaped evidence is not inferred from HA state or idle heat."""
from datetime import datetime, timedelta, timezone
import unittest

from custom_components.house_climate.controller.device_io import ClimateDevice, Issue, Source
from custom_components.house_climate.dyson_feedback import decode_heater_report


NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)
TOPIC = "model/example-device/status/current"


def decode(fields, *, msg="CURRENT-STATE", **overrides):
    provenance = dict(topic=TOPIC, bound_status_topic=TOPIC, received_at=NOW,
                      retained=False, duplicate=False)
    return decode_heater_report({"msg": msg, "product-state": fields},
                                **(provenance | overrides))


class DysonFeedbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_native_off_report_keeps_original_timestamp(self):
        decoded = decode(dict(fpwr="OFF", hmod="OFF", hsta="OFF"))
        self.assertEqual(decoded.value, "off")
        self.assertIs(decoded.source, Source.DEVICE)
        self.assertEqual(decoded.observed_at, NOW)
        self.assertIsNone(decoded.changed_at)

        async def read():
            return decoded

        adapter = ClimateDevice(read, None, max_age=3, now=lambda: NOW + timedelta(seconds=1))
        self.assertTrue((await adapter.observe(timeout=1, device_only=True,
                                               after=NOW - timedelta(seconds=1))).ok)
        result = await adapter.observe(timeout=1, device_only=True, after=NOW)
        self.assertEqual(result.issues, (Issue.STALE_FEEDBACK,))

    async def test_idle_heat_and_fan_only_are_not_off(self):
        self.assertEqual(decode(dict(fpwr="ON", hmod="HEAT", hsta="OFF")).value, "heat")
        self.assertEqual(decode(dict(fpwr="ON", hmod="OFF", hsta="OFF")).value, "cool")

    async def test_conflicting_or_unknown_fields_are_not_proof(self):
        for fields in (dict(fpwr="OFF", hmod="HEAT", hsta="OFF"),
                       dict(fpwr="OFF", hmod="OFF", hsta="HEAT"),
                       dict(fpwr="ON", hmod="OFF", hsta="HEAT"),
                       dict(fpwr="OFF", hmod="OFF"), dict(fpwr=False, hmod="OFF", hsta="OFF"),
                       dict(fpwr=["ON", "OFF"], hmod="OFF", hsta="OFF")):
            with self.subTest(fields=fields):
                self.assertIsNone(decode(fields))

    async def test_no_patch_echo_retained_duplicate_or_wrong_device(self):
        off = dict(fpwr="OFF", hmod="OFF", hsta="OFF")
        for options in (dict(msg="STATE-CHANGE"), dict(msg="STATE-SET"),
                        dict(retained=True), dict(duplicate=True), dict(retained=None),
                        dict(topic="model/other-device/status/current"),
                        dict(received_at=NOW.replace(tzinfo=None))):
            with self.subTest(options=options):
                self.assertIsNone(decode(off, **options))
