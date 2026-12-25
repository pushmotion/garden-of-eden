"""Per-pod leaf cover from the camera captures.

What this measures is simple on purpose: the share of each pod site's patch
of the picture that is *green*. It is not plant identification and it is not
a health score. It is the one number a timelapse viewer reads off a frame by
eye, taken consistently every capture so the trend is worth more than any
single reading: cover that climbs is a plant filling in, cover that falls is
a harvest, a wilt or a leaf that moved out of the patch.

Green is the excess-green index, ``2G - R - B``, which a grey pod, a white
tower, the blue backdrop and a shadow all score near or below zero on, and a
leaf scores well above. A pixel counts as leaf above a fixed cut,
``LEAF_COVER_EXG_MIN`` (24 by default). A per-frame Otsu split was tried
first and measured against real captures from all three towers: on a frame
with no plants it found a split anyway and the floor had to do the work, and
on a wall-to-wall canopy it moved the split up into the leaves and called the
darker half of them "not leaf". A fixed cut is honest about what it is, and
the cameras' white balance is the one thing that moves it, which is why it is
a per-tower setting. Measured on lit frames: a plant-free upper picture
scores 2 %, a tower of seedlings 10 %, a full canopy 75 %.

Decoding goes through ffmpeg, as ``camera.frame_mean_luma`` already does: the
Pi has no image library and ffmpeg is a hard dependency of the timelapse
path. The frame is scaled to ``DECODE_WIDTH`` on the way out, so the pure
Python that follows touches ~20k pixels, not 300k.

Pod sites are circles the operator places on each camera's picture, in
coordinates normalised to the frame (``x``, ``y`` in 0..1 of width and
height, ``r`` in 0..1 of width), so one placement survives a change of
capture resolution. The cameras look up the tower at a steep angle, so sites
are not on any grid: they have to be placed by eye, once per tower. Until
they are, only the whole-frame figure is recorded.
"""

import csv
import datetime
import json
import logging
import os
import subprocess

import config
from app.lib.locking import file_lock
from app.lib.persist import write_json_atomic

logger = logging.getLogger(__name__)

CAMERAS = ("upper", "lower")
DECODE_WIDTH = 160
MIN_SITE_R = 0.01
MAX_SITE_R = 0.3


# ---------------------------------------------------------------------------
# Frame arithmetic
# ---------------------------------------------------------------------------


def decode_rgb(path, width=DECODE_WIDTH, run=subprocess.run):
    """``(width, height, rgb_bytes)`` of ``path`` scaled to ``width``, or None.

    One ffmpeg call. ``-lowres 2`` decodes the JPEG at a quarter size straight
    out of the DCT, which is the cheap part; ``scale=W:-2`` then pins the
    width whatever the capture resolution and keeps an even height.
    """
    try:
        proc = run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-lowres",
                "2",
                "-i",
                path,
                "-vf",
                f"scale={int(width)}:-2",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
    except Exception as exc:  # noqa: BLE001 - cover is advisory, never fatal
        logger.warning("Leaf cover: could not decode %s: %s", path, exc)
        return None
    data = proc.stdout
    if not data or len(data) % (3 * width):
        return None
    return int(width), len(data) // (3 * int(width)), data


def excess_green(rgb):
    """``2G - R - B`` per pixel of an RGB24 byte string."""
    return [2 * rgb[i + 1] - rgb[i] - rgb[i + 2] for i in range(0, len(rgb), 3)]


def mean_luma(rgb):
    """Rec.601 luma, 0..255, of an RGB24 byte string; 0 for no pixels."""
    n = len(rgb) // 3
    if not n:
        return 0.0
    total = 0
    for i in range(0, len(rgb), 3):
        total += 299 * rgb[i] + 587 * rgb[i + 1] + 114 * rgb[i + 2]
    return total / (1000.0 * n)


def leaf_mask(exg, cut):
    """True where a pixel counts as leaf: excess green above ``cut``."""
    return [v > cut for v in exg]


def site_fraction(mask, width, height, site):
    """Leaf share, 0..1, of the circle ``site`` (normalised ``x``, ``y``, ``r``);
    None for a circle that covers no pixel."""
    cx, cy, r = site["x"] * width, site["y"] * height, site["r"] * width
    x0, x1 = max(0, int(cx - r)), min(width - 1, int(cx + r) + 1)
    y0, y1 = max(0, int(cy - r)), min(height - 1, int(cy + r) + 1)
    inside = hit = 0
    rr = r * r
    for y in range(y0, y1 + 1):
        dy = y + 0.5 - cy
        row = y * width
        for x in range(x0, x1 + 1):
            dx = x + 0.5 - cx
            if dx * dx + dy * dy <= rr:
                inside += 1
                if mask[row + x]:
                    hit += 1
    return hit / inside if inside else None


def analyze(path, sites, decode=decode_rgb, min_luma=None, cut=None):
    """Leaf cover of the frame at ``path``: ``{"luma", "cut", "frame",
    "sites": {id: percent}}``, or ``{"skipped": reason}``.

    ``sites`` maps pod id (str) to a normalised circle. A frame darker than
    ``min_luma`` (default ``LEAF_COVER_MIN_LUMA``) is skipped: with the light
    off, excess green is sensor noise.
    """
    if min_luma is None:
        min_luma = config.LEAF_COVER_MIN_LUMA
    if cut is None:
        cut = config.LEAF_COVER_EXG_MIN
    frame = decode(path)
    if frame is None:
        return {"skipped": "could not decode frame"}
    width, height, rgb = frame
    luma = mean_luma(rgb)
    if luma < min_luma:
        return {"skipped": f"too dark (luma {luma:.0f} < {min_luma})", "luma": round(luma, 1)}
    mask = leaf_mask(excess_green(rgb), cut)
    out = {
        "luma": round(luma, 1),
        "cut": cut,
        "frame": round(100.0 * sum(mask) / len(mask), 1),
        "sites": {},
    }
    for pod_id, site in (sites or {}).items():
        share = site_fraction(mask, width, height, site)
        if share is not None:
            out["sites"][str(pod_id)] = round(100.0 * share, 1)
    return out


