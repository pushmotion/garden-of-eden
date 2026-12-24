"""The raw camera frame is checked for tearing before a capture is accepted.

fswebcam re-encodes every frame and libjpeg repairs damage silently, so a
frame cut short by a flaky USB link is saved as a valid JPEG of a torn
picture. Only the raw frame (``--dumpframe``) shows it.
"""

import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app.sensors.camera import camera

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


def segment(marker, payload):
    return b"\xff" + bytes([marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


def frame(scan=b"\x12\x34\xff\x00\x56", dri=0, tail=b""):
    """A minimal baseline JPEG: SOI, a quant table, optional DRI, SOS, scan, EOI."""
    body = SOI + segment(0xDB, b"\x00" * 65)
    if dri:
        body += segment(0xDD, dri.to_bytes(2, "big"))
    body += segment(0xDA, b"\x01\x01\x00\x00\x3f\x00") + scan + EOI + tail
    return body


class TornFrameReasonTestCase(unittest.TestCase):
    def test_whole_frame_passes(self):
        self.assertIsNone(camera.torn_frame_reason(frame()))

    def test_zero_padding_after_eoi_is_ignored(self):
        """fswebcam dumps the whole V4L2 buffer: megabytes of zeros follow."""
        self.assertIsNone(camera.torn_frame_reason(frame(tail=b"\x00" * 4096)))

    def test_truncated_scan_is_torn(self):
        cut = frame()[:-2]  # drop the EOI
        self.assertIn("no EOI", camera.torn_frame_reason(cut))

    def test_truncated_scan_then_zero_padding_is_torn(self):
        """A short frame in a fresh buffer: scan data, then zeros, no EOI."""
        cut = frame()[:-2] + b"\x00" * 4096
        self.assertIn("no EOI", camera.torn_frame_reason(cut))

    def test_two_frames_spliced_is_torn(self):
        spliced = frame()[:-2] + frame()
        self.assertIn("spliced", camera.torn_frame_reason(spliced))

    def test_restart_markers_in_order_pass(self):
        scan = b"\x11\xff\xd0\x22\xff\xd1\x33\xff\xd2\x44"
        self.assertIsNone(camera.torn_frame_reason(frame(scan=scan, dri=4)))

    def test_restart_marker_out_of_turn_is_torn(self):
        scan = b"\x11\xff\xd0\x22\xff\xd3\x33"
        reason = camera.torn_frame_reason(frame(scan=scan, dri=4))
        self.assertIn("RST3 where RST1", reason)

    def test_restart_markers_without_dri_are_not_ordered(self):
        """No DRI means the decoder ignores them; so do we."""
        scan = b"\x11\xff\xd5\x22\xff\xd0\x33"
        self.assertIsNone(camera.torn_frame_reason(frame(scan=scan)))

    def test_second_scan_with_new_tables_passes(self):
        first = frame()[:-2]  # up to and including the scan
        second = segment(0xC4, b"\x00" * 17) + segment(0xDA, b"\x01\x01\x00\x00\x3f\x00")
        self.assertIsNone(camera.torn_frame_reason(first + second + b"\x77" + EOI))

    def test_not_a_jpeg(self):
        self.assertIn("SOI", camera.torn_frame_reason(b"YUYVYUYV"))
        self.assertIn("SOI", camera.torn_frame_reason(b""))

    def test_segment_overrunning_the_frame_is_torn(self):
        self.assertIn("overruns", camera.torn_frame_reason(SOI + b"\xff\xdb\x10\x00abc"))

    def test_eoi_before_any_scan_is_torn(self):
        self.assertIn("before any scan", camera.torn_frame_reason(SOI + EOI))

    def test_junk_where_a_marker_is_due_is_torn(self):
        self.assertIn("expected a marker", camera.torn_frame_reason(SOI + b"\x00\x00"))

    def test_stray_marker_inside_the_scan_is_torn(self):
        self.assertIn(
            "unexpected marker", camera.torn_frame_reason(frame(scan=b"\x11\xff\xe1\x22"))
        )


class CaptureChecksTheRawFrameTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "frame.jpg")
        self.raw = self.out + ".raw"
        lock_patch = patch("app.sensors.camera.camera.file_lock")
        mock_lock = lock_patch.start()
        mock_lock.return_value.__enter__ = lambda *a: None
        mock_lock.return_value.__exit__ = lambda *a: None
        self.addCleanup(lock_patch.stop)
        self.addCleanup(self.tmp.cleanup)
        self.seen = {}

    def _run(self, raw=None, image=b"\xff\xd8 re-encoded by fswebcam"):
        def fake_run(cmd, **kwargs):
            self.seen["cmd"] = cmd
            with open(self.out, "wb") as fh:
                fh.write(image)
            if raw is not None and "--dumpframe" in cmd:
                with open(cmd[cmd.index("--dumpframe") + 1], "wb") as fh:
                    fh.write(raw)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        return patch("app.sensors.camera.camera.subprocess.run", side_effect=fake_run)

    def test_asks_fswebcam_for_mjpeg_one_frame_and_the_raw_dump(self):
        with self._run(raw=frame()):
            camera.capture("/dev/video0", self.out)
        cmd = self.seen["cmd"]
        self.assertEqual(cmd[cmd.index("-p") + 1], "MJPEG")
        self.assertEqual(cmd[cmd.index("-F") + 1], "1")
        self.assertEqual(cmd[cmd.index("--dumpframe") + 1], self.raw)
        self.assertEqual(cmd[-1], self.out)

    def test_whole_frame_is_accepted_and_the_dump_removed(self):
        with self._run(raw=frame(tail=b"\x00" * 1024)):
            self.assertEqual(camera.capture("/dev/video0", self.out), self.out)
        self.assertTrue(os.path.exists(self.out))
        self.assertFalse(os.path.exists(self.raw), "the dump is megabytes on a tmpfs")

    def test_torn_frame_is_rejected_and_kept_for_diagnosis(self):
        with self._run(raw=frame()[:-2]):
            with self.assertRaises(camera.CameraError) as ctx:
                camera.capture("/dev/video0", self.out)
        self.assertIn("torn frame from /dev/video0", str(ctx.exception))
        self.assertIn("no EOI", str(ctx.exception))
        self.assertFalse(os.path.exists(self.out), "a torn image must not be served")
        self.assertTrue(os.path.exists(self.out + ".torn"))
        self.assertFalse(os.path.exists(self.raw))

    def test_no_dump_fails_open(self):
        """An fswebcam without --dumpframe must not stop captures."""
        with self._run(raw=None):
            with self.assertLogs("app.sensors.camera.camera", level="WARNING") as logs:
                self.assertEqual(camera.capture("/dev/video0", self.out), self.out)
        self.assertTrue(any("No raw frame" in line for line in logs.output))

    def test_stale_dump_is_removed_before_capture(self):
        """A torn dump from last time must not be judged as this capture."""
        with open(self.raw, "wb") as fh:
            fh.write(frame()[:-2])

        def fake_run(cmd, **kwargs):
            self.assertFalse(os.path.exists(self.raw))
            with open(self.out, "wb") as fh:
                fh.write(b"\xff\xd8img")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with patch("app.sensors.camera.camera.subprocess.run", side_effect=fake_run):
            camera.capture("/dev/video0", self.out)

    def test_check_can_be_switched_off(self):
        with patch("app.sensors.camera.camera.config.CAMERA_CHECK_FRAMES", False):
            with self._run(raw=frame()[:-2]):
                self.assertEqual(camera.capture("/dev/video0", self.out), self.out)
        self.assertNotIn("--dumpframe", self.seen["cmd"])


if __name__ == "__main__":
    unittest.main()
