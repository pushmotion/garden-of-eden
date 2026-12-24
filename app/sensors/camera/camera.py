"""Capture stills from the Gardyn USB cameras via fswebcam.

Shared by the REST camera endpoints and the MQTT image publisher so capture
behavior lives in one place.
"""

import datetime
import glob
import logging
import os
import re
import shutil
import subprocess
import threading

import config
from app.lib.locking import file_lock

logger = logging.getLogger(__name__)


# One capture at a time, process-wide. Two fswebcam runs against the same USB
# node fail, and there are three callers that can overlap: the MQTT service's
# hourly publish thread, the thread `refresh/all` spawns, and the REST camera
# endpoints. Serialising here rather than in each caller means a new caller
# cannot reintroduce the collision by forgetting.
#
# This does not cover the Flask process racing the MQTT service -- separate
# processes need a file lock for that -- but it does cover every overlap within
# one process, which includes the easiest to trigger (Refresh All landing on
# top of the hourly capture).
_capture_lock = threading.Lock()


class CameraError(RuntimeError):
    """fswebcam ran but produced no usable image (camera unplugged, dead, or
    the frame it delivered was torn)."""


# Markers that may appear inside entropy-coded scan data without ending it.
_RST_FIRST, _RST_LAST = 0xD0, 0xD7
# Markers that may legitimately follow a scan in a multi-scan file (tables for
# the next scan, or the next scan itself). A camera's baseline MJPEG has one
# scan, but a second one is not damage.
_INTER_SCAN_MARKERS = {0xC4, 0xDB, 0xDD, 0xDA}


def torn_frame_reason(data):
    """Why ``data`` is not one whole JPEG frame, or None if it is.

    This is a structural walk, not a decode: every header segment must fit,
    the scan must run to an EOI marker, and nothing but byte stuffing, restart
    markers and inter-scan tables may appear inside it. Restart markers must
    arrive in order when the frame uses them. It catches the common UVC
    failures -- a frame cut short, or two frames spliced together -- without
    the Huffman decode that would be too slow in Python on a Pi Zero.

    Bytes after the EOI are ignored: fswebcam dumps the whole V4L2 buffer, and
    uvcvideo sizes that for the camera's largest frame, so the JPEG is followed
    by megabytes of zero padding.
    """
    n = len(data)
    if not data.startswith(b"\xff\xd8"):
        return "frame does not start with a JPEG SOI marker"
    pos = 2
    restart_interval = 0
    expected_rst = 0
    scans = 0
    while True:
        if pos + 2 > n:
            return "frame ends inside the headers (no scan, no EOI)"
        if data[pos] != 0xFF:
            return f"expected a marker at byte {pos}, found 0x{data[pos]:02x}"
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte before a marker
            pos += 1
            continue
        if marker == 0xD8:
            return "a second SOI marker inside the headers"
        if marker == 0xD9:
            return "EOI before any scan data" if not scans else None
        if _RST_FIRST <= marker <= _RST_LAST or marker == 0x01:
            pos += 2  # standalone marker, no length
            continue
        if pos + 4 > n:
            return "frame ends inside a segment header"
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        if length < 2 or pos + 2 + length > n:
            return f"segment 0x{marker:02x} at byte {pos} overruns the frame"
        if marker == 0xDD and length >= 4:
            restart_interval = int.from_bytes(data[pos + 4 : pos + 6], "big")
            expected_rst = 0
        pos += 2 + length
        if marker != 0xDA:
            continue
        # Entropy-coded data: walk marker to marker until something ends it.
        scans += 1
        while True:
            ff = data.find(b"\xff", pos)
            if ff < 0 or ff + 1 >= n:
                return "scan runs off the end of the frame (no EOI marker)"
            nxt = data[ff + 1]
            if nxt == 0x00:  # stuffed 0xFF data byte
                pos = ff + 2
                continue
            if nxt == 0xFF:  # fill byte
                pos = ff + 1
                continue
            if _RST_FIRST <= nxt <= _RST_LAST:
                if restart_interval:
                    got = nxt - _RST_FIRST
                    if got != expected_rst:
                        return f"restart marker RST{got} where RST{expected_rst} was due"
                    expected_rst = (expected_rst + 1) % 8
                pos = ff + 2
                continue
            if nxt == 0xD9:
                return None
            if nxt in _INTER_SCAN_MARKERS:
                pos = ff
                break
            if nxt == 0xD8:
                return "a second frame starts inside the scan (spliced frames)"
            return f"unexpected marker 0x{nxt:02x} inside the scan"


