import logging
import os

from flask import Blueprint, jsonify, request

import config
from app.lib import leaf_cover
from app.lib import pods as pods_lib

logger = logging.getLogger(__name__)

pods_blueprint = Blueprint("pods", __name__)


@pods_blueprint.route("", methods=["GET"])
def get_pods():
    return jsonify(
        {
            "pods": pods_lib.load_pods(),
            "shapes": pods_lib.SHAPES,
            "catalog": pods_lib.load_catalog(),
        }
    )


@pods_blueprint.route("", methods=["POST"])
def set_pods():
    data = request.get_json(silent=True)
    if not isinstance(data, list):
        return jsonify(error="expected a JSON list of pods"), 400
    return jsonify(pods_lib.save_pods(data))


@pods_blueprint.route("/<int:pod_id>", methods=["POST"])
def set_one(pod_id):
    data = request.get_json(silent=True) or {}
    return jsonify(pods_lib.set_pod(pod_id, name=data.get("name"), symbols=data.get("symbols")))


@pods_blueprint.route("/sites", methods=["GET"])
def get_sites():
    """Where each pod sits in each camera's picture (normalised circles)."""
    return jsonify(leaf_cover.load_sites())


@pods_blueprint.route("/sites", methods=["POST"])
def set_sites():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="expected {upper: {pod: {x, y, r}}, lower: {...}}"), 400
    return jsonify(leaf_cover.save_sites(data))


@pods_blueprint.route("/cover", methods=["GET"])
def get_cover():
    """Leaf cover history per camera and pod site, newest reading first."""
    try:
        days = int(request.args.get("days", 14))
    except ValueError:
        return jsonify(error="days must be an integer"), 400
    return jsonify(
        {
            "days": max(1, min(90, days)),
            "cut": config.LEAF_COVER_EXG_MIN,
            "min_luma": config.LEAF_COVER_MIN_LUMA,
            "history": leaf_cover.history(days),
        }
    )


@pods_blueprint.route("/cover/run", methods=["POST"])
def run_cover():
    """Measure the frames already on disk now and log the result.

    No capture: this reads the last picture each camera took, so it is safe to
    call while placing sites, and it cannot contend with the service for the
    camera. A camera with no frame on disk reports as skipped.
    """
    out = {}
    for cam, path in (("upper", config.UPPER_IMAGE_PATH), ("lower", config.LOWER_IMAGE_PATH)):
        if not os.path.exists(path):
            out[cam] = {"skipped": "no frame on disk"}
            continue
        out[cam] = leaf_cover.record(cam, path)
    return jsonify(out)
