"""Run the Home Climate observer against an upstream device with a mock transport."""
import asyncio
from datetime import timedelta
import os
from unittest.mock import Mock, patch

from paho.mqtt.client import MQTTMessage

from custom_components.hass_dyson.device import DysonDevice
from tests_homeassistant.test_dyson_shadow import NOW, TOPIC, ShadowTests


class ProviderObserverTest(ShadowTests):
    async def test_provider_callback(self):
        client = Mock(transport="tcp")
        device = DysonDevice(Mock(), "example", "invalid", "unused", "527K",
                             connection_type="local_only")
        device._mqtt_client = client
        device._on_connect(client, None, {}, 0)
        device._current_connection_type = "Local"
        client.reset_mock()
        self.coordinator.device = device
        original = Mock()
        device.add_message_callback(original)
        observer = self.start(enabled=True)
        patched = os.environ["EXPECT_FRAME_HOOK"] == "yes"

        def deliver(duplicate):
            packet = MQTTMessage(topic=TOPIC.encode())
            packet.payload = (b'{"msg":"CURRENT-STATE","product-state":'
                              b'{"fpwr":"OFF","hmod":"OFF","hsta":"OFF"}}')
            packet.dup = duplicate
            packet.retain = False
            with patch("custom_components.hass_dyson.device.dt_util.utcnow", return_value=NOW):
                device._on_message(client, None, packet)

        await asyncio.to_thread(deliver, True)
        self.assertIsNone(observer.snapshot().native)
        await asyncio.to_thread(deliver, False)
        self.assertTrue(original.called)
        sample = await observer.next_snapshot(timeout=1, dispatched_at=NOW - timedelta(seconds=2))
        self.assertEqual(sample.unverified_event.fpwr, "OFF")
        self.assertEqual(sample.native, ("off", "off") if patched else None)
        self.assertEqual(sample.frame_timing, "in_window" if patched else "pending")
        self.assertIs(sample.climate_matches, True if patched else None)
        self.assertIs(sample.load_matches, True if patched else None)
        self.assertFalse(client.mock_calls)
        device._intentional_disconnect = True
        device._on_disconnect(client, None, 0)
        self.assertIsNone(observer.snapshot().native)
        observer.close()
        self.assertEqual(device._message_callbacks, [original])
