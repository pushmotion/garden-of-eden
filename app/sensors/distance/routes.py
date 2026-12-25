"""Read MQTT's water snapshot without creating a second ultrasonic sensor."""

from flask import Blueprint, jsonify, request

import config
from app.lib import state as state_lib
from app.lib import water_history
from app.lib.water import is_reading_fresh, pump_cutoff, tank_readings, utc_now

distance_blueprint = Blueprint("distance", __name__)


@distance_blueprint.route("", methods=["GET"])
@distance_blueprint.route("/measure", methods=["GET"])
def get_distance():
    state = state_lib.load_state()
    checked = state.get("water_checked_at")
    fresh = is_reading_fresh(checked, utc_now(), config.WATER_READING_MAX_AGE_SECONDS)
    distance = state.get("water_airgap_cm") if fresh else None
    readings = tank_readings(
        distance, config.WATER_FULL_CM, config.WATER_EMPTY_CM, config.TANK_CAPACITY_GALLONS
    )
    return jsonify(
        distance=distance,
        depth=readings["depth_cm"],
        percent=readings["percent"],
        gallons=readings["gallons"],
        checked_at=checked,
        fresh=fresh,
    )


@distance_blueprint.route("/history", methods=["GET"])
def get_history():
    """The logged water line over the last ``days`` (default 7, max 90).

    Read from the tower's five-minute CSV, never from the sensor. Percent and
    gallons per point come from the same ``tank_readings`` the live tile uses,
    and the two thresholds are returned as percentages so the page can draw
    them without holding the calibration itself.
    """
    try:
        days = int(request.args.get("days", 7))
    except ValueError:
        return jsonify(error="days must be an integer"), 400
    payload = water_history.history(
        config.WATER_HISTORY_FILE,
        days,
        config.WATER_FULL_CM,
        config.WATER_EMPTY_CM,
        config.TANK_CAPACITY_GALLONS,
    )

    def as_percent(airgap_cm):
        if airgap_cm is None:
            return None
        return tank_readings(
            airgap_cm, config.WATER_FULL_CM, config.WATER_EMPTY_CM, config.TANK_CAPACITY_GALLONS
        )["percent"]

    payload["low_percent"] = as_percent(config.WATER_LOW_CM)
    payload["cutoff_percent"] = as_percent(
        pump_cutoff(
            config.PUMP_CUTOFF_CM,
            config.WATER_LOW_CM,
            config.WATER_EMPTY_CM,
            config.CLEANING_MIN_DEPTH_CM,
        )
    )
    return jsonify(payload)
