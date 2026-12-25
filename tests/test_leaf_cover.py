import csv
import datetime
import os
import tempfile
import unittest
from unittest import mock

import config
from app import create_app
from app.lib import leaf_cover as lc


def frame(width, height, paint):
    """RGB24 bytes of a width x height picture; ``paint(x, y)`` gives (r, g, b)."""
    out = bytearray()
    for y in range(height):
        for x in range(width):
            out.extend(paint(x, y))
    return bytes(out)


GREY = (120, 120, 120)
WHITE = (230, 230, 230)
BLUE = (60, 90, 170)
LEAF = (60, 150, 50)
DIM_LEAF = (30, 70, 25)


class ArithmeticTestCase(unittest.TestCase):
    def test_excess_green_is_zero_for_grey_and_positive_for_leaf(self):
        exg = lc.excess_green(bytes(GREY + WHITE + BLUE + LEAF))
        self.assertEqual(exg[0], 0)
        self.assertEqual(exg[1], 0)
        self.assertLess(exg[2], 0)
        self.assertGreater(exg[3], config.LEAF_COVER_EXG_MIN)

    def test_mean_luma(self):
        self.assertAlmostEqual(lc.mean_luma(bytes(GREY + GREY)), 120.0, places=3)
        self.assertEqual(lc.mean_luma(b""), 0.0)

    def test_a_dim_leaf_still_counts_and_backdrop_never_does(self):
        mask = lc.leaf_mask(lc.excess_green(bytes(DIM_LEAF + BLUE + WHITE)), 24)
        self.assertEqual(mask, [True, False, False])

    def test_site_fraction_counts_only_inside_the_circle(self):
        # Leaf fills the left half of a 20x20 frame.
        rgb = frame(20, 20, lambda x, y: LEAF if x < 10 else WHITE)
        mask = lc.leaf_mask(lc.excess_green(rgb), 24)
        left = lc.site_fraction(mask, 20, 20, {"x": 0.25, "y": 0.5, "r": 0.15})
        right = lc.site_fraction(mask, 20, 20, {"x": 0.75, "y": 0.5, "r": 0.15})
        middle = lc.site_fraction(mask, 20, 20, {"x": 0.5, "y": 0.5, "r": 0.2})
        self.assertEqual(left, 1.0)
        self.assertEqual(right, 0.0)
        self.assertAlmostEqual(middle, 0.5, delta=0.1)

    def test_site_fraction_is_none_for_a_circle_off_the_frame(self):
        mask = [False] * 16
        self.assertIsNone(lc.site_fraction(mask, 4, 4, {"x": 3.0, "y": 3.0, "r": 0.01}))


class AnalyzeTestCase(unittest.TestCase):
    def _decode(self, rgb, w, h):
        return lambda path: (w, h, rgb)

    def test_frame_and_sites(self):
        rgb = frame(40, 30, lambda x, y: LEAF if x < 20 else BLUE)
        out = lc.analyze(
            "x.jpg",
            {"3": {"x": 0.25, "y": 0.5, "r": 0.1}, "7": {"x": 0.75, "y": 0.5, "r": 0.1}},
            decode=self._decode(rgb, 40, 30),
            min_luma=0,
            cut=24,
        )
        self.assertEqual(out["frame"], 50.0)
        self.assertEqual(out["sites"], {"3": 100.0, "7": 0.0})
        self.assertEqual(out["cut"], 24)

    def test_a_dark_frame_is_skipped(self):
        rgb = frame(8, 8, lambda x, y: (5, 9, 4))
        out = lc.analyze("x.jpg", {}, decode=self._decode(rgb, 8, 8), min_luma=40)
        self.assertIn("too dark", out["skipped"])

    def test_an_undecodable_frame_is_skipped(self):
        out = lc.analyze("x.jpg", {}, decode=lambda path: None)
        self.assertIn("skipped", out)

    def test_decode_rejects_a_short_byte_stream(self):
        run = mock.Mock(return_value=mock.Mock(stdout=b"\x00" * 7))
        self.assertIsNone(lc.decode_rgb("x.jpg", width=2, run=run))
        run = mock.Mock(return_value=mock.Mock(stdout=b"\x00" * 12))
        self.assertEqual(lc.decode_rgb("x.jpg", width=2, run=run)[:2], (2, 2))


