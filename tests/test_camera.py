import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app import create_app
from app.sensors.camera import camera


class CameraRouteTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app("default")
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    @patch("app.sensors.camera.routes.camera.capture_upper")
    def test_capture_failure_returns_503(self, mock_capture):
        mock_capture.side_effect = FileNotFoundError("fswebcam missing")
        resp = self.client.get("/camera/upper")
        self.assertEqual(resp.status_code, 503)

    @patch("app.sensors.camera.routes.send_file")
    @patch("app.sensors.camera.routes.camera.capture_lower")
    def test_capture_success_serves_file(self, mock_capture, mock_send_file):
        mock_send_file.return_value = "IMG"
        resp = self.client.get("/camera/lower")
        mock_capture.assert_called_once()
        self.assertEqual(resp.status_code, 200)

    @patch("app.sensors.camera.routes.camera.has_video", return_value=False)
    def test_timelapse_stub_is_not_served_as_a_clip(self, mock_has_video):
        """os.path.exists said "ready" for a 48-byte header for three weeks."""
        resp = self.client.get("/camera/timelapse/upper")
        self.assertEqual(resp.status_code, 404)
        mock_has_video.assert_called_once_with("upper")

    @patch("app.sensors.camera.routes.send_file", return_value="MP4")
    @patch("app.sensors.camera.routes.camera.has_video", return_value=True)
    def test_timelapse_is_served_when_real(self, mock_has_video, mock_send_file):
        resp = self.client.get("/camera/timelapse/lower")
        self.assertEqual(resp.status_code, 200)
        mock_send_file.assert_called_once()


class CaptureJudgesTheImageTestCase(unittest.TestCase):
    """fswebcam exits 0 and writes nothing when the camera is unplugged
    (upstream iot-root#144), so capture() must judge the file, not the code."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "frame.jpg")
        lock_patch = patch("app.sensors.camera.camera.file_lock")
        self.mock_lock = lock_patch.start()
        self.mock_lock.return_value.__enter__ = lambda *a: None
        self.mock_lock.return_value.__exit__ = lambda *a: None
        self.addCleanup(lock_patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def _run(self, write=None):
        def fake_run(cmd, **kwargs):
            if write is not None:
                with open(self.out, "wb") as fh:
                    fh.write(write)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"stat: No such file")

        return patch("app.sensors.camera.camera.subprocess.run", side_effect=fake_run)

    def test_no_file_raises(self):
        with self._run(write=None):
            with self.assertRaises(camera.CameraError) as ctx:
                camera.capture("/dev/video9", self.out)
        self.assertIn("/dev/video9", str(ctx.exception))
        self.assertIn("No such file", str(ctx.exception))

    def test_empty_file_raises(self):
        with self._run(write=b""):
            with self.assertRaises(camera.CameraError):
                camera.capture("/dev/video9", self.out)

    def test_stale_frame_is_removed_before_capture(self):
        with open(self.out, "wb") as fh:
            fh.write(b"old frame")
        with self._run(write=None):
            with self.assertRaises(camera.CameraError):
                camera.capture("/dev/video9", self.out)
        self.assertFalse(os.path.exists(self.out), "stale frame would pass for a fresh one")

    def test_symlinked_device_is_resolved_for_fswebcam(self):
        """/dev/v4l/by-path names contain colons, which fswebcam reads as
        source:device, so the symlink must be followed before the call."""
        node = os.path.join(self.tmp.name, "video7")
        open(node, "wb").close()
        link = os.path.join(self.tmp.name, "platform-usb-0:1.4:1.0-video-index0")
        os.symlink(node, link)
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["device"] = cmd[cmd.index("-d") + 1]
            with open(self.out, "wb") as fh:
                fh.write(b"jpeg")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with patch("app.sensors.camera.camera.subprocess.run", side_effect=fake_run):
            camera.capture(link, self.out)
        self.assertEqual(seen["device"], os.path.realpath(node))

    def test_missing_device_name_is_kept_for_the_error(self):
        self.assertEqual(camera.resolve_device("/dev/video9"), "/dev/video9")

    def test_success_returns_path(self):
        with self._run(write=b"\xff\xd8jpeg"):
            self.assertEqual(camera.capture("/dev/video0", self.out), self.out)
        self.assertTrue(os.path.getsize(self.out) > 0)


if __name__ == "__main__":
    unittest.main()