def resolve_device(device):
    """Return the /dev/videoN node behind ``device``.

    A symlink (``/dev/v4l/by-path/...``, ``/dev/gardyn-upper``) is followed; a
    plain node or a path that does not exist is returned unchanged, so the
    error fswebcam reports still names what the operator configured.
    """
    if os.path.islink(device):
        return os.path.realpath(device)
    return device


def capture(device, output_path, resolution=None):
    """Capture a frame from ``device`` to ``output_path``.

    Returns the output path on success, or raises CameraError,
    CalledProcessError or OSError. Blocks while another capture is in flight.

    fswebcam exits 0 when the device is missing and writes nothing, so the
    result is judged by the image, not the exit code (upstream iot-root#144).
    Any earlier frame is removed first, because fswebcam leaves the old file in
    place when it fails and a stale frame would otherwise pass for a fresh one.

    A frame that *was* written is not trusted either. fswebcam decodes and
    re-encodes every frame, and libjpeg silently repairs damage, so a frame cut
    short or spliced by a flaky USB link is saved as a valid JPEG of a torn
    picture. With CAMERA_CHECK_FRAMES the raw frame the camera delivered is
    dumped beside the image and checked structurally; a torn one is kept as
    ``<output>.torn`` for diagnosis and CameraError is raised. Checking a raw
    frame only makes sense when it is the frame in the image, so one frame is
    captured rather than the two the MQTT path used to average -- on an MJPEG
    camera the averaging bought nothing visible anyway.
    """
    resolution = resolution or config.CAMERA_RESOLUTION
    # Accept /dev/v4l/by-path/... (and any other symlink) as the device. Those
    # names pin a camera to its USB port, which matters when the two cameras
    # share vendor:product and no serial, so /dev/videoN follows whichever
    # enumerated first. fswebcam cannot be handed the by-path name itself: it
    # parses "a:b" as source:device, and by-path names contain colons.
    device = resolve_device(device)
    raw_path = output_path + ".raw"
    cmd = [
        "fswebcam",
        "-d",
        device,
        "--no-banner",
        "-r",
        resolution,
        # Ask for MJPEG explicitly. A UVC camera keeps whatever format it last
        # used, so two identical cameras can come up one MJPEG and one YUYV,
        # and only an MJPEG raw frame can be checked for tearing below.
        "-p",
        "MJPEG",
        "-S",
        "2",  # skip initial frames so exposure settles
        "-F",
        "1",
    ]
    if config.CAMERA_CHECK_FRAMES:
        cmd += ["--dumpframe", raw_path]
    cmd.append(output_path)
    with _capture_lock, file_lock(config.STATE_FILE + ".camera.lock"):
        logger.info("Capturing image from %s -> %s", device, output_path)
        for stale in (output_path, raw_path):
            try:
                os.remove(stale)
            except FileNotFoundError:
                pass
        try:
            result = subprocess.run(
                cmd, capture_output=True, check=True, timeout=CAPTURE_TIMEOUT_SECONDS
            )
            if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
                stderr = (result.stderr or b"").decode(errors="replace").strip()
                detail = f": {stderr}" if stderr else ""
                raise CameraError(
                    f"fswebcam wrote no image from {device} (is the camera connected?){detail}"
                )
            if config.CAMERA_CHECK_FRAMES:
                _reject_if_torn(device, output_path, raw_path)
        finally:
            # The dump is the camera's whole V4L2 buffer, megabytes on a tmpfs
            # /tmp, so never leave it behind.
            try:
                os.remove(raw_path)
            except FileNotFoundError:
                pass
    return output_path


def _reject_if_torn(device, output_path, raw_path):
    """Raise CameraError if the raw frame behind ``output_path`` is torn.

    Fails *open* when there is no raw frame to judge (an fswebcam without
    ``--dumpframe``): a check that cannot run must not stop captures.
    """
    try:
        with open(raw_path, "rb") as fh:
            raw = fh.read()
    except OSError:
        logger.warning("No raw frame dumped for %s; skipping the torn-frame check", device)
        return
    reason = torn_frame_reason(raw)
    if reason is None:
        return
    torn_path = output_path + ".torn"
    try:
        os.replace(output_path, torn_path)
    except OSError:
        torn_path = None
    kept = f"; image kept as {torn_path}" if torn_path else ""
    raise CameraError(f"torn frame from {device}: {reason}{kept}")


