from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.house_climate import device_io_adapters as adapters
from custom_components.house_climate.controller.device_io import Issue, Outcome, Source


class DeviceIOAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.instant = datetime(2026, 12, 8, tzinfo=timezone.utc)
        self.hass = SimpleNamespace(
            services=SimpleNamespace(has_service=Mock(return_value=True), async_call=AsyncMock()),
            states=Mock(),
        )

    def now(self):
        self.instant += timedelta(milliseconds=1)
        return self.instant

    async def test_matter_off_reads_native_instead_of_cached_state(self):
        with patch.object(adapters, "async_read_matter_switch",
                          new=AsyncMock(return_value="off")) as read:
            switch = adapters.cutoff_switch(self.hass, "switch.cutoff", max_age=5, now=self.now)
            result = await switch.request_off(timeout=1)
        self.assertTrue(result.ok)
        self.assertIs(result.observation.source, Source.DEVICE)
        read.assert_awaited_once_with(self.hass, "switch.cutoff")
        self.hass.services.async_call.assert_awaited_once_with(
            "switch", "turn_off", {"entity_id": "switch.cutoff"}, blocking=True)
        self.hass.states.get.assert_not_called()

    async def test_unavailable_service_does_not_call_native_or_ha(self):
        self.hass.services.has_service.return_value = False
        native = AsyncMock()
        climate = adapters.climate_device(self.hass, "climate.heater", max_age=5,
                                         verified_reader=native, now=self.now)
        result = await climate.request_off(timeout=1)
        self.assertIs(result.outcome, Outcome.NOT_SENT)
        self.assertEqual(result.issues, (Issue.SERVICE_UNAVAILABLE,))
        native.assert_not_awaited()
        self.hass.services.async_call.assert_not_awaited()

    async def test_raised_ha_call_is_possibly_dispatched_not_rejected(self):
        self.hass.services.async_call.side_effect = RuntimeError()
        native = AsyncMock()
        climate = adapters.climate_device(self.hass, "climate.heater", max_age=5,
                                         verified_reader=native, now=self.now)
        result = await climate.request_off(timeout=1, max_attempts=2)
        self.assertIs(result.outcome, Outcome.SENT_UNCONFIRMED)
        self.assertEqual(result.issues, (Issue.TRANSPORT_UNCERTAIN,))
        self.hass.services.async_call.assert_awaited_once_with(
            "climate", "set_hvac_mode", {"entity_id": "climate.heater", "hvac_mode": "off"},
            blocking=True)
        native.assert_not_awaited()

    async def test_meter_uses_original_report_timestamp_and_does_not_refresh_on_read(self):
        reported = self.instant
        changed = self.instant - timedelta(minutes=5)
        self.hass.states.get.return_value = SimpleNamespace(
            state="0.0", attributes={"unit_of_measurement": "W"}, last_reported=reported,
            last_changed=changed,
        )
        meter = adapters.power_meter(self.hass, "sensor.heater_watts", max_age=5, now=self.now)
        result = await meter.observe(timeout=1)
        self.assertTrue(result.ok)
        self.assertEqual(result.observation.value, 0.0)
        self.assertEqual(result.observation.observed_at, reported)
        self.assertEqual(result.observation.changed_at, changed)
        self.assertIs(result.observation.source, Source.ENTITY_REPORT)
        self.instant += timedelta(seconds=6)
        self.assertEqual((await meter.observe(timeout=1)).issues, (Issue.STALE_FEEDBACK,))

    async def test_non_watt_unit_is_invalid(self):
        self.hass.states.get.return_value = SimpleNamespace(
            state="100", attributes={"unit_of_measurement": "V"}, last_reported=self.instant,
        )
        meter = adapters.power_meter(self.hass, "sensor.heater_watts", max_age=5, now=self.now)
        self.assertEqual((await meter.observe(timeout=1)).issues, (Issue.INVALID_FEEDBACK,))

    async def test_meter_converts_kilowatts_to_watts(self):
        self.hass.states.get.return_value = SimpleNamespace(
            state="1.25", attributes={"unit_of_measurement": "kW"}, last_reported=self.instant,
        )
        meter = adapters.power_meter(self.hass, "sensor.heater_watts", max_age=5, now=self.now)
        self.assertEqual((await meter.observe(timeout=1)).observation.value, 1250)
