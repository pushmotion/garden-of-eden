"""The water history behind the web UI's chart.

Reads the tower's five-minute CSV, never the sensor. The tests pin the three
things the chart relies on: the window and downsampling, top-up detection on
the full-resolution rows, and that every point's percent is the same
``tank_readings`` figure the live tile shows.
"""

import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import config
from app import create_app
from app.lib import water_history
from app.lib.water import tank_readings

NOW = datetime(2026, 12, 24, 12, 0, 0)


def _write_log(path, rows):
    with open(path, "w", newline="") as fh:
        fh.write("logged_at,airgap_cm,service_read_at,pump_duty\n")
        for stamp, airgap in rows:
            fh.write(f"{stamp.isoformat(timespec='seconds')},{airgap},,0\n")


class WaterHistoryTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))

    def test_window_keeps_only_recent_rows(self):
        rows = [(NOW - timedelta(days=10), 8.0), (NOW - timedelta(days=2), 8.5), (NOW, 9.0)]
        _write_log(self.path, rows)
        got = water_history.read_rows(self.path, NOW - timedelta(days=7), NOW)
        self.assertEqual([a for _, a in got], [8.5, 9.0])

    def test_rows_without_a_reading_are_skipped_not_zero(self):
        with open(self.path, "w", newline="") as fh:
            fh.write("logged_at,airgap_cm,service_read_at,pump_duty\n")
            fh.write(f"{(NOW - timedelta(hours=1)).isoformat()},,,0\n")
            fh.write(f"{NOW.isoformat()},9.1,x,0\n")
        got = water_history.read_rows(self.path, NOW - timedelta(days=1), NOW)
        self.assertEqual([a for _, a in got], [9.1])

    def test_a_log_without_a_header_row_still_reads(self):
        # Every tower's log predates the header line: the job writes it only
        # when it creates the file. A DictReader took the first sample as the
        # header and read nothing, which is how the chart first shipped empty.
        with open(self.path, "w", newline="") as fh:
            fh.write(f"{(NOW - timedelta(hours=1)).isoformat()},8.0,,0\n")
            fh.write(f"{NOW.isoformat()},8.2,,0\n")
        got = water_history.read_rows(self.path, NOW - timedelta(days=1), NOW)
        self.assertEqual([a for _, a in got], [8.0, 8.2])

    def test_missing_file_is_an_empty_series(self):
        os.remove(self.path)
        payload = water_history.history(self.path, 7, 5.0, 20.0, 5.0, now=NOW)
        self.assertEqual(payload["points"], [])
        self.assertEqual(payload["samples"], 0)
        self.assertIsNone(payload["drop_cm_per_day"])

    def test_downsample_keeps_the_last_sample(self):
        rows = [(NOW - timedelta(minutes=5 * (99 - i)), float(i)) for i in range(100)]
        picked = water_history.downsample(rows, 10)
        self.assertEqual(len(picked), 10)
        self.assertEqual(picked[-1], rows[-1])
        self.assertEqual(picked[0], rows[0])

    def test_a_refill_is_one_topup_and_is_excluded_from_the_drop(self):
        # The line falls slowly, then rises 4 cm over half an hour (a jug
        # refill) and stays there. One event, stamped near the refill; the
        # daily drop is the consumption rate, not the refill.
        rows = []
        airgap = 9.0
        for i in range(400):
            if 200 <= i < 206:
                airgap -= 4.0 / 6
            else:
                airgap += 0.01
            rows.append((NOW - timedelta(minutes=5 * (399 - i)), round(airgap, 3)))
        _write_log(self.path, rows)
        payload = water_history.history(self.path, 2, 5.0, 20.0, 5.0, now=NOW, max_points=50)
        self.assertEqual(len(payload["points"]), 50)
        self.assertEqual(len(payload["topups"]), 1)
        stamped = datetime.fromisoformat(payload["topups"][0])
        self.assertLessEqual(abs((stamped - rows[203][0]).total_seconds()), 45 * 60)
        self.assertAlmostEqual(payload["drop_cm_per_day"], 0.01 * 288, delta=0.6)

    def test_a_pump_run_is_not_a_topup(self):
        # Every scheduled run drops the tank a few centimetres for two samples
        # while the water is up in the tower, then it comes back. The first
        # version counted each return as a refill and summed the spikes into
        # a daily drop larger than the tank.
        rows = []
        for i in range(600):
            airgap = 8.0 + 0.004 * i
            if i % 72 in (36, 37):  # a run every six hours, two samples wide
                airgap += 3.0
            rows.append((NOW - timedelta(minutes=5 * (599 - i)), round(airgap, 3)))
        _write_log(self.path, rows)
        payload = water_history.history(self.path, 3, 5.0, 20.0, 5.0, now=NOW)
        self.assertEqual(payload["topups"], [])
        self.assertAlmostEqual(payload["drop_cm_per_day"], 0.004 * 288, delta=0.3)
        # The chart draws the settled line, so no point carries the spike.
        self.assertLess(max(p["airgap_cm"] for p in payload["points"]), 11.0)

    def test_percent_matches_tank_readings(self):
        _write_log(self.path, [(NOW, 12.5)])
        payload = water_history.history(self.path, 1, 4.5, 23.0, 6.0, now=NOW)
        expected = tank_readings(12.5, 4.5, 23.0, 6.0)
        self.assertEqual(payload["points"][0]["percent"], expected["percent"])
        self.assertEqual(payload["points"][0]["gallons"], expected["gallons"])


class HistoryRouteTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))
        _write_log(self.path, [(datetime.now() - timedelta(hours=1), 9.0), (datetime.now(), 9.2)])
        patcher = patch.object(config, "WATER_HISTORY_FILE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = create_app("default").test_client()

    def test_history_has_the_keys_the_page_reads(self):
        body = self.client.get("/distance/history?days=7").get_json()
        for key in ("days", "samples", "points", "topups", "drop_cm_per_day", "low_percent"):
            self.assertIn(key, body)
        self.assertIn("cutoff_percent", body)
        self.assertEqual(body["samples"], 2)
        self.assertEqual(set(body["points"][0]), {"t", "airgap_cm", "percent", "gallons"})

    def test_thresholds_are_percentages_from_the_tower_calibration(self):
        body = self.client.get("/distance/history").get_json()
        if config.WATER_LOW_CM is None:
            self.assertIsNone(body["low_percent"])
        else:
            expected = tank_readings(
                config.WATER_LOW_CM,
                config.WATER_FULL_CM,
                config.WATER_EMPTY_CM,
                config.TANK_CAPACITY_GALLONS,
            )["percent"]
            self.assertEqual(body["low_percent"], expected)

    def test_days_is_clamped_and_validated(self):
        self.assertEqual(self.client.get("/distance/history?days=400").get_json()["days"], 90)
        self.assertEqual(self.client.get("/distance/history?days=0").get_json()["days"], 1)
        self.assertEqual(self.client.get("/distance/history?days=week").status_code, 400)


class CameraHealthRouteTestCase(unittest.TestCase):
    def test_health_reports_both_cameras_from_persisted_state(self):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with open(path, "w") as fh:
            fh.write(
                '{"camera_upper_connected": true, "camera_lower_connected": false, '
                '"camera_lower_error": "no image"}'
            )
        with patch.object(config, "STATE_FILE", path):
            body = create_app("default").test_client().get("/camera/health").get_json()
        self.assertTrue(body["upper"]["connected"])
        self.assertFalse(body["lower"]["connected"])
        self.assertEqual(body["lower"]["error"], "no image")
        self.assertIsNone(body["upper"]["checked_at"])


if __name__ == "__main__":
    unittest.main()