def capture_upper():
    return capture(config.UPPER_CAMERA_DEVICE, config.UPPER_IMAGE_PATH)


def capture_lower():
    return capture(config.LOWER_CAMERA_DEVICE, config.LOWER_IMAGE_PATH)


# --- Timelapse: archive frames over time, assemble into mp4 with ffmpeg --------

CAMERAS = ("upper", "lower")


def _frames_dir(cam):
    path = os.path.join(config.TIMELAPSE_DIR, cam)
    os.makedirs(path, exist_ok=True)
    return path


def timelapse_path(cam):
    """Path to the assembled mp4 for ``cam`` (may not exist yet)."""
    return os.path.join(config.TIMELAPSE_DIR, f"{cam}.mp4")


# An MP4 that failed to encode is still a *structurally valid* MP4: ffmpeg writes
# the `ftyp`/`free`/`mdat` header before it has a single frame, which lands at
# exactly 48 bytes. So neither the file existing nor ffmpeg's exit status proves
# a build produced video -- see generate_timelapse(). A real clip is kilobytes
# even for one frame, so anything this small is an empty container.
MIN_VIDEO_BYTES = 1024

# A stalled UVC camera used to block fswebcam forever while this process held the
# cross-process camera lock, so the MQTT image publish and Refresh All queued
# behind it indefinitely. Captures are a few seconds; encodes on a Zero W run
# about five minutes for a full archive.
CAPTURE_TIMEOUT_SECONDS = 60
ENCODE_TIMEOUT_SECONDS = 1800

# ffmpeg's image2 demuxer stops at the first frame it cannot read, so a single
# unusable file truncates the whole clip from that point -- and still exits 0.
# One zero-byte frame, archived while a tower's cameras were unplugged, cut a
# 225-frame timelapse down to 2. A real 640x480 capture is tens of kilobytes.
MIN_FRAME_BYTES = 1024


def frame_mean_luma(path):
    """Mean luminance of a frame, 0-255, or None if it cannot be determined.

    Scaling an image to a single pixel *is* its mean, so this is one cheap
    ffmpeg call rather than an image library -- and ffmpeg is already a hard
    dependency of the timelapse path.
    """
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                path,
                "-vf",
                "scale=1:1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        return proc.stdout[0] if proc.stdout else None
    except Exception:  # noqa: BLE001 - brightness is advisory, never fatal
        return None


def is_too_dark(path):
    """True when a frame is lights-off black and not worth keeping.

    Fails *open*: a frame whose brightness cannot be measured is kept. Dropping
    a good frame is worse than keeping a dark one, and this runs unattended.
    """
    if not config.TIMELAPSE_MIN_LUMA:
        return False
    luma = frame_mean_luma(path)
    return luma is not None and luma < config.TIMELAPSE_MIN_LUMA


_YAVG_RE = re.compile(r"^lavfi\.signalstats\.YAVG=([\d.]+)", re.MULTILINE)
_FRAME_RE = re.compile(r"^frame:(\d+)", re.MULTILINE)


def scan_mean_luma(folder):
    """Mean luma for every frame in ``folder``, in one ffmpeg pass.

    Returns a list aligned with ``sorted(glob("*.jpg"))``, or None when the scan
    cannot be trusted.

    Spawning one ffmpeg per frame costs ~1.3s on a Pi Zero W -- 12 minutes for a
    579-frame archive, almost all of it process startup. One pass at 1/8 DCT-
    scaled decode does the same work in ~0.26s per frame.

    ``-lowres 3`` decodes JPEG at an eighth of full size straight out of the DCT,
    which is far cheaper than a full decode and leaves the mean unchanged for
    this purpose: measured against a full decode the values agreed to within
    0.1% (92.58 vs 92.51, 121.55 vs 121.47).

    signalstats rather than the cheaper ``scale=1:1`` trick used for single
    frames, because it prints a ``frame:N`` marker per reading. A bare byte
    stream gives no way to notice a skipped frame, and a misaligned index here
    would quarantine the *wrong* file -- so alignment has to be checkable.
    """
    frames = sorted(glob.glob(os.path.join(folder, "*.jpg")))
    if not frames:
        return []
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-lowres",
                "3",
                "-f",
                "image2",
                "-pattern_type",
                "glob",
                "-i",
                os.path.join(folder, "*.jpg"),
                "-vf",
                "signalstats,metadata=print:file=-",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=1800,
        )
        out = proc.stdout.decode("utf-8", "replace")
        values = [float(v) for v in _YAVG_RE.findall(out)]
        indices = [int(i) for i in _FRAME_RE.findall(out)]
    except Exception:  # noqa: BLE001 - the caller falls back to per-frame
        logger.warning("Bulk luma scan failed for %s; falling back", folder)
        return None

    # Refuse to guess. ffmpeg's image2 demuxer stops at the first frame it
    # cannot read, so a short or gappy result means the index->file mapping is
    # wrong, and acting on it would move frames that are perfectly good.
    if len(values) != len(frames) or indices != list(range(len(frames))):
        logger.warning(
            "Bulk luma scan for %s returned %d readings for %d frames; falling back",
            folder,
            len(values),
            len(frames),
        )
        return None
    return values