# ---------------------------------------------------------------------------
# Site placements
# ---------------------------------------------------------------------------


def _clean_site(raw):
    try:
        x, y, r = float(raw["x"]), float(raw["y"]), float(raw["r"])
    except (KeyError, TypeError, ValueError):
        return None
    if not all(v == v for v in (x, y, r)):  # NaN
        return None
    return {
        "x": min(1.0, max(0.0, x)),
        "y": min(1.0, max(0.0, y)),
        "r": min(MAX_SITE_R, max(MIN_SITE_R, r)),
    }


def normalize_sites(data):
    """``{"upper": {"<pod id>": {x, y, r}}, "lower": {...}}`` with every entry
    valid, every pod id in 1..POD_COUNT, and a pod on at most one camera (a
    site is in one picture or the other; the later camera wins)."""
    out = {cam: {} for cam in CAMERAS}
    seen = set()
    if not isinstance(data, dict):
        return out
    for cam in CAMERAS:
        entries = data.get(cam) or {}
        if not isinstance(entries, dict):
            continue
        for key, raw in entries.items():
            try:
                pod_id = int(key)
            except (TypeError, ValueError):
                continue
            if not 1 <= pod_id <= config.POD_COUNT:
                continue
            site = _clean_site(raw if isinstance(raw, dict) else {})
            if site is None:
                continue
            for other in CAMERAS:
                out[other].pop(str(pod_id), None)
            out[cam][str(pod_id)] = site
            seen.add(pod_id)
    return out


def load_sites():
    try:
        with open(config.POD_SITES_FILE) as fh:
            return normalize_sites(json.load(fh))
    except (FileNotFoundError, ValueError):
        return normalize_sites({})


def save_sites(data):
    sites = normalize_sites(data)
    with file_lock(config.POD_SITES_FILE + ".lock"):
        write_json_atomic(config.POD_SITES_FILE, sites)
    return sites


# ---------------------------------------------------------------------------
# The log
# ---------------------------------------------------------------------------


def record(cam, path, now=None, sites=None, decode=decode_rgb):
    """Analyse the frame at ``path`` for ``cam`` and append the result to
    ``LEAF_COVER_FILE`` (``stamp,camera,site,percent``; site is ``frame`` or a
    pod id). Returns the analysis. Never raises."""
    try:
        if sites is None:
            sites = load_sites()
        result = analyze(path, sites.get(cam, {}), decode=decode)
        if "skipped" in result:
            logger.info("Leaf cover: %s frame skipped: %s", cam, result["skipped"])
            return result
        stamp = (now or datetime.datetime.now()).replace(microsecond=0).isoformat()
        rows = [[stamp, cam, "frame", result["frame"]]]
        rows += [[stamp, cam, pod_id, pct] for pod_id, pct in sorted(result["sites"].items())]
        log = config.LEAF_COVER_FILE
        with file_lock(log + ".lock"):
            new = not os.path.exists(log)
            with open(log, "a", newline="") as fh:
                writer = csv.writer(fh)
                if new:
                    writer.writerow(["stamp", "camera", "site", "percent"])
                writer.writerows(rows)
        return result
    except Exception as exc:  # noqa: BLE001 - never let cover take a capture down
        logger.warning("Leaf cover: %s frame not recorded: %s", cam, exc)
        return {"skipped": str(exc)}


def _parse_stamp(text):
    try:
        return datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def history(days=14, now=None, path=None, max_points=200):
    """``{"<cam>": {"<site>": {"latest": {"at", "percent"}, "points": [[iso,
    pct], ...]}}}`` over the last ``days``; sites are ``frame`` and pod ids.
    Missing file: empty. Points are thinned to ``max_points`` per series,
    keeping the newest."""
    now = now or datetime.datetime.now()
    since = now - datetime.timedelta(days=max(1, min(90, int(days))))
    series = {cam: {} for cam in CAMERAS}
    path = path or config.LEAF_COVER_FILE
    try:
        with open(path, newline="") as fh:
            for row in csv.reader(fh):
                if len(row) < 4:
                    continue
                stamp = _parse_stamp(row[0])
                if stamp is None or stamp < since or row[1] not in series:
                    continue
                try:
                    pct = float(row[3])
                except ValueError:
                    continue
                series[row[1]].setdefault(row[2], []).append((stamp, pct))
    except FileNotFoundError:
        pass
    out = {}
    for cam, sites in series.items():
        out[cam] = {}
        for site, points in sites.items():
            points.sort()
            if len(points) > max_points:
                step = len(points) / max_points
                points = [points[int(i * step)] for i in range(max_points)] + points[-1:]
            out[cam][site] = {
                "latest": {"at": points[-1][0].isoformat(), "percent": points[-1][1]},
                "points": [[t.isoformat(), p] for t, p in points],
            }
    return out
