"""Validate Home Assistant MQTT discovery offline (no broker needed).

Importing mqtt.py runs under the hardware stubs from tests/__init__, so we can
call send_discovery_messages with a fake client and assert that every expected
entity is announced with a sane config payload.
"""

import json
import unittest
from unittest.mock import patch

import config


class FakeClient:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload=None, **kwargs):
        self.published.append((topic, payload))


class DiscoveryTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import mqtt  # noqa: F401  (imports under stubs)

        cls.mqtt = mqtt

    def test_all_entities_announced(self):
        client = FakeClient()
        self.mqtt.send_discovery_messages(client)
        topics = [t for t, _ in client.published]

        expected_substrings = [
            "homeassistant/light/",  # light + pump
            "_pcb_temp/config",
            "_temperature/config",
            "_humidity/config",
            "_water_level/config",
            "_water_low/config",
            "_water_low_cm/config",
            "_water_low_mode/config",
            "_upper_camera/config",
            "_lower_camera/config",
            "homeassistant/event/",  # button (#78)
            "homeassistant/select/",  # grow stage
            "_grow_stage/config",
            "_grow_day/config",
            "_grow_reminder/config",
            "_grow_start/config",  # start-cycle button
            "_sched_lights/config",  # lights schedule switch
            "_sched_pump/config",  # pump schedule switch
            "_vacation/config",  # vacation mode switch
            "homeassistant/time/",  # everyday on/off/pump times
            "_sched_lights_on/config",
            "_sched_lights_off/config",
            "_sched_lights_brightness/config",
            "_sched_pump_time/config",
            "_sched_pump_duration/config",
        ]
        for sub in expected_substrings:
            self.assertTrue(
                any(sub in t for t in topics),
                f"missing discovery topic containing {sub!r}",
            )

    def test_image_entities_carry_no_availability(self):
        """On HA 2026.9.4 an MQTT image entity with *any* availability setting
        (device LWT included) is permanently unavailable, verified 2026-12-24.
        The camera's health lives on a binary sensor instead."""
        client = FakeClient()
        self.mqtt.send_discovery_messages(client)
        for cam in ("upper", "lower"):
            payload = next(
                json.loads(p)
                for t, p in client.published
                if t.startswith("homeassistant/image/") and t.endswith(f"_{cam}_camera/config")
            )
            for key in ("availability_topic", "availability", "availability_mode"):
                self.assertNotIn(key, payload, f"{cam} image entity must not carry {key}")

    def test_each_camera_has_a_connected_binary_sensor(self):
        """A dead camera must show as disconnected, not keep its last retained
        frame as current (tower 2 served a six-week-old picture that way)."""
        client = FakeClient()
        self.mqtt.send_discovery_messages(client)
        for cam in ("upper", "lower"):
            topic = f"homeassistant/binary_sensor/gardyn/{config.IDENTIFIER}_{cam}_camera_connected/config"
            payload = json.loads(dict(client.published)[topic])
            self.assertEqual(
                payload["state_topic"], f"{config.BASE_TOPIC}/image/{cam}_camera/availability"
            )
            self.assertEqual(payload["device_class"], "connectivity")
            self.assertEqual(payload["payload_on"], "online")
            self.assertEqual(payload["payload_off"], "offline")
            self.assertEqual(payload["entity_category"], "diagnostic")
            self.assertEqual(payload["availability_topic"], self.mqtt.AVAILABILITY_TOPIC)

    def test_payloads_are_valid_json_with_device(self):
        client = FakeClient()
        self.mqtt.send_discovery_messages(client)
        for topic, payload in client.published:
            data = json.loads(payload)  # raises if not valid JSON
            self.assertIn("device", data, f"{topic} missing device block")
            self.assertIn("identifiers", data["device"])

    def test_every_entity_pins_its_default_entity_id(self):
        """Entity ids must be deterministic, not derived from the display name.

        Without default_entity_id, HA builds the entity_id from the name under rules
        that vary by release and by whether the device name collides with
        another device -- which produced a mix of `sensor.gardyn_temperature`
        and `sensor.gardyn_1_gardyn_water_depth` on one tower. Pinning it to
        unique_id gives every unit the same `<IDENTIFIER>_<suffix>` shape, so a
        dashboard ports between towers by find/replacing the identifier.
        """
        client = FakeClient()
        self.mqtt.send_discovery_messages(client)
        for topic, payload in client.published:
            data = json.loads(payload)
            self.assertIn("default_entity_id", data, f"{topic} does not pin an default_entity_id")
            self.assertEqual(
                data["default_entity_id"],
                topic.split("/")[1] + "." + data["unique_id"],
                f"{topic} default_entity_id must track unique_id",
            )
            self.assertTrue(
                data["default_entity_id"].split(".", 1)[1].startswith(self.mqtt.IDENTIFIER + "_"),
                f"{topic} default_entity_id must be namespaced by MQTT_IDENTIFIER",
            )

    def test_default_entity_ids_are_unique(self):
        """Two entities sharing an default_entity_id would collide into `_2` suffixes."""
        client = FakeClient()
        self.mqtt.send_discovery_messages(client)
        ids = [json.loads(p)["default_entity_id"] for _, p in client.published]
        self.assertEqual(len(ids), len(set(ids)), "duplicate default_entity_id in discovery")

    def test_button_event_types(self):
        client = FakeClient()
        self.mqtt.send_discovery_messages(client)
        button = [json.loads(p) for t, p in client.published if "/event/" in t][0]
        self.assertEqual(set(button["event_types"]), {"single", "double", "long"})


if __name__ == "__main__":
    unittest.main()


class SuggestedAreaTestCase(unittest.TestCase):
    """Every device must carry an area, or HA leaves it unassigned.

    Invisible on a single tower; on three it means three devices sitting in no
    area at all, which is what was reported.
    """

    @classmethod
    def setUpClass(cls):
        import mqtt

        cls.mqtt = mqtt

    def _device_blocks(self):
        client = FakeClient()
        self.mqtt.send_discovery_messages(client)
        blocks = []
        for _, payload in client.published:
            device = json.loads(payload).get("device")
            if device:
                blocks.append(device)
        return blocks

    def test_every_entity_carries_a_suggested_area(self):
        blocks = self._device_blocks()
        self.assertTrue(blocks, "expected discovery payloads with a device block")
        missing = [b for b in blocks if not b.get("suggested_area")]
        self.assertEqual([], missing, "device blocks without suggested_area")

    def test_the_area_defaults_to_the_tower_identifier(self):
        """gardyn_02 -> "Gardyn 02", so each tower lands in its own area with
        no per-unit configuration."""
        self.assertEqual("Gardyn 02", "gardyn_02".replace("_", " ").title())
        for block in self._device_blocks():
            self.assertEqual(config.SUGGESTED_AREA, block["suggested_area"])

    def test_an_empty_area_is_omitted_rather_than_sent_blank(self):
        """Blank means "leave HA's area handling alone", not "no area"."""
        with patch.object(config, "SUGGESTED_AREA", ""):
            with patch.object(self.mqtt, "SUGGESTED_AREA", ""):
                client = FakeClient()
                self.mqtt.send_discovery_messages(client)
                for _, payload in client.published:
                    device = json.loads(payload).get("device")
                    if device:
                        self.assertNotIn("suggested_area", device)