def prune_dark_frames(cam):
    """Quarantine already-archived dark frames. Returns how many were moved.

    For archives captured before the brightness check existed; ordinary captures
    are filtered at archive time so the weekly build stays fast.
    """
    folder = _frames_dir(cam)
    reject_dir = os.path.join(folder, "rejected")
    frames = sorted(glob.glob(os.path.join(folder, "*.jpg")))
    threshold = config.TIMELAPSE_MIN_LUMA
    if not threshold or not frames:
        return 0

    lumas = scan_mean_luma(folder)
    if lumas is None:
        # One process per frame: correct but ~5x slower. Only reached when the
        # bulk scan could not be verified.
        lumas = [frame_mean_luma(f) for f in frames]

    moved = 0
    for frame, luma in zip(frames, lumas):
        if luma is None or luma >= threshold:
            continue
        os.makedirs(reject_dir, exist_ok=True)
        shutil.move(frame, os.path.join(reject_dir, os.path.basename(frame)))
        moved += 1
    if moved:
        logger.info("Quarantined %d dark %s frames", moved, cam)
    return moved


def has_video(cam):
    """True when an assembled clip exists *and* is more than an empty container.

    Deliberately not ``os.path.exists``: that reported "ready" for months on a
    tower whose every build had silently produced a 48-byte stub.
    """
    try:
        return os.path.getsize(timelapse_path(cam)) >= MIN_VIDEO_BYTES
    except OSError:
        return False


def archive_frame(src_path, cam):
    """Save a timestamped copy of ``src_path`` into the timelapse archive and
    prune to TIMELAPSE_MAX_FRAMES. Best-effort: never raises."""
    try:
        # A failed capture leaves a zero-byte file behind. Archiving it poisons
        # every future build, because the encoder stops there -- so reject it at
        # the door rather than discovering it weeks later in a truncated clip.
        if os.path.getsize(src_path) < MIN_FRAME_BYTES:
            logger.warning(
                "Not archiving %s frame: source is %d bytes, capture likely failed",
                cam,
                os.path.getsize(src_path),
            )
            return
        # Captures run hourly around the clock; the lights-off ones are black
        # and only dilute the timelapse. Cheaper to reject here than to decode
        # the whole archive at build time.
        if is_too_dark(src_path):
            logger.info("Not archiving %s frame: too dark (lights off)", cam)
            return
        folder = _frames_dir(cam)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy(src_path, os.path.join(folder, f"{stamp}.jpg"))
        frames = sorted(glob.glob(os.path.join(folder, "*.jpg")))
        for stale in frames[: max(0, len(frames) - config.TIMELAPSE_MAX_FRAMES)]:
            os.remove(stale)
    except Exception as exc:  # noqa: BLE001 - archiving must never break capture
        logger.error("Timelapse archive failed for %s: %s", cam, exc)


def _frame_stamp(path):
    """Parse the capture time back out of an archived frame's filename."""
    try:
        name = os.path.basename(path).split(".")[0]
        return datetime.datetime.strptime(name, "%Y%m%d-%H%M%S").isoformat()
    except ValueError:
        return None


def framerate_for(count):
    """Frame rate to assemble ``count`` frames at.

    A week of hourly frames at the full rate is only a few seconds long, so slow
    short archives down toward TIMELAPSE_TARGET_SECONDS rather than letting them
    flash past. Never below 1fps, never above TIMELAPSE_FPS.
    """
    target = count / float(max(1, config.TIMELAPSE_TARGET_SECONDS))
    return max(1, min(config.TIMELAPSE_FPS, int(round(target))))


