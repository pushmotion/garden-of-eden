"""Camera capture under a steady full light, and one dead camera not hiding the
other (offline).

Tower 3's USB camera hub only enumerates reliably while the light is steady at
0% or 100%. With LIGHT_ON_VIA_FULL_SECONDS set, a capture under a partial light
goes to 100% first and steps back down afterwards; unset, the light is left
alone. Either way the two cameras are captured and published independently.
"""

import unittest
from unittest import mock


class CaptureLightWindowTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import mqtt

        cls.mqtt = mqtt

    def _run(self, hold, level, capture_side_effect=None):
        calls = mock.Mock()
        light = calls.light
        light.get_brightness.return_value = level
        capture = calls.capture
        if capture_side_effect:
            capture.side_effect = capture_side_effect
        client = mock.Mock()
        with (
            mock.patch.object(self.mqtt, "light", light),
            mock.patch.object(self.mqtt, "sleep", calls.sleep),
            mock.patch.object(self.mqtt.config, "LIGHT_ON_VIA_FULL_SECONDS", hold),
            mock.patch.object(self.mqtt.camera_mod, "capture", capture),
            mock.patch.object(self.mqtt.camera_mod, "archive_frame"),
            mock.patch("builtins.open", mock.mock_open(read_data=b"jpg")),
        ):
            try:
                self.mqtt.capture_and_publish_images(client)
                error = None
            except self.mqtt.camera_mod.CameraError as exc:
                error = exc
        return calls, client, error

    @staticmethod
    def _names(calls):
        return [name for name, _a, _k in calls.mock_calls]

    @staticmethod
    def _published(client):
        """(topic, payload, retain) for every publish, in order."""
        out = []
        for call in client.publish.call_args_list:
            args, kwargs = call
            topic = args[0]
            payload = kwargs.get("payload", args[1] if len(args) > 1 else None)
            out.append((topic, payload, kwargs.get("retain")))
        return out

    def test_partial_light_captures_at_full_then_restores(self):
        calls, client, error = self._run(hold=5, level=65.0)
        self.assertIsNone(error)
        names = self._names(calls)
        self.assertEqual(
            names,
            [
                "light.get_brightness",
                "light.set_brightness",
                "sleep",
                "capture",
                "capture",
                "light.set_brightness",
            ],
        )
        calls.light.set_brightness.assert_has_calls([mock.call(100), mock.call(65.0)])
        calls.sleep.assert_called_once_with(5)
        self.assertEqual(
            [(t.split("/", 1)[1], p) for t, p, _r in self._published(client)],
            [
                ("image/upper_camera", b"jpg"),
                ("image/upper_camera/availability", "online"),
                ("image/lower_camera", b"jpg"),
                ("image/lower_camera/availability", "online"),
            ],
        )
        self.assertTrue(all(r for _t, _p, r in self._published(client)), "all retained")

    def test_light_restored_even_when_a_capture_fails(self):
        calls, client, error = self._run(
            hold=5, level=65.0, capture_side_effect=[None, self.mqtt.camera_mod.CameraError("gone")]
        )
        self.assertIsNotNone(error)
        self.assertIn("lower camera", str(error))
        self.assertEqual(calls.light.set_brightness.call_args, mock.call(65.0))
        published = [(t.split("/", 1)[1], p) for t, p, _r in self._published(client)]
        self.assertEqual(
            published,
            [
                ("image/upper_camera", b"jpg"),
                ("image/upper_camera/availability", "online"),
                ("image/lower_camera", b""),  # clears the retained frame
                ("image/lower_camera/availability", "offline"),
            ],
        )

    def test_unconfigured_leaves_the_light_alone(self):
        calls, client, error = self._run(hold=0, level=65.0)
        self.assertIsNone(error)
        calls.light.set_brightness.assert_not_called()
        calls.sleep.assert_not_called()
        self.assertEqual(client.publish.call_count, 4)

    def test_light_off_or_full_needs_no_window(self):
        for level in (0, 100.0):
            calls, _client, _error = self._run(hold=5, level=level)
            calls.light.set_brightness.assert_not_called()

    def test_first_camera_dead_still_publishes_second(self):
        calls, client, error = self._run(
            hold=0, level=0, capture_side_effect=[self.mqtt.camera_mod.CameraError("gone"), None]
        )
        self.assertIn("upper camera", str(error))
        published = [(t.split("/", 1)[1], p) for t, p, _r in self._published(client)]
        self.assertEqual(
            published,
            [
                ("image/upper_camera", b""),
                ("image/upper_camera/availability", "offline"),
                ("image/lower_camera", b"jpg"),
                ("image/lower_camera/availability", "online"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
