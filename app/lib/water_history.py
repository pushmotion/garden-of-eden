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

# A sustained rise in the water line this large within an hour is a top-up:
# about a gallon on a Gardyn Home tank. Smaller is not called. The settled
# reading of a low tank was seen to wander 1.5 cm over a few hours with no
# refill (tower 1, 2026-12-18), so a one-centimetre threshold reported a
# top-up twice a day that never happened.
TOPUP_RISE_CM = 2.5
# Samples per hour in the five-minute log. The settled series looks back this
# far to call a top-up, and two events closer than this are one refill.
SAMPLES_PER_HOUR = 12
# Rolling-median window, in samples. A pump run empties a few centimetres of
# tank into the tower for about four minutes and the line returns inside ten,
# so it touches one or two consecutive samples; a window of seven (35 min)
# drops it while a refill, which takes longer and stays, survives.
SETTLE_WINDOW = 7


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


def settle(rows, window=SETTLE_WINDOW):
    """The series with each airgap replaced by the median of its neighbours.

    This is what the chart draws and what the detectors read. The raw log
    shows every pump run as a spike: the service's own reading catches the
    tank a few centimetres down while the water is up in the tower, and the
    first version of this module counted each return as a refill and summed
    the spikes into a daily drop larger than the tank.
    """
    if not rows:
        return []
    half = max(0, window // 2)
    values = [a for _, a in rows]
    out = []
    for i, (stamp, _) in enumerate(rows):
        chunk = sorted(values[max(0, i - half) : i + half + 1])
        mid = len(chunk) // 2
        median = chunk[mid] if len(chunk) % 2 else (chunk[mid - 1] + chunk[mid]) / 2.0
        out.append((stamp, median))
    return out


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


def find_topups(settled, rise_cm=TOPUP_RISE_CM, lookback=SAMPLES_PER_HOUR):
    """Timestamps where the settled line rose ``rise_cm`` within ``lookback``.

    Compared against the sample an hour earlier rather than the previous one,
    because a refill from a jug takes twenty or thirty minutes and no single
    five-minute step need clear the threshold. Hits inside one lookback of
    the previous hit belong to the same refill, reported at its first sample.
    """
    topups = []
    last_hit = None
    window = timedelta(seconds=lookback * 300)
    for i in range(lookback, len(settled)):
        if settled[i - lookback][1] - settled[i][1] < rise_cm:
            continue
        stamp = settled[i][0]
        if last_hit is None or stamp - last_hit > window:
            topups.append(stamp)
        last_hit = stamp
    return topups


def daily_drop_cm(settled, topups):
    """Average fall of the settled line per day between refills.

    Each stretch between top-ups contributes its net change (end minus start,
    never negative), which sensor jitter cannot inflate the way a sum of
    steps can. A stretch ends one lookback before a top-up's stamp and the
    next begins one after it: the stamp is where the rise was first *seen*,
    an hour-window after it began, so the samples around it are mid-refill.
    None when the stretches span under an hour in total.
    """
    if len(settled) < 2:
        return None
    guard = timedelta(seconds=SAMPLES_PER_HOUR * 300)
    fell = 0.0
    seconds = 0.0
    start = None
    prev = None
    for stamp, airgap in settled:
        if any(t - guard <= stamp <= t + guard for t in topups):
            if start is not None and prev is not None:
                fell += max(0.0, prev[1] - start[1])
                seconds += (prev[0] - start[0]).total_seconds()
                start = None
            continue
        if start is None:
            start = (stamp, airgap)
        prev = (stamp, airgap)
    if start is not None and prev is not None:
        fell += max(0.0, prev[1] - start[1])
        seconds += (prev[0] - start[0]).total_seconds()
    if seconds < 3600:
        return None
    return fell / (seconds / 86400.0)


def history(path, days, full_cm, empty_cm, capacity_gal, now=None, max_points=400):
    """The payload ``GET /distance/history`` returns."""
    now = now or datetime.now()
    days = max(1, min(int(days), 90))
    since = now - timedelta(days=days)
    rows = read_rows(path, since, now)
    settled = settle(rows)
    topups = find_topups(settled)
    points = []
    for stamp, airgap in downsample(settled, max_points):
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
        "topups": [t.isoformat(timespec="seconds") for t in topups],
        "drop_cm_per_day": daily_drop_cm(settled, topups),
    }
