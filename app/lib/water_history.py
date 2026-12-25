"""Read the tower's water log into a series the web UI can chart.

The MQTT service is the only reader of the ultrasonic sensor, and it persists
each verdict to the state file. A cron job on each tower appends that
persisted airgap to a CSV every five minutes (``logged_at,airgap_cm,
service_read_at,pump_duty``). Nothing here touches the sensor: this module
only reads that file, so it is safe to call from the API while the service
polls.

Everything derived (percent, gallons) goes through ``tank_readings`` so the
chart cannot disagree with the tile beside it or with Home Assistant.
"""

import csv
from datetime import datetime, timedelta

from app.lib.water import tank_readings

# A rise in the water line this large between two consecutive samples is a
# top-up, not noise. The sensor jitters by a few millimetres; a watering run
# moves the line by less than this and in the other direction.
TOPUP_RISE_CM = 1.0


def _parse_stamp(value):
    try:
        return datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None


def read_rows(path, since, now=None):
    """Yield ``(logged_at, airgap_cm)`` for rows logged at or after ``since``.

    Rows with no reading (the service had none when the job ran) are skipped
    rather than drawn as zero. A missing file is an empty series: a tower
    without the logging job gets an empty chart, not a 500.
    """
    rows = []
    try:
        with open(path, newline="") as fh:
            for row in csv.reader(fh):
                # The logging job only writes the header when it creates the
                # file, so a log that predates the header line (every tower
                # in the fleet) has none: a row whose first cell is not a
                # timestamp is the header, or junk, and is skipped either way.
                if len(row) < 2:
                    continue
                stamp = _parse_stamp(row[0])
                if stamp is None or stamp < since:
                    continue
                if now is not None and stamp > now:
                    continue
                try:
                    airgap = float(row[1])
                except ValueError:
                    continue
                rows.append((stamp, airgap))
    except (FileNotFoundError, PermissionError):
        return []
    rows.sort(key=lambda r: r[0])
    return rows


def downsample(rows, max_points):
    """Keep at most ``max_points`` rows, evenly spaced, always keeping the last.

    The log has a row every five minutes, so thirty days is over eight thousand
    rows: far more than a phone needs to draw and more JSON than a Zero W
    should serialise per page load.
    """
    if max_points <= 0 or len(rows) <= max_points:
        return list(rows)
    step = len(rows) / float(max_points)
    picked = [rows[int(i * step)] for i in range(max_points)]
    if picked[-1] is not rows[-1]:
        picked[-1] = rows[-1]
    return picked


def find_topups(rows, rise_cm=TOPUP_RISE_CM):
    """Timestamps where the water line rose by ``rise_cm`` or more.

    Detected on the full-resolution rows, before downsampling, so a top-up
    between two kept samples is still reported.
    """
    topups = []
    for (_, prev), (stamp, cur) in zip(rows, rows[1:]):
        if prev - cur >= rise_cm:
            topups.append(stamp)
    return topups


def daily_drop_cm(rows):
    """Average fall of the water line per day, ignoring top-ups.

    Sums only the segments where the line fell or held, divides by the time
    those segments span. None when there is under an hour of data.
    """
    fell = 0.0
    seconds = 0.0
    for (t0, a0), (t1, a1) in zip(rows, rows[1:]):
        delta = a1 - a0
        if delta < -TOPUP_RISE_CM:
            continue  # a top-up: not consumption
        fell += max(0.0, delta)
        seconds += (t1 - t0).total_seconds()
    if seconds < 3600:
        return None
    return fell / (seconds / 86400.0)


def history(path, days, full_cm, empty_cm, capacity_gal, now=None, max_points=400):
    """The payload ``GET /distance/history`` returns."""
    now = now or datetime.now()
    days = max(1, min(int(days), 90))
    since = now - timedelta(days=days)
    rows = read_rows(path, since, now)
    points = []
    for stamp, airgap in downsample(rows, max_points):
        r = tank_readings(airgap, full_cm, empty_cm, capacity_gal)
        points.append(
            {
                "t": stamp.isoformat(timespec="seconds"),
                "airgap_cm": airgap,
                "percent": r["percent"],
                "gallons": r["gallons"],
            }
        )
    return {
        "days": days,
        "samples": len(rows),
        "points": points,
        "topups": [t.isoformat(timespec="seconds") for t in find_topups(rows)],
        "drop_cm_per_day": daily_drop_cm(rows),
    }
