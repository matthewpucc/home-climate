"""Offline contract tests for the proposed hook in a disposable hass_dyson checkout."""
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import Mock, patch

from paho.mqtt.client import MQTTMessage

from custom_components.hass_dyson.device import DysonDevice

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
TOPIC = "527K/synthetic/status/current"
OFF = dict(fpwr="OFF", hmod="OFF", hsta="OFF")


class ProviderTests(unittest.TestCase):
    def setUp(self):
        # A real provider and Paho packet, no sockets, loop tasks or requests.
        self.hass = Mock()
        self.device = DysonDevice(self.hass, "synthetic", "invalid", "unused", "527K",
                                  connection_type="local_only")
        self.client = Mock(transport="tcp")
        self.device._mqtt_client = self.client
        self.connect()
        self.events = Mock()
        self.device.add_message_callback(self.events)

    def connect(self):
        self.device._on_connect(self.client, None, {}, 0)
        self.device._current_connection_type = "Local"
        self.client.reset_mock()
        self.hass.reset_mock()

    def publish(self, fields=OFF, *, topic=TOPIC, kind="CURRENT-STATE", retain=False,
                duplicate=False, at=NOW, client=None):
        message = MQTTMessage(topic=topic.encode())
        message.payload = json.dumps({"msg": kind, "product-state": fields,
                                      "unexpected": "private"}).encode()
        message.retain, message.dup = retain, duplicate
        with patch("custom_components.hass_dyson.device.dt_util.utcnow", return_value=at):
            self.device._on_message(client or self.client, None, message)

    def test_public_callback_and_normal_dispatch(self):
        self.publish()
        self.assertEqual(self.events.call_count, 2)
        self.assertEqual(self.events.call_args.args[0], TOPIC)
        self.assertEqual(self.events.call_args.args[1]["product-state"], OFF)
        self.events.reset_mock()
        read, close = self.device.open_heater_frames()
        self.assertIsNone(read())
        self.publish()
        self.assertEqual(self.events.call_count, 2)
        self.assertEqual(read(), (1, "Local", NOW, "OFF", "OFF", "OFF"))
        self.assertFalse(self.client.mock_calls)
        self.assertFalse(self.hass.loop.mock_calls)
        self.publish(at=NOW + timedelta(seconds=30))
        self.assertEqual(read()[2], NOW + timedelta(seconds=30))
        close()
        self.assertIsNone(read())

    def test_only_complete_direct_local_reports(self):
        read, _ = self.device.open_heater_frames()
        for options in (dict(retain=True), dict(retain=None), dict(duplicate=True),
                        dict(duplicate=None), dict(kind="STATE-CHANGE"),
                        dict(topic="527K/other/status/current"), dict(kind="STATE-SET"),
                        dict(fields={"fpwr": "OFF"}), dict(fields=dict(OFF, hmod="secret")),
                        dict(fields=dict(OFF, hsta=["HEAT", "OFF"])), dict(client=Mock())):
            with self.subTest(options=options):
                self.publish(**options)
                self.assertIsNone(read())
        self.client.transport = "websockets"
        self.publish()
        self.assertIsNone(read())
        self.client.transport = "tcp"
        self.device.connection_type = "local_cloud_fallback"
        self.publish()
        self.assertIsNone(read())

    def test_queued_old_generation_and_binding_replacement(self):
        read, close = self.device.open_heater_frames()
        self.publish()
        before = read()[0]
        with patch.object(self.device, "_handle_message") as delayed:
            self.publish(at=NOW + timedelta(seconds=1))
        self.device._intentional_disconnect = True
        self.device._on_disconnect(self.client, None, 0)
        self.assertIsNone(read())
        self.connect()  # Same client object, different MQTT session.
        self.device._handle_message(*delayed.call_args.args)
        self.assertIsNone(read())
        self.publish()
        self.assertGreater(read()[0], before)
        self.device._current_connection_type = "Cloud"
        self.assertIsNone(read())
        self.connect()
        self.assertIsNone(read())
        new_read, _ = self.device.open_heater_frames()
        close()
        self.publish()
        self.assertIsNone(read())
        self.assertIsNotNone(new_read())

    def test_observer_failure_does_not_suppress_dispatch(self):
        read, _ = self.device.open_heater_frames()
        with patch.object(self.device, "_capture_heater_frame", side_effect=RuntimeError):
            self.publish()
        self.assertTrue(self.events.called)
        self.assertIsNone(read())
        self.assertEqual(self.device._state_data["product-state"], OFF)


if __name__ == "__main__":
    unittest.main()
