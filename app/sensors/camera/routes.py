import logging

from flask import Blueprint, jsonify, send_file

import config
from app.lib import state as state_lib

from . import camera

logger = logging.getLogger(__name__)

camera_blueprint = Blueprint("camera", __name__)


def _serve(capture_fn, path):
    try:
        capture_fn()
    except FileNotFoundError:
        return jsonify(error="fswebcam not installed on this host"), 503
    except Exception as exc:
        logger.error("Camera capture failed: %s", exc)
        return jsonify(error=f"camera capture failed: {exc}"), 503
    return send_file(path, mimetype="image/jpeg")


@camera_blueprint.route("/health", methods=["GET"])
def health():
    """Whether each camera's last scheduled capture worked.

    Read from the state the MQTT service persists after every capture, the
    same verdict it publishes to Home Assistant's Camera Connected sensors.
    Taking a capture here would contend with the service for the USB node.
    ``connected`` is None until the service has captured once since boot.
    """
    state = state_lib.load_state()
    return jsonify(
        {
            cam: {
                "connected": state.get(f"camera_{cam}_connected"),
                "checked_at": state.get(f"camera_{cam}_checked_at"),
                "error": state.get(f"camera_{cam}_error"),
            }
            for cam in ("upper", "lower")
        }
    )


@camera_blueprint.route("/upper", methods=["GET"])
def upper():
    return _serve(camera.capture_upper, config.UPPER_IMAGE_PATH)


@camera_blueprint.route("/lower", methods=["GET"])
def lower():
    return _serve(camera.capture_lower, config.LOWER_IMAGE_PATH)


@camera_blueprint.route("/timelapse/<cam>", methods=["GET"])
def get_timelapse(cam):
    if cam not in camera.CAMERAS:
        return jsonify(error="unknown camera"), 400
    path = camera.timelapse_path(cam)
    # has_video, not os.path.exists: a build that silently produced a 48-byte
    # stub must not be served as a working clip with a 200.
    if not camera.has_video(cam):
        return jsonify(error="no timelapse yet — generate one"), 404
    return send_file(path, mimetype="video/mp4")


@camera_blueprint.route("/timelapse/<cam>/status", methods=["GET"])
def timelapse_status(cam):
    """How much history is archived, so the UI can explain an empty player
    instead of showing a blank video box."""
    if cam not in camera.CAMERAS:
        return jsonify(error="unknown camera"), 400
    stats = camera.frame_stats(cam)
    stats["min_frames"] = config.TIMELAPSE_MIN_FRAMES
    stats["ready"] = stats["frames"] >= config.TIMELAPSE_MIN_FRAMES
    stats["has_video"] = camera.has_video(cam)
    stats["interval_seconds"] = config.IMAGE_INTERVAL_SECONDS
    return jsonify(stats)


@camera_blueprint.route("/timelapse/<cam>", methods=["POST"])
def make_timelapse(cam):
    if cam not in camera.CAMERAS:
        return jsonify(error="unknown camera"), 400
    try:
        camera.generate_timelapse(cam)
    except FileNotFoundError as exc:
        return jsonify(error=str(exc)), 404
    except Exception as exc:
        logger.error("Timelapse generation failed: %s", exc)
        return jsonify(error=f"generation failed: {exc}"), 503
    return jsonify(message=f"{cam} timelapse generated"), 200