class SitesTestCase(unittest.TestCase):
    def test_normalize_clamps_drops_and_dedups(self):
        sites = lc.normalize_sites(
            {
                "upper": {"1": {"x": 1.4, "y": -0.2, "r": 0.9}, "x": {"x": 0, "y": 0, "r": 0.1}},
                "lower": {
                    "1": {"x": 0.5, "y": 0.5, "r": 0.05},
                    "99": {"x": 0.1, "y": 0.1, "r": 0.1},
                },
                "junk": 1,
            }
        )
        # Pod 1 placed on both cameras: the later one wins.
        self.assertEqual(sites["upper"], {})
        self.assertEqual(sites["lower"], {"1": {"x": 0.5, "y": 0.5, "r": 0.05}})
        clamped = lc.normalize_sites({"upper": {"2": {"x": 1.4, "y": -0.2, "r": 0.9}}})["upper"][
            "2"
        ]
        self.assertEqual(clamped, {"x": 1.0, "y": 0.0, "r": lc.MAX_SITE_R})
        self.assertEqual(lc.normalize_sites("nope"), {"upper": {}, "lower": {}})

    def test_save_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(config, "POD_SITES_FILE", os.path.join(d, "s.json")):
                self.assertEqual(lc.load_sites(), {"upper": {}, "lower": {}})
                lc.save_sites({"upper": {"4": {"x": 0.2, "y": 0.3, "r": 0.04}}})
                self.assertEqual(lc.load_sites()["upper"]["4"], {"x": 0.2, "y": 0.3, "r": 0.04})


class LogTestCase(unittest.TestCase):
    def test_record_appends_and_history_reads(self):
        rgb = frame(40, 30, lambda x, y: LEAF if x < 20 else BLUE)
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "cover.csv")
            with mock.patch.object(config, "LEAF_COVER_FILE", log):
                t0 = datetime.datetime(2026, 12, 20, 12, 0)
                sites = {"upper": {"3": {"x": 0.25, "y": 0.5, "r": 0.1}}, "lower": {}}
                for day in range(3):
                    out = lc.record(
                        "upper",
                        "x.jpg",
                        now=t0 + datetime.timedelta(days=day),
                        sites=sites,
                        decode=lambda p: (40, 30, rgb),
                    )
                self.assertEqual(out["frame"], 50.0)
                with open(log, newline="") as fh:
                    rows = list(csv.reader(fh))
                self.assertEqual(rows[0], ["stamp", "camera", "site", "percent"])
                self.assertEqual(len(rows), 1 + 3 * 2)
                h = lc.history(14, now=t0 + datetime.timedelta(days=2, hours=1))
                self.assertEqual(h["upper"]["frame"]["latest"]["percent"], 50.0)
                self.assertEqual(len(h["upper"]["3"]["points"]), 3)
                self.assertEqual(h["lower"], {})
                # Older than the window: dropped.
                h = lc.history(1, now=t0 + datetime.timedelta(days=2, hours=1))
                self.assertEqual(len(h["upper"]["frame"]["points"]), 1)

    def test_record_never_raises(self):
        def boom(path):
            raise RuntimeError("ffmpeg exploded")

        out = lc.record("upper", "x.jpg", sites={"upper": {}, "lower": {}}, decode=boom)
        self.assertIn("skipped", out)

    def test_history_without_a_log_is_empty(self):
        self.assertEqual(lc.history(7, path="/nonexistent/leaf.csv"), {"upper": {}, "lower": {}})


class RoutesTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.patches = [
            mock.patch.object(config, "POD_SITES_FILE", os.path.join(d, "sites.json")),
            mock.patch.object(config, "LEAF_COVER_FILE", os.path.join(d, "cover.csv")),
            mock.patch.object(config, "UPPER_IMAGE_PATH", os.path.join(d, "none-upper.jpg")),
            mock.patch.object(config, "LOWER_IMAGE_PATH", os.path.join(d, "none-lower.jpg")),
        ]
        for p in self.patches:
            p.start()
        self.client = create_app().test_client()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_sites_roundtrip(self):
        r = self.client.post("/pods/sites", json={"lower": {"12": {"x": 0.4, "y": 0.6, "r": 0.05}}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get("/pods/sites").get_json()["lower"]["12"]["x"], 0.4)
        self.assertEqual(self.client.post("/pods/sites", json=[1]).status_code, 400)

    def test_cover_shape_and_days(self):
        d = self.client.get("/pods/cover?days=3").get_json()
        self.assertEqual(d["days"], 3)
        self.assertEqual(d["cut"], config.LEAF_COVER_EXG_MIN)
        self.assertEqual(d["history"], {"upper": {}, "lower": {}})
        self.assertEqual(self.client.get("/pods/cover?days=x").status_code, 400)

    def test_run_without_frames_is_skipped_not_an_error(self):
        d = self.client.post("/pods/cover/run").get_json()
        self.assertEqual(d["upper"]["skipped"], "no frame on disk")
        self.assertEqual(d["lower"]["skipped"], "no frame on disk")