def clip_seconds(count):
    """How long the assembled clip would run, at the rate framerate_for picks."""
    if not count:
        return 0.0
    return round(count / float(framerate_for(count)), 1)


def frame_stats(cam):
    """Archived frame count plus first/last capture times, so the UI can say how
    much history exists before a build is worth doing."""
    frames = sorted(glob.glob(os.path.join(_frames_dir(cam), "*.jpg")))
    return {
        "frames": len(frames),
        "first": _frame_stamp(frames[0]) if frames else None,
        "last": _frame_stamp(frames[-1]) if frames else None,
        "seconds": clip_seconds(len(frames)),
    }


def generate_timelapse(cam):
    """Assemble the archived frames for ``cam`` into an mp4. Raises
    FileNotFoundError if no frames have been archived yet."""
    folder = _frames_dir(cam)
    frames = glob.glob(os.path.join(folder, "*.jpg"))
    if not frames:
        raise FileNotFoundError("no frames archived yet")

    # Quarantine anything the encoder would choke on. Moved aside rather than
    # deleted -- they are worthless as video but they are still evidence of when
    # a camera was failing, and this runs unattended.
    unusable = [f for f in frames if os.path.getsize(f) < MIN_FRAME_BYTES]
    if unusable:
        reject_dir = os.path.join(folder, "rejected")
        os.makedirs(reject_dir, exist_ok=True)
        for bad in unusable:
            logger.warning(
                "Quarantining unusable %s frame %s (%d bytes)",
                cam,
                os.path.basename(bad),
                os.path.getsize(bad),
            )
            shutil.move(bad, os.path.join(reject_dir, os.path.basename(bad)))
        frames = [f for f in frames if f not in set(unusable)]
        if not frames:
            raise FileNotFoundError("no usable frames archived yet")
    out = timelapse_path(cam)
    cmd = [
        "ffmpeg",
        # Without this ffmpeg reads stdin looking for interactive keys. Under a
        # service (or any non-tty parent) stdin is at EOF, which it takes as the
        # "q" quit key: it writes the container header, stops before the first
        # frame, and **exits 0**. That produced a 48-byte mp4 on a live tower for
        # three weeks while every build reported success.
        "-nostdin",
        "-y",
        "-framerate",
        str(framerate_for(len(frames))),
        "-pattern_type",
        "glob",
        "-i",
        os.path.join(folder, "*.jpg"),
        "-c:v",
        "libx264",
        "-preset",
        config.TIMELAPSE_PRESET,
        "-pix_fmt",
        "yuv420p",
        out,
    ]
    logger.info("Assembling timelapse for %s (%d frames) -> %s", cam, len(frames), out)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        check=True,
        stdin=subprocess.DEVNULL,
        timeout=ENCODE_TIMEOUT_SECONDS,
    )

    # check=True is not enough on its own: the failure mode above exits 0. Verify
    # the artifact instead of trusting the status, so a build that produced no
    # video fails loudly here rather than being served as a broken clip.
    size = os.path.getsize(out) if os.path.exists(out) else 0
    if size < MIN_VIDEO_BYTES:
        stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(
            f"ffmpeg produced no video for {cam} ({size} bytes from {len(frames)} "
            f"frames); last output: {stderr[-500:] or '(none)'}"
        )
    # Size alone is not enough either: a 2-frame clip out of 225 was 66 KB and
    # sailed past the byte check. Compare what the file actually contains with
    # what went in. Best-effort -- a missing or unhappy ffprobe must not fail an
    # otherwise good build.
    encoded = _encoded_frame_count(out)
    if encoded is not None and encoded < len(frames) * 0.9:
        raise RuntimeError(
            f"ffmpeg encoded only {encoded} of {len(frames)} frames for {cam}; "
            "the archive likely contains a frame it cannot read"
        )

    logger.info(
        "Timelapse for %s assembled: %d bytes, %s frames",
        cam,
        size,
        encoded if encoded is not None else len(frames),
    )
    return out


def _encoded_frame_count(path):
    """Frames actually present in ``path``, or None if ffprobe cannot say."""
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-count_frames",
                "-show_entries",
                "stream=nb_read_frames",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=300,
        )
        return int(proc.stdout.decode().strip())
    except Exception:  # noqa: BLE001 - verification is advisory, never fatal
        return None
