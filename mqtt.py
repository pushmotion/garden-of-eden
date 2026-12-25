import json
import logging
import signal
import subprocess
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Timer

# import picamera
# import cv2
from time import sleep

import paho.mqtt.client as mqtt
from gpiozero import Button  # Import gpiozero Button

import config
from app.lib import cleaning as cleaning_lib
from app.lib import grow as grow_lib
from app.lib import leaf_cover
from app.lib import state as state_lib
from app.lib.hardware import current_duty_fraction, detect_model, get_pin_factory
from app.lib.locking import file_lock, pump_locked
from app.lib.logging_config import configure_logging
from app.lib.water import (
    gallons_from_state,
    is_plausible_airgap,
    is_water_low,
    pump_cutoff,
    tank_readings,
)
from app.lib.water_guard import pump_allowed
from app.sensors.camera import camera as camera_mod
from app.sensors.distance.distance import Distance, MeasurementError
from app.sensors.humidity.humidity import humidity_sensor
from app.sensors.light.routes import light_control
from app.sensors.pcb_temp import over_temp as over_temp_lib
from app.sensors.pcb_temp.pcb_temp import get_pcb_temperature
from app.sensors.pump.routes import (
    CleaningRefused,
    pump_control,
    resume_cleaning_if_active,
    start_cleaning,
    stop_cleaning,
)
from app.sensors.schedule import schedule as sched_lib
from app.sensors.temperature.temperature import temperature_sensor
from config import (
    ACTUATOR_POLL_SECONDS,
    BASE_TOPIC,
    BROKER,
    BUTTON_PIN,
    CAMERA_RESOLUTION,
    CLEANING_DEFAULT_SECONDS,
    CLEANING_MAX_SECONDS,
    DEFAULT_BRIGHTNESS,
    DEFAULT_PUMP_SPEED,
    IDENTIFIER,
    IMAGE_INTERVAL_SECONDS,
    KEEP_ALIVE_INTERVAL,
    LOWER_CAMERA_DEVICE,
    LOWER_IMAGE_PATH,
    MAX_PUMP_RUN_SECONDS,
    MODEL,
    OVER_TEMP_HIGH,
    OVER_TEMP_HYSTERESIS,
    PASSWORD,
    PORT,
    PUMP_CUTOFF_CM,
    SUGGESTED_AREA,
    TANK_CAPACITY_GALLONS,
    TELEMETRY_INTERVAL_SECONDS,
    UPPER_CAMERA_DEVICE,
    UPPER_IMAGE_PATH,
    USERNAME,
    VERSION,
    WATER_CHECK_SECONDS,
    WATER_EMPTY_CM,
    WATER_FULL_CM,
    WATER_LOW_CM,
)

# Configure logging (shared config; level via LOG_LEVEL env). Use a dedicated
# file so the MQTT service and the REST API don't write the same log.
configure_logging(log_file="mqtt.log")
logger = logging.getLogger(__name__)


class MqttLogHandler(logging.Handler):
    """Publish WARNING+ log records to MQTT so Home Assistant can surface recent
    issues (exposed as the 'Last Log' sensor). Best-effort: silently skips when
    the client isn't connected yet."""

    def __init__(self, mqtt_client, topic):
        super().__init__(level=logging.WARNING)
        self._client = mqtt_client
        self._topic = topic

    def emit(self, record):
        try:
            if self._client.is_connected():
                # HA sensor states are capped at 255 characters.
                self._client.publish(self._topic, self.format(record)[:255])
        except Exception:
            pass


# Reuse the singleton drivers the route modules already created at import time.
# Importing `app` instantiates pump/light/distance on their GPIO pins; creating a
# second copy of each here raised GPIOPinInUse and crash-looped the service.
pin_factory = get_pin_factory()

pump = pump_control
light = light_control
try:
    distance_sensor = Distance(pin_factory=get_pin_factory())
except Exception:
    logger.exception("Failed to initialize the MQTT-owned distance sensor")
    distance_sensor = None

# Default duty applied when something is switched on without an explicit level.
# Sourced from config so DEFAULT_BRIGHTNESS/DEFAULT_PUMP_SPEED in .env take effect
# here as well as in the persisted-state defaults.
brightness = DEFAULT_BRIGHTNESS
speed = DEFAULT_PUMP_SPEED

# Cadence of the slow telemetry loops (ambient temperature, humidity, PCB
# temperature, grow reminders). One config value so the four cannot drift
# apart: three of them slept a hard-coded 30 * 60 while this held the same
# number and only the grow loop read it.
publish_frequency = TELEMETRY_INTERVAL_SECONDS

# Button GPIO setup using gpiozero
button_pin = BUTTON_PIN
button = Button(
    button_pin, pin_factory=pin_factory, bounce_time=0.2, hold_time=2
)  # hold_time = 2 seconds for long press detection

# Hardware over-temperature alert. The PCT2075 drives OVER_TEMP_ALERT_PIN from
# its own comparator, so this fires even if the polling threads below are wedged
# -- which is the only reason it earns a place over just watching the published
# temperature. Optional on purpose: a tower whose chip or pin is not wired must
# still run, so a failure here logs and leaves the entity absent rather than
# taking the service down with it.
over_temp_alert = None
try:
    _trip, _clear, _active_high = over_temp_lib.configure(OVER_TEMP_HIGH, OVER_TEMP_HYSTERESIS)
    over_temp_alert = over_temp_lib.alert_pin(pin_factory=pin_factory)
    logger.info(
        "Over-temp alert armed: trips at %.1f C, clears at %.1f C, %s",
        _trip,
        _clear,
        "active-high" if _active_high else "active-low",
    )
except Exception as exc:
    logger.warning("Over-temp alert unavailable (%s); continuing without it", exc)

# Variables to track the state of the light and pump
light_state = False
pump_state = False
# Time used by the "One-Time Pump Run" button. Persisted so it survives a
# restart, since the button is useless if the time it fires at is forgotten.
manual_pump_time = state_lib.load_state().get("manual_pump_time") or "12:00"
double_press_time = 1  # Time to detect a double press (in seconds)
press_count = 0
double_press_timer = None

# MQTT topics for device availability (LWT) and a 'last log' diagnostic feed.
AVAILABILITY_TOPIC = BASE_TOPIC + "/availability"


def camera_availability_topic(cam):
    """Whether a camera's last capture worked: ``online`` or ``offline``, retained.

    Image topics are retained, so without this a camera that dies keeps
    showing its last frame as current in Home Assistant: tower 2's lower
    camera served a six-week-old picture that way. Each capture publishes
    here, and a ``connectivity`` binary sensor per camera reads it. It is
    deliberately *not* an availability topic on the image entity: on HA
    2026.9.4 any availability setting on an MQTT image entity, even the
    device LWT that every sensor uses, leaves that entity permanently
    unavailable (verified 2026-12-24 on three variants).
    """
    return f"{BASE_TOPIC}/image/{cam}_camera/availability"


LOG_TOPIC = BASE_TOPIC + "/log"

# Home Assistant's MQTT reset sentinel (homeassistant/components/mqtt/const.py,
# PAYLOAD_NONE): a number or sensor that receives it reads *unknown*. The
# literal "unavailable" sent before was no sentinel at all -- "unavailable" is a
# state HA derives from the availability topic, never a payload it accepts. A
# number entity could not parse it, and the timestamp sensors logged an
# invalid-state warning on every publish while the schedule was empty.
PAYLOAD_NONE = "None"

# Pump safety: never let the pump run longer than the hard cap, no matter how it
# was turned on (HA command or physical button). Mirrors the REST API watchdog.
_pump_off_timer = None
_pump_timer_lock = threading.Lock()


@pump_locked
def _safety_pump_off():
    if cleaning_lib.is_active():
        return
    logger.warning("Pump safety cap (%ss) reached; forcing pump OFF", MAX_PUMP_RUN_SECONDS)
    try:
        pump.off()
        commit_pump_state(client)
    except Exception as exc:
        logger.error("Safety pump-off failed: %s", exc)


def _start_pump_timer_locked():
    """Replace the auto-off timer. Caller must hold ``_pump_timer_lock``."""
    global _pump_off_timer
    if _pump_off_timer is not None:
        _pump_off_timer.cancel()
    _pump_off_timer = Timer(MAX_PUMP_RUN_SECONDS, _safety_pump_off)
    _pump_off_timer.daemon = True
    _pump_off_timer.start()


def _pump_safety_pending_locked():
    """True when a timer is still counting down (not yet fired or cancelled)."""
    return _pump_off_timer is not None and not _pump_off_timer.finished.is_set()


def _arm_pump_safety():
    """(Re)start the cap because *we* just energized the pump.

    Unconditional: a fresh command restarts the clock, so holding the speed
    slider does not inherit the remainder of an earlier run's deadline.
    """
    with _pump_timer_lock:
        _start_pump_timer_locked()


def _ensure_pump_safety_armed():
    """Cover a pump we merely *observed* running, without extending its deadline.

    The command paths call ``_arm_pump_safety``; this is for the reconcile loop,
    which sees the pump energized by cron, the REST API, or a ``water.sh`` that
    was killed before its EXIT trap could fire. Those never reach this service,
    so nothing else is holding a deadline for them.

    It must not re-arm an already-pending timer. Polling every
    ``ACTUATOR_POLL_SECONDS`` and re-arming each tick would push the deadline out
    forever and the cap would never fire -- the opposite of the guarantee.
    Returns True only when it actually started one, so the caller can log it.

    A cleaning run is the one case where an energized pump *is* already covered,
    by its own watchdog and its own much larger budget. Arming the five-minute
    cap over it would stop the clean at 5:00 -- and from the reconcile loop, so
    nothing in the UI would ever say why.
    """
    if cleaning_lib.is_active():
        _cancel_pump_safety()
        return False
    with _pump_timer_lock:
        if _pump_safety_pending_locked():
            return False
        _start_pump_timer_locked()
    return True


def _cancel_pump_safety():
    global _pump_off_timer
    with _pump_timer_lock:
        if _pump_off_timer is not None:
            _pump_off_timer.cancel()
            _pump_off_timer = None


# Button press callbacks.
#
# These run on pigpio's notification thread (through gpiozero's when_pressed).
# Neither library catches exceptions there, so one uncaught error kills the
# thread for the shared pigpio connection -- after which the button *and* the
# over-temperature edge alert go silent until the service restarts. A pump
# locked by PUMP_MAINTENANCE raises RuntimeError on a double press, which was
# enough to do it. Every toggle therefore catches and logs.
def toggle_light():
    try:
        _toggle_light()
    except Exception:
        logger.exception("Button light toggle failed")


def _toggle_light():
    # Reported through commit_light_state like the MQTT command path: it
    # publishes state *and* brightness, retained, and syncs the toggle flag
    # from the real duty cycle. The button used to publish a bare, unretained
    # "ON"/"OFF" and never the brightness, so Home Assistant showed a light at
    # the old level -- or, after its own restart, no state at all.
    if light_state:
        logger.info("Toggling Light OFF")
        light.off()
    else:
        logger.info("Toggling Light ON")
        light.set_duty_cycle(brightness)
    commit_light_state(client)


def toggle_pump():
    try:
        _toggle_pump()
    except Exception:
        logger.exception("Button pump toggle failed")


@pump_locked
def _toggle_pump():
    global speed
    # The pump is already running during a clean, so a double-press means "make
    # it stop" -- and that has to end the *session*, not just the motor. Turning
    # the pump off under a live session would leave the watchdog holding the
    # tower hostage for the rest of its two hours with nothing actually running.
    if cleaning_lib.is_active():
        logger.info("Button pressed during a cleaning run; ending it")
        stop_cleaning(cleaning_lib.DONE_STOPPED)
        commit_pump_state(client)
        publish_cleaning_state(client)
        return
    if pump_state:
        logger.info("Toggling Pump OFF")
        pump.off()
        _cancel_pump_safety()
    else:
        logger.info("Toggling Pump ON")
        if speed <= 0:
            # The same guard as the MQTT command path. A slider move to 0
            # followed by a double press used to publish ON, arm the cap and
            # leave the pump at 0%: a run that never happened, reported as one.
            speed = DEFAULT_PUMP_SPEED
        pump.set_speed(speed)
        _arm_pump_safety()
    # Publishes state and speed retained, syncs the toggle flag from the real
    # duty cycle and persists for power-loss recovery -- see _toggle_light.
    commit_pump_state(client)


def handle_button_press():
    global press_count, double_press_timer

    press_count += 1

    if press_count == 1:
        # Start a timer to detect if a second press occurs within the double press time window
        double_press_timer = Timer(double_press_time, handle_single_press)
        double_press_timer.start()
    elif press_count == 2:
        # If a second press occurs, cancel the single press action and trigger the double press action
        if double_press_timer:
            double_press_timer.cancel()
        handle_double_press()
        press_count = 0


def publish_button_event(event):
    """Publish a physical-button event so Home Assistant can trigger automations
    on the gardyn button (issue #78). Values: "single", "double", "long"."""
    try:
        # HA's MQTT event platform expects a JSON payload with "event_type".
        client.publish(BASE_TOPIC + "/button/event", json.dumps({"event_type": event}))
        logger.info("Published button event: %s", event)
    except Exception as exc:
        logger.error("Failed to publish button event: %s", exc)


def handle_single_press():
    global press_count
    publish_button_event("single")
    toggle_light()  # Single press toggles the light
    press_count = 0


def handle_double_press():
    publish_button_event("double")
    toggle_pump()  # Double press toggles the pump


def handle_long_press():
    # Long press is exposed to HA as an event; no local actuator change.
    publish_button_event("long")


# Set button events for press detection
button.when_pressed = handle_button_press
button.when_held = handle_long_press


# helpers
def flash_lights(times=3, delay=0.3):
    original_brightness = light.get_brightness()  # Save the brightness (0–100 scale)
    was_on = original_brightness > 0  # If >0%, we consider it "on"

    logger.info(f"Flashing lights {times} times. Original brightness: {original_brightness}%")

    for _ in range(times):
        light.off()
        sleep(delay)
        light.set_brightness(100)  # Flash full brightness for maximum visibility
        sleep(delay)
    # Restore original state
    if was_on:
        light.set_brightness(original_brightness)
    else:
        light.off()


def safe_distance_measure():
    # Reuses the shared distance driver; re-instantiating would raise
    # GPIOPinInUse against the copy the API already holds.
    if distance_sensor is None:
        return None
    try:
        return distance_sensor.measure_once()
    except MeasurementError as e:
        logger.warning(f"Distance measure failed: {e}, retrying once")
        try:
            return distance_sensor.measure_once()
        except Exception as e2:
            logger.error(f"Distance recovery failed: {e2}")
            return None


def measure_distance_median(samples=5):
    """Median of several distance reads, to reject ultrasonic spikes.

    A single missed echo reads as a large distance and would otherwise falsely
    trip the "water low" alert on a full tank. Returns None only if every read
    failed.
    """
    readings = []
    implausible = []
    for _ in range(samples):
        d = safe_distance_measure()
        if d is None:
            pass
        elif is_plausible_airgap(d, WATER_EMPTY_CM):
            readings.append(d)
        else:
            implausible.append(d)
        sleep(0.06)
    if implausible:
        # A missing echo saturates gpiozero's range and reads as exactly 100.00
        # cm; a dead echo line or a tank pulled out does the same. None of these
        # is a depth, and recording one as a *dry tank* refused watering on the
        # one hardware fault the guard is documented to fail open on. Dropped
        # here, they leave the verdict stale, which is the fail-open path.
        logger.warning(
            "Ignoring %d implausible distance reading(s) %s (tank floor %.2f cm)",
            len(implausible),
            implausible,
            WATER_EMPTY_CM,
        )
    if not readings:
        return None
    readings.sort()
    return readings[len(readings) // 2]


# Debounce so a borderline reading can't flap the alert: require two consecutive
# low evaluations before reporting ON; clear to OFF immediately.
_water_low_streak = 0

# The last reading evaluate_water_low accepted, kept so a (re)connect can repeat
# the pump verdict without taking a reading of its own.
_last_water_distance = None


def publish_water_low_state(client):
    """Publish the debounced low-water state as it stands. Takes no reading and
    leaves the streak alone. Returns whether the alert is on."""
    low = WATER_LOW_CM not in (None, 0) and _water_low_streak >= 2
    client.publish(BASE_TOPIC + "/water/low/state", "ON" if low else "OFF", retain=True)
    return low


def republish_water_verdict(client):
    """Repeat the current low-water and pump verdicts without re-evaluating.

    on_connect used to call ``update_water_low_state``, which resets the debounce
    and takes a reading. The poll thread takes its own first reading in the same
    second, so on every restart (and every broker reconnect) two evaluations of
    one cached sensor value met the two-in-a-row requirement and a single
    reading could raise the alert. The poll thread owns evaluation; a connect
    only restates what it last concluded, so a stale retained "ON" still clears
    after a restart (the streak starts at 0) and a reconnect mid-alert keeps it.
    """
    publish_water_low_state(client)
    if _last_water_distance is not None:
        publish_watering_blocked(client, _last_water_distance)


def evaluate_water_low(client):
    """Read the tank (spike-rejected) and publish a debounced low-water state.

    The reading is recorded and the pump verdict published whether or not the
    *alert* is configured. This used to return before either when the alert was
    disabled, so ``WATER_LOW_CM=0`` (or the HA number dragged to 0) quietly
    starved the state file: the cron guard saw only stale verdicts and failed
    open on every run, "Watering Blocked" froze on its retained value, and
    cleaning -- which fails closed -- was refused outright.
    """
    global _water_low_streak, _last_water_distance
    alert_enabled = WATER_LOW_CM not in (None, 0)
    if not alert_enabled:
        _water_low_streak = 0
        publish_water_low_state(client)

    distance = measure_distance_median()
    if distance is None:
        logger.warning("Skipping water-low update: distance reading failed")
        return None
    _last_water_distance = distance

    if not alert_enabled:
        record_water_reading(distance)
        publish_watering_blocked(client, distance)
        return distance

    if is_water_low(distance, WATER_LOW_CM):
        _water_low_streak += 1
    else:
        _water_low_streak = 0

    low = publish_water_low_state(client)
    logger.info(
        "Water level %.2fcm (alert %.2fcm, pump cutoff %.2fcm) -> low=%s (streak %d)",
        distance,
        WATER_LOW_CM,
        effective_pump_cutoff() or 0,
        low,
        _water_low_streak,
    )
    record_water_reading(distance)
    publish_watering_blocked(client, distance)
    return distance


def _pump_is_circulating():
    """True while the pump is running, by duty cycle or a cleaning session.

    Errors read as "not running", which only means a reading gets published.
    """
    try:
        return bool(_live_duty_percent(pump)) or cleaning_lib.is_active()
    except Exception:
        return False


def publish_watering_blocked(client, distance):
    """Report whether the dry-run guard would refuse a watering run right now.

    Before this, a refusal had no entity of its own. "Water Low" is an early
    warning by design, so it sits on for days while the pump keeps working, and
    when the cutoff finally bit, Home Assistant showed nothing new: tower 1
    skipped six runs in a row behind an alert that had looked the same all week.

    Not debounced, because it mirrors the exact verdict ``bin/water.sh`` acts on
    (``pump_blocked`` in the state file). Held while the pump runs: a run lifts
    ~0.45 gal up the tower, so the level drops past the cutoff mid-run on a tank
    that will be fine once it drains back -- and the guard is only consulted
    before a run starts, never during one.
    """
    if _pump_is_circulating():
        return
    blocked = is_water_low(distance, effective_pump_cutoff())
    client.publish(
        BASE_TOPIC + "/water/pump_blocked/state", "ON" if blocked else "OFF", retain=True
    )


def publish_watering_skipped(client, state=None):
    """Publish when the dry-run guard last refused a watering run, and why.

    Returns the timestamp it published (None if no run has ever been refused),
    so the reconcile loop can tell a new refusal from one it already reported.
    """
    state = state_lib.load_state() if state is None else state
    refused_at = state.get("watering_refused_at")
    if refused_at:
        client.publish(BASE_TOPIC + "/water/skipped/last", refused_at, retain=True)
        client.publish(
            BASE_TOPIC + "/water/skipped/attributes",
            json.dumps({"reason": state.get("watering_refused_reason") or ""}),
            retain=True,
        )
    return refused_at


def sync_watering_skipped(client, last_seen):
    """Announce a watering run refused since the last pass. Returns the new mark.

    ``bin/water.sh`` runs from cron and holds no MQTT client, and cron discards
    its output, so a refusal reaches this service only through the state file.
    This is the same publish-on-change the reconcile loop does for the cleaning
    run and the actuator duty cycles, for the same reason.
    """
    state = state_lib.load_state()
    refused_at = state.get("watering_refused_at")
    if not refused_at or refused_at == last_seen:
        return last_seen
    logger.warning(
        "Watering run refused at %s: %s",
        refused_at,
        state.get("watering_refused_reason") or "no reason recorded",
    )
    publish_watering_skipped(client, state)
    return refused_at


def effective_pump_cutoff():
    """The airgap at which the pump is refused (falls back to the alert).

    Bounded by the tank floor: see ``app.lib.water.pump_cutoff``.
    """
    return pump_cutoff(PUMP_CUTOFF_CM, WATER_LOW_CM, WATER_EMPTY_CM, config.CLEANING_MIN_DEPTH_CM)


def water_threshold_max():
    """Largest airgap the Home Assistant threshold control may ask for.

    An alert set past the tank floor is not a threshold, it is "never"; and when
    the pump cutoff is unset the alert *is* the interlock.
    """
    if WATER_EMPTY_CM and WATER_EMPTY_CM > 0:
        return WATER_EMPTY_CM
    return 25.0


def valid_water_threshold(value):
    """True for a finite airgap between 0 and the tank floor."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return False
    return value == value and 0 <= value <= water_threshold_max()


def record_water_reading(distance):
    """Persist the latest reading and the pump verdict for other processes.

    cron drives watering through ``bin/water.sh``, which cannot take its own
    reading: a second process triggering the ultrasonic sensor cross-talks with
    this service's polling and both come back wrong. So the verdict is published
    to the state file instead, and the CLI acts on this median-filtered value
    rather than racing for its own.

    The timestamp is what makes that safe -- the CLI ignores a reading that has
    gone stale, so a stopped service fails open rather than blocking watering
    forever.
    """
    cutoff = effective_pump_cutoff()
    blocked = bool(is_water_low(distance, cutoff))
    try:
        if _pump_is_circulating():
            # Same hold as publish_watering_blocked: a run lifts ~0.45 gal up the
            # tower, so the level crosses the cutoff mid-run on a tank that is
            # fine at rest. The entity already held its value; the file the
            # cron guard reads did not, so a scheduled run that followed a
            # manual one inside the freshness window could be refused for it.
            # The airgap and timestamp are still written: cleaning's own guard
            # needs the freshness, and it compares against its own cutoff.
            previous = state_lib.load_state().get("pump_blocked")
            if previous is not None:
                blocked = bool(previous)
        # Stamped in UTC with its offset. A naive local stamp was unreadable
        # for the hour after a DST fall-back -- every reading in it looked
        # like the future, so watering failed open and cleaning failed closed
        # -- and the guards judge it in UTC now (app.lib.water).
        state_lib.save_state(
            water_airgap_cm=round(float(distance), 2),
            water_checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            pump_blocked=blocked,
        )
    except Exception:
        logger.exception("Could not persist the water reading")


def publish_light_state(client):
    """Report the light's real duty cycle. Read-only: never changes the output."""
    level = light.get_brightness()
    client.publish(BASE_TOPIC + "/light/state", "ON" if level > 0 else "OFF", retain=True)
    client.publish(BASE_TOPIC + "/light/brightness/state", str(int(round(level))), retain=True)
    logger.info("Light is %s at %.0f%%", "ON" if level > 0 else "OFF", level)


def publish_pump_state(client):
    """Report the pump's real duty cycle. Read-only: never changes the output."""
    level = pump.get_speed()
    client.publish(BASE_TOPIC + "/pump/state", "ON" if level > 0 else "OFF", retain=True)
    client.publish(BASE_TOPIC + "/pump/speed/state", str(int(round(level))), retain=True)
    logger.info("Pump is %s at %.0f%%", "ON" if level > 0 else "OFF", level)


def commit_light_state(client):
    """Record a commanded light change: publish it, and remember it.

    ``publish_light_state`` only reports. This additionally syncs the toggle
    flag the physical button switches against and persists the state for
    power-loss recovery, so a change made over MQTT is not invisible to both.
    """
    global light_state
    light_state = light.get_brightness() > 0
    publish_light_state(client)
    state_lib.save_state(light_on=light_state, brightness=brightness)


def commit_pump_state(client):
    """Record a commanded pump change: publish it, and remember it.

    Counterpart to ``commit_light_state``; see there for why reporting alone is
    not enough on the command paths.
    """
    global pump_state
    pump_state = pump.get_speed() > 0
    publish_pump_state(client)
    state_lib.save_state(pump_on=pump_state, speed=speed)


# The HA duration control is in whole minutes while the cap is in seconds, so
# it rounds *down*: offering a 5-minute option under a 290-second cap would let
# the dashboard request a run the pump routes then refuse.
MAX_PUMP_MINUTES = max(1, MAX_PUMP_RUN_SECONDS // 60)


def publish_water_readings(client, distance):
    """Publish the raw airgap plus the derived depth, fill percentage and gallons.

    The sensor reports the gap down to the water surface, so that number grows as
    the tank drains; depth is its complement measured up from the tank floor.
    """
    readings = tank_readings(distance, WATER_FULL_CM, WATER_EMPTY_CM, TANK_CAPACITY_GALLONS)

    # Retained, like every other telemetry topic: Home Assistant drops its
    # MQTT state on restart and would otherwise show every one of these as
    # unknown until the next poll -- up to TELEMETRY_INTERVAL_SECONDS for the
    # ambient readings. The availability topic greys them out when the service
    # is actually gone, so a retained last value never masquerades as live.
    client.publish(BASE_TOPIC + "/water/level", f"{distance:.2f}", retain=True)
    if readings["depth_cm"] is not None:
        client.publish(BASE_TOPIC + "/water/depth", f"{readings['depth_cm']:.2f}", retain=True)
    if readings["percent"] is not None:
        client.publish(BASE_TOPIC + "/water/percent", f"{readings['percent']:.0f}", retain=True)
    if readings["gallons"] is not None:
        client.publish(BASE_TOPIC + "/water/gallons", f"{readings['gallons']:.1f}", retain=True)
    publish_grow_state(client)


def water_ok_for_pump(client):
    """Return True when there is enough water to run the pump.

    Shared by the power button and the speed slider so both paths enforce the
    same dry-run protection. Fails *open* when the distance read itself fails,
    matching ``is_water_low``, so a dead sensor cannot brick the pump.

    Compares against the **cutoff**, not the alert. Between the two thresholds
    the tank is low enough to be worth warning about and still has plenty to
    pump, so the alert firing must not stop watering.

    Deliberately no longer publishes ``water/low/state``. It used to push "OFF"
    whenever the pump was allowed, which after the split would clear a perfectly
    valid alert every time somebody ran the pump. ``evaluate_water_low`` owns
    that topic, along with the debounce that keeps it from flapping.
    """
    cutoff = effective_pump_cutoff()
    # A median rather than a single read: one missed echo reports a large
    # distance, and that spike would refuse a pump run on a full tank.
    distance = measure_distance_median()
    if distance is not None:
        record_water_reading(distance)

    if not is_water_low(distance, cutoff):
        return True

    logger.warning("Water below the pump cutoff (%.2fcm > %.2fcm), aborting pump", distance, cutoff)
    flash_lights()
    return False


def restore_water_threshold():
    """Reinstate a threshold set from Home Assistant across a restart.

    The HA number writes to a module global. Without this the process comes back
    on the ``.env`` value while HA still shows the retained one it last wrote,
    and neither side has any way to notice they disagree.

    ``.env`` still wins on a tower that has never set the number, so the config
    file remains the source of truth until something deliberately overrides it.
    """
    global WATER_LOW_CM
    saved = state_lib.load_state().get("water_low_cm")
    if saved is None:
        return
    if not valid_water_threshold(saved):
        # A 25 cm alert persisted from HA once sat past the 23.05 cm tank floor
        # and, through the cutoff fallback, switched the interlock off for good.
        logger.warning(
            "Ignoring unusable persisted water threshold %r (must be 0-%.2f cm)",
            saved,
            water_threshold_max(),
        )
        return
    WATER_LOW_CM = float(saved)
    logger.info("Restored the water-low threshold from state: %.2fcm", WATER_LOW_CM)


def publish_water_thresholds(client):
    """Publish both thresholds so Home Assistant is never left guessing.

    Neither was published on connect, so the number entity read *unknown* on a
    fresh HA install until somebody happened to write it -- a control with no
    value, governing a guard that was already running.

    The cutoff goes out as a plain sensor rather than a settable number, for the
    same reason "Max Pump Run Time" does: it is a safety limit, not a per-run
    setting. Seeing it matters; nudging it from a phone does not.
    """
    # The reset sentinel rather than silence when alerting is off: Home
    # Assistant shows the control as unknown, which says "this does nothing
    # right now". Publishing nothing leaves it blank forever, indistinguishable
    # from a service that never started.
    client.publish(
        BASE_TOPIC + "/water/low/cm",
        f"{WATER_LOW_CM:.2f}" if WATER_LOW_CM else PAYLOAD_NONE,
        retain=True,
    )
    cutoff = effective_pump_cutoff()
    client.publish(
        BASE_TOPIC + "/water/pump/cutoff",
        f"{cutoff:.2f}" if cutoff else PAYLOAD_NONE,
        retain=True,
    )


def publish_water_low_mode(client):
    if WATER_LOW_CM not in (None, 0):
        mode = "Enabled"
    else:
        mode = "Disabled"
    logger.info(f"Publishing water low mode: {mode}")
    client.publish(BASE_TOPIC + "/water/low/mode", mode, retain=True)


def update_water_low_state(client):
    """On-demand refresh (e.g. after the threshold changes). Resets the debounce
    so a fresh reading is reflected right away."""
    global _water_low_streak
    _water_low_streak = 0
    evaluate_water_low(client)


# https://www.home-assistant.io/integrations/mqtt/#discovery-messages
#  Note: homeassistant/<component>/[<node_id>/]<object_id>/config.
#  User device_class for auto suggestion on HA card picks
def send_discovery_messages(client):
    device_info = {
        "identifiers": [IDENTIFIER],
        "name": BASE_TOPIC,
        "manufacturer": "gardyn-of-eden",
        "model": detect_model() or MODEL,
        "sw_version": VERSION,
    }
    # Put the tower in an area. Without this HA registers the device and leaves
    # it unassigned, which is invisible on a single tower and obvious on three.
    # Omitted entirely when unset rather than sent empty, so a blank value means
    # "leave HA's area handling alone" instead of "no area".
    if SUGGESTED_AREA:
        device_info["suggested_area"] = SUGGESTED_AREA

    # Every entity shares the device availability topic so HA greys the whole
    # device out when the Pi/service is down.
    avail = {
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "payload_not_available": "offline",
    }

    def pub(topic, payload, availability=True):
        body = {**payload, **avail} if availability else dict(payload)
        # Pin the entity_id rather than letting HA derive one. Without object_id
        # HA builds the id from the *display name* under rules that have changed
        # between releases and depend on whether the device name collides with
        # another -- which is how one tower ended up with both
        # `sensor.gardyn_temperature` and `sensor.gardyn_1_gardyn_water_depth`.
        # Deriving it from unique_id makes every id `<IDENTIFIER>_<suffix>`: the
        # same shape on every unit, so a dashboard ports between towers with a
        # find/replace of the identifier, and renaming an entity in the HA UI
        # can never move it out from under one.
        if "unique_id" in body:
            body.setdefault("default_entity_id", topic.split("/")[1] + "." + body["unique_id"])
        client.publish(topic, json.dumps(body), retain=True)

    # Config for Light
    TEMP_CONFIG_TOPIC = "homeassistant/light/gardyn/" + IDENTIFIER + "_light/config"
    temp_config_payload = {
        "name": "Light",
        "unique_id": IDENTIFIER + "_light",
        "platform": "mqtt",
        "state_topic": BASE_TOPIC + "/light/state",
        "command_topic": BASE_TOPIC + "/light/command",
        "brightness_state_topic": BASE_TOPIC + "/light/brightness/state",
        "brightness_command_topic": BASE_TOPIC + "/light/brightness/set",
        "brightness_scale": 100,
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Pump (as a light with speed control, for example)
    # todo: maybe use fan instead....
    TEMP_CONFIG_TOPIC = "homeassistant/light/gardyn/" + IDENTIFIER + "_pump/config"
    temp_config_payload = {
        "name": "Pump",
        "unique_id": IDENTIFIER + "_pump",
        "platform": "mqtt",
        "device_class": "fan",
        "state_topic": BASE_TOPIC + "/pump/state",
        "command_topic": BASE_TOPIC + "/pump/command",
        "brightness_state_topic": BASE_TOPIC + "/pump/speed/state",
        "brightness_command_topic": BASE_TOPIC + "/pump/speed/set",
        "brightness_scale": 100,
        # if using fan....
        # "percentage_state_topic": BASE_TOPIC + "/pump/speed/state",
        # "percentage_command_topic": BASE_TOPIC + "/pump/speed/set",
        # "speed_range_min": 1,
        # "speed_range_max": 100,
        "icon": "mdi:water-pump",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Temperature from PCB
    TEMP_CONFIG_TOPIC = "homeassistant/sensor/gardyn/" + IDENTIFIER + "_pcb_temp/config"
    temp_config_payload = {
        "name": "PCB Temperature",
        "unique_id": IDENTIFIER + "_pcb_temp",
        "state_topic": BASE_TOPIC + "/pcb/temperature",
        "unit_of_measurement": "°C",
        "device_class": "temperature",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Temperature Sensor
    TEMP_CONFIG_TOPIC = "homeassistant/sensor/gardyn/" + IDENTIFIER + "_temperature/config"
    temp_config_payload = {
        "name": "Temperature",
        "unique_id": IDENTIFIER + "_temperature",
        "state_topic": BASE_TOPIC + "/temperature",
        "command_topic": BASE_TOPIC + "/temperature/get",
        "unit_of_measurement": "°C",
        "device_class": "temperature",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Humidity Sensor
    TEMP_CONFIG_TOPIC = "homeassistant/sensor/gardyn/" + IDENTIFIER + "_humidity/config"
    temp_config_payload = {
        "name": "Humidity",
        "unique_id": IDENTIFIER + "_humidity",
        "state_topic": BASE_TOPIC + "/humidity",
        "command_topic": BASE_TOPIC + "/humidity/get",
        "unit_of_measurement": "%",
        "device_class": "humidity",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # The raw sensor reading: the gap from the sensor face down to the water, so
    # it *grows* as the tank drains. "Water Level" read as though 4 cm meant a
    # nearly empty tank when it means a full one. Water Depth / Water Remaining /
    # Water Gallons are the numbers to actually look at; this one is kept because
    # it is what the hardware reports and it is what the thresholds compare
    # against, so it is worth being able to see when calibrating.
    #
    # Renaming only changes the display name -- object_id is pinned to unique_id,
    # so the entity stays sensor.<id>_water_level and no dashboard breaks.
    TEMP_CONFIG_TOPIC = "homeassistant/sensor/gardyn/" + IDENTIFIER + "_water_level/config"

    temp_config_payload = {
        "name": "Distance to Water",
        "unique_id": IDENTIFIER + "_water_level",
        "state_topic": BASE_TOPIC + "/water/level",
        "command_topic": BASE_TOPIC + "/water/level/get",
        "unit_of_measurement": "cm",
        "device_class": "distance",
        "entity_category": "diagnostic",
        "icon": "mdi:arrow-expand-down",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Water Depth (complement of the raw airgap; rises as you fill)
    TEMP_CONFIG_TOPIC = "homeassistant/sensor/gardyn/" + IDENTIFIER + "_water_depth/config"
    temp_config_payload = {
        "name": "Water Depth",
        "unique_id": IDENTIFIER + "_water_depth",
        "state_topic": BASE_TOPIC + "/water/depth",
        "unit_of_measurement": "cm",
        "device_class": "distance",
        "icon": "mdi:cup-water",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Water Remaining (percentage of usable capacity)
    TEMP_CONFIG_TOPIC = "homeassistant/sensor/gardyn/" + IDENTIFIER + "_water_percent/config"
    temp_config_payload = {
        "name": "Water Remaining",
        "unique_id": IDENTIFIER + "_water_percent",
        "state_topic": BASE_TOPIC + "/water/percent",
        "unit_of_measurement": "%",
        "icon": "mdi:water-percent",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Water Gallons (uses the shared gallons_remaining calibration)
    TEMP_CONFIG_TOPIC = "homeassistant/sensor/gardyn/" + IDENTIFIER + "_water_gallons/config"
    temp_config_payload = {
        "name": "Water Gallons",
        "unique_id": IDENTIFIER + "_water_gallons",
        "state_topic": BASE_TOPIC + "/water/gallons",
        "unit_of_measurement": "gal",
        "icon": "mdi:water",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Refresh All Button
    TEMP_CONFIG_TOPIC = "homeassistant/button/gardyn/" + IDENTIFIER + "_refresh_all/config"
    temp_config_payload = {
        "name": "Refresh All",
        "unique_id": IDENTIFIER + "_refresh_all",
        "command_topic": BASE_TOPIC + "/refresh/all",
        "payload_press": "PRESS",
        "icon": "mdi:refresh",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Refresh Status
    TEMP_CONFIG_TOPIC = "homeassistant/sensor/gardyn/" + IDENTIFIER + "_refresh_status/config"
    temp_config_payload = {
        "name": "Refresh Status",
        "unique_id": IDENTIFIER + "_refresh_status",
        "state_topic": BASE_TOPIC + "/refresh/status",
        "icon": "mdi:clipboard-check-outline",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Last Refresh timestamp
    TEMP_CONFIG_TOPIC = "homeassistant/sensor/gardyn/" + IDENTIFIER + "_refresh_last/config"
    temp_config_payload = {
        "name": "Last Refresh",
        "unique_id": IDENTIFIER + "_refresh_last",
        "state_topic": BASE_TOPIC + "/refresh/last",
        "device_class": "timestamp",
        "icon": "mdi:clock-check-outline",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # "PCB Over Temperature" -- the PCT2075's own comparator output, not a
    # threshold applied to the published reading. It reports the carrier board,
    # which runs 8-14 C cooler than the SoC, so this is a "something is wrong in
    # the enclosure" alarm rather than a processor guard; Raspberry Pi firmware
    # already throttles the SoC at 85 C on its own.
    #
    # Diagnostic, and notify-only by design: at the configured trip point there
    # is no emergency to act on automatically, and a false positive that cut the
    # lights or the pump would cost a grow cycle to save nothing.
    TEMP_CONFIG_TOPIC = f"homeassistant/binary_sensor/gardyn/{IDENTIFIER}_pcb_over_temp/config"
    temp_config_payload = {
        "name": "PCB Over Temperature",
        "unique_id": IDENTIFIER + "_pcb_over_temp",
        "platform": "mqtt",
        "state_topic": BASE_TOPIC + "/pcb/over_temp/state",
        "device_class": "problem",
        "entity_category": "diagnostic",
        "payload_on": "ON",
        "payload_off": "OFF",
        "icon": "mdi:thermometer-alert",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Water Low Binary Sensor
    TEMP_CONFIG_TOPIC = f"homeassistant/binary_sensor/gardyn/{IDENTIFIER}_water_low/config"
    temp_config_payload = {
        "name": "Water Low",
        "unique_id": IDENTIFIER + "_water_low",
        "platform": "mqtt",
        "state_topic": BASE_TOPIC + "/water/low/state",
        "device_class": "problem",
        "payload_on": "ON",
        "payload_off": "OFF",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # "Water Low" warns early and stays on for days while the pump still works.
    # This is the one that means scheduled watering is actually being refused.
    TEMP_CONFIG_TOPIC = f"homeassistant/binary_sensor/gardyn/{IDENTIFIER}_watering_blocked/config"
    temp_config_payload = {
        "name": "Watering Blocked",
        "unique_id": IDENTIFIER + "_watering_blocked",
        "platform": "mqtt",
        "state_topic": BASE_TOPIC + "/water/pump_blocked/state",
        "device_class": "problem",
        "payload_on": "ON",
        "payload_off": "OFF",
        "icon": "mdi:water-off",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Changes each time the dry-run guard refuses a run, so an HA automation can
    # trigger on it ("a scheduled watering was skipped") rather than on a level.
    TEMP_CONFIG_TOPIC = f"homeassistant/sensor/gardyn/{IDENTIFIER}_watering_skipped/config"
    temp_config_payload = {
        "name": "Last Skipped Watering",
        "unique_id": IDENTIFIER + "_watering_skipped",
        "platform": "mqtt",
        "state_topic": BASE_TOPIC + "/water/skipped/last",
        "json_attributes_topic": BASE_TOPIC + "/water/skipped/attributes",
        "device_class": "timestamp",
        "icon": "mdi:water-remove",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Water Low Threshold (current value)
    # Config for Water Low CM Set Number
    TEMP_CONFIG_TOPIC = f"homeassistant/number/gardyn/{IDENTIFIER}_water_low_cm/config"
    temp_config_payload = {
        "name": "Set Water Low Threshold",
        "unique_id": IDENTIFIER + "_water_low_cm",
        "platform": "mqtt",
        "state_topic": BASE_TOPIC + "/water/low/cm",
        "command_topic": BASE_TOPIC + "/water/low/cm/set",
        "min": 0,
        "max": round(water_threshold_max(), 1),
        "step": 0.5,
        "unit_of_measurement": "cm",
        "device_class": "distance",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # The airgap at which the pump is actually refused, as opposed to the
    # threshold above at which it merely warns. Read-only on purpose, like
    # "Max Pump Run Time": a safety limit is not a per-run setting, and one
    # nudged from a phone is one nobody remembers changing. Set it in .env.
    TEMP_CONFIG_TOPIC = f"homeassistant/sensor/gardyn/{IDENTIFIER}_pump_cutoff_cm/config"
    temp_config_payload = {
        "name": "Pump Cutoff",
        "unique_id": IDENTIFIER + "_pump_cutoff_cm",
        "state_topic": BASE_TOPIC + "/water/pump/cutoff",
        "unit_of_measurement": "cm",
        "device_class": "distance",
        "icon": "mdi:water-off-outline",
        "entity_category": "diagnostic",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for Water Low Mode (Enabled/Disabled)
    TEMP_CONFIG_TOPIC = f"homeassistant/sensor/gardyn/{IDENTIFIER}_water_low_mode/config"
    temp_config_payload = {
        "name": "Water Low Mode",
        "unique_id": IDENTIFIER + "_water_low_mode",
        "platform": "mqtt",
        "state_topic": BASE_TOPIC + "/water/low/mode",
        "icon": "mdi:toggle-switch",  # Optional: or use mdi:alert for dramatic effect
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Discovery configuration for the two cameras: an image entity plus a
    # "connected" binary sensor each.
    #
    # The image entities carry NO availability, not even the device LWT. On
    # HA 2026.9.4 an MQTT image entity with any availability configured sits
    # at "unavailable" forever, while a sensor with the identical setting is
    # fine (tried the device LWT alone, a camera topic alone and a list of
    # both on 2026-12-24; all three failed, and the entity went unavailable
    # at the moment its config changed). So the camera's health goes on a
    # binary sensor, which HA handles correctly, and a failed capture clears
    # the retained image so the image entity cannot keep serving an old frame.
    for cam in ("upper", "lower"):
        TEMP_CONFIG_TOPIC = f"homeassistant/image/gardyn/{IDENTIFIER}_{cam}_camera/config"
        temp_config_payload = {
            "name": f"{cam.capitalize()} Camera",
            "unique_id": f"{IDENTIFIER}_{cam}_camera",
            "image_topic": f"{BASE_TOPIC}/image/{cam}_camera",
            "encoding": "",
            "content_type": "image/jpeg",
            "device": device_info,
        }
        pub(TEMP_CONFIG_TOPIC, temp_config_payload, availability=False)

        TEMP_CONFIG_TOPIC = (
            f"homeassistant/binary_sensor/gardyn/{IDENTIFIER}_{cam}_camera_connected/config"
        )
        temp_config_payload = {
            "name": f"{cam.capitalize()} Camera Connected",
            "unique_id": f"{IDENTIFIER}_{cam}_camera_connected",
            "platform": "mqtt",
            "state_topic": camera_availability_topic(cam),
            "device_class": "connectivity",
            "payload_on": "online",
            "payload_off": "offline",
            "entity_category": "diagnostic",
            "icon": "mdi:camera",
            "device": device_info,
        }
        pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Config for the physical button as a Home Assistant event entity (#78).
    # Fires "single"/"double"/"long" so HA automations can react to presses.
    TEMP_CONFIG_TOPIC = f"homeassistant/event/gardyn/{IDENTIFIER}_button/config"
    temp_config_payload = {
        "name": "Button",
        "unique_id": IDENTIFIER + "_button",
        "state_topic": BASE_TOPIC + "/button/event",
        "event_types": ["single", "double", "long"],
        "device_class": "button",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # Diagnostic 'Last Log' sensor: most recent WARNING/ERROR published by the
    # MQTT log handler, for at-a-glance debugging from Home Assistant.
    TEMP_CONFIG_TOPIC = f"homeassistant/sensor/gardyn/{IDENTIFIER}_log/config"
    temp_config_payload = {
        "name": "Last Log",
        "unique_id": IDENTIFIER + "_log",
        "state_topic": LOG_TOPIC,
        "icon": "mdi:text-box-outline",
        "entity_category": "diagnostic",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # "Add Plant Food" alarm — ON when the recurring nutrient reminder is due.
    TEMP_CONFIG_TOPIC = f"homeassistant/binary_sensor/gardyn/{IDENTIFIER}_food/config"
    temp_config_payload = {
        "name": "Add Plant Food",
        "unique_id": IDENTIFIER + "_food",
        "state_topic": BASE_TOPIC + "/grow/food",
        "device_class": "problem",
        "payload_on": "ON",
        "payload_off": "OFF",
        "icon": "mdi:bottle-tonic-plus",
        "device": device_info,
    }
    pub(TEMP_CONFIG_TOPIC, temp_config_payload)

    # The dose that goes with the alarm above. "Add Plant Food" on its own does
    # not say which bottle or how much, so acting on it meant going and looking
    # the numbers up -- the reminder fired and the tower still did not get fed.
    pub(
        f"homeassistant/sensor/gardyn/{IDENTIFIER}_food_dose/config",
        {
            "name": "Plant Food Dose",
            "unique_id": IDENTIFIER + "_food_dose",
            "state_topic": BASE_TOPIC + "/grow/food/dose",
            "icon": "mdi:cup-water",
            # Deliberately NOT entity_category "diagnostic". HA files diagnostic
            # entities into a collapsed section of the device page and leaves
            # them out of auto-generated dashboards, which hid this the moment
            # it shipped -- the one entity here that exists to be read and acted
            # on was the one you had to go hunting for.
            "device": device_info,
        },
    )

    # One acknowledge button per recurring reminder. Without these HA could
    # raise the alarm and not clear it -- you had to open the web UI to say
    # "done" -- and because the recurring reminders never edge back to OFF on
    # their own, the binary sensor above was useless as an automation trigger.
    # A button rather than a switch: acknowledging is a stateless action, and
    # the state that matters is already the sensor's.
    for key in grow_lib.RECURRING:
        label = key.replace("_", " ").title()
        pub(
            f"homeassistant/button/gardyn/{IDENTIFIER}_ack_{key}/config",
            {
                "name": f"Acknowledge {label}",
                "unique_id": f"{IDENTIFIER}_ack_{key}",
                "command_topic": BASE_TOPIC + "/grow/acknowledge/set",
                "payload_press": key,
                "icon": "mdi:check-decagram",
                "entity_category": "config",
                "device": device_info,
            },
        )

    # --- Grow cycle: manage the same things the web UI exposes, from HA ---
    pub(
        f"homeassistant/select/gardyn/{IDENTIFIER}_grow_stage/config",
        {
            "name": "Grow Stage",
            "unique_id": IDENTIFIER + "_grow_stage",
            "state_topic": BASE_TOPIC + "/grow/stage",
            "command_topic": BASE_TOPIC + "/grow/stage/set",
            "options": grow_lib.STAGES,
            "icon": "mdi:sprout",
            "device": device_info,
        },
    )
    pub(
        f"homeassistant/sensor/gardyn/{IDENTIFIER}_grow_day/config",
        {
            "name": "Grow Day",
            "unique_id": IDENTIFIER + "_grow_day",
            "state_topic": BASE_TOPIC + "/grow/day",
            "unit_of_measurement": "d",
            "icon": "mdi:calendar-clock",
            "device": device_info,
        },
    )
    pub(
        f"homeassistant/sensor/gardyn/{IDENTIFIER}_grow_reminder/config",
        {
            "name": "Grow Reminder",
            "unique_id": IDENTIFIER + "_grow_reminder",
            "state_topic": BASE_TOPIC + "/grow/reminder",
            "icon": "mdi:bell-alert",
            "device": device_info,
        },
    )
    # ---- Cleaning mode -------------------------------------------------
    # A switch rather than a button: a cleaning run has a duration and can be
    # stopped, so the control needs to show whether one is happening. A button
    # could only ever start them.
    pub(
        f"homeassistant/switch/gardyn/{IDENTIFIER}_pump_clean/config",
        {
            "name": "Cleaning Mode",
            "unique_id": IDENTIFIER + "_pump_clean",
            "state_topic": BASE_TOPIC + "/pump/clean/state",
            "command_topic": BASE_TOPIC + "/pump/clean/set",
            "icon": "mdi:spray-bottle",
            "device": device_info,
        },
    )
    pub(
        f"homeassistant/select/gardyn/{IDENTIFIER}_pump_clean_minutes/config",
        {
            "name": "Cleaning Duration",
            "unique_id": IDENTIFIER + "_pump_clean_minutes",
            "state_topic": BASE_TOPIC + "/pump/clean/minutes",
            "command_topic": BASE_TOPIC + "/pump/clean/minutes/set",
            "options": [str(m) for m in cleaning_preset_options()],
            "icon": "mdi:timer-cog-outline",
            "device": device_info,
        },
    )
    pub(
        f"homeassistant/sensor/gardyn/{IDENTIFIER}_pump_clean_remaining/config",
        {
            "name": "Cleaning Time Left",
            "unique_id": IDENTIFIER + "_pump_clean_remaining",
            "state_topic": BASE_TOPIC + "/pump/clean/remaining",
            "unit_of_measurement": "s",
            "device_class": "duration",
            "icon": "mdi:timer-sand",
            "device": device_info,
        },
    )
    # Why the last run ended. A clean that stops early stops from a watchdog, so
    # without this the only record is the log.
    pub(
        f"homeassistant/sensor/gardyn/{IDENTIFIER}_pump_clean_result/config",
        {
            "name": "Last Cleaning Result",
            "unique_id": IDENTIFIER + "_pump_clean_result",
            "state_topic": BASE_TOPIC + "/pump/clean/result",
            "icon": "mdi:clipboard-check-outline",
            "device": device_info,
        },
    )
    # Read-only for the same reason as "Max Pump Run Time": it is the threshold
    # that decides whether a long run is allowed to keep going, and it is worth
    # seeing when calibrating. It is not worth nudging from a phone.
    pub(
        f"homeassistant/sensor/gardyn/{IDENTIFIER}_pump_clean_cutoff/config",
        {
            "name": "Cleaning Water Cutoff",
            "unique_id": IDENTIFIER + "_pump_clean_cutoff",
            "state_topic": BASE_TOPIC + "/pump/clean/cutoff",
            "unit_of_measurement": "cm",
            # Every distance entity is published in cm and carries this, so Home
            # Assistant converts for a viewer who prefers inches instead of the
            # firmware guessing at units.
            "device_class": "distance",
            "icon": "mdi:water-alert-outline",
            "device": device_info,
        },
    )

    # Arms a single dated cron entry at "Manual Pump Run Time". Adding a one-off
    # deliberately does not touch the recurring schedule.
    pub(
        f"homeassistant/button/gardyn/{IDENTIFIER}_pump_run_once/config",
        {
            "name": "One-Time Pump Run",
            "unique_id": IDENTIFIER + "_pump_run_once",
            "command_topic": BASE_TOPIC + "/schedule/pump/manual/run/set",
            "icon": "mdi:water-plus-outline",
            "device": device_info,
        },
    )
    pub(
        f"homeassistant/sensor/gardyn/{IDENTIFIER}_pump_once_next/config",
        {
            "name": "Pending One-Time Pump Run",
            "unique_id": IDENTIFIER + "_pump_once_next",
            "state_topic": BASE_TOPIC + "/schedule/pump/once/next",
            "device_class": "timestamp",
            "icon": "mdi:calendar-clock",
            "device": device_info,
        },
    )
    # The real hard cap, enforced in code on every path (MQTT, REST, CLI, cron).
    # Read-only on purpose: it is a safety limit, not a per-run setting -- unlike
    # "Pump Run Duration", which is the duration of each scheduled run.
    pub(
        f"homeassistant/sensor/gardyn/{IDENTIFIER}_pump_max_seconds/config",
        {
            "name": "Max Pump Run Time",
            "unique_id": IDENTIFIER + "_pump_max_seconds",
            "state_topic": BASE_TOPIC + "/schedule/pump/max_seconds",
            "unit_of_measurement": "s",
            "device_class": "duration",
            "icon": "mdi:timer-lock-outline",
            "device": device_info,
        },
    )
    # Read-only companion to the writable "Pump Run Time" entity, which can only
    # express one run per day and so sits frozen on the first of a multi-cycle
    # schedule. device_class timestamp lets HA render it as "in 2 hours".
    pub(
        f"homeassistant/sensor/gardyn/{IDENTIFIER}_pump_next_run/config",
        {
            "name": "Next Pump Run",
            "unique_id": IDENTIFIER + "_pump_next_run",
            "state_topic": BASE_TOPIC + "/schedule/pump/next",
            "device_class": "timestamp",
            "icon": "mdi:clock-fast",
            "device": device_info,
        },
    )
    pub(
        f"homeassistant/button/gardyn/{IDENTIFIER}_grow_start/config",
        {
            "name": "Start New Grow Cycle",
            "unique_id": IDENTIFIER + "_grow_start",
            "command_topic": BASE_TOPIC + "/grow/start/set",
            "icon": "mdi:restart",
            "device": device_info,
        },
    )

    # --- Schedule: top-level toggles (per-day windows stay in the web UI) ---
    pub(
        f"homeassistant/switch/gardyn/{IDENTIFIER}_sched_lights/config",
        {
            "name": "Lights Schedule",
            "unique_id": IDENTIFIER + "_sched_lights",
            "state_topic": BASE_TOPIC + "/schedule/lights/enabled",
            "command_topic": BASE_TOPIC + "/schedule/lights/enabled/set",
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": "mdi:calendar-check",
            "device": device_info,
        },
    )
    pub(
        f"homeassistant/switch/gardyn/{IDENTIFIER}_sched_pump/config",
        {
            "name": "Pump Schedule",
            "unique_id": IDENTIFIER + "_sched_pump",
            "state_topic": BASE_TOPIC + "/schedule/pump/enabled",
            "command_topic": BASE_TOPIC + "/schedule/pump/enabled/set",
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": "mdi:calendar-check",
            "device": device_info,
        },
    )
    pub(
        f"homeassistant/switch/gardyn/{IDENTIFIER}_vacation/config",
        {
            "name": "Vacation Mode",
            "unique_id": IDENTIFIER + "_vacation",
            "state_topic": BASE_TOPIC + "/schedule/vacation/enabled",
            "command_topic": BASE_TOPIC + "/schedule/vacation/enabled/set",
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": "mdi:airplane",
            "device": device_info,
        },
    )

    # --- Everyday schedule: set one daily window/run from HA (applied to all 7
    # days). Per-day / multi-window editing still lives in the web UI heatmap. ---
    everyday = [
        (
            "time",
            "sched_lights_on",
            "Lights On Time",
            "schedule/lights/on",
            "mdi:weather-sunny",
            {},
        ),
        (
            "time",
            "sched_lights_off",
            "Lights Off Time",
            "schedule/lights/off",
            "mdi:weather-night",
            {},
        ),
        (
            "number",
            "sched_lights_brightness",
            "Schedule Brightness",
            "schedule/lights/brightness",
            "mdi:brightness-6",
            {"min": 0, "max": 100, "step": 1, "unit_of_measurement": "%"},
        ),
        ("time", "sched_pump_time", "Pump Run Time", "schedule/pump/time", "mdi:water-pump", {}),
        (
            "time",
            "sched_pump_manual_time",
            "Manual Pump Run Time",
            "schedule/pump/manual/time",
            "mdi:water-plus",
            {},
        ),
        (
            "number",
            "sched_pump_duration",
            "Pump Run Duration",
            "schedule/pump/duration",
            "mdi:timer-sand",
            {
                "min": 1,
                "max": MAX_PUMP_MINUTES,
                "step": 1,
                "unit_of_measurement": "min",
            },
        ),
    ]
    for component, obj, name, topic, icon, extra in everyday:
        payload = {
            "name": name,
            "unique_id": IDENTIFIER + "_" + obj,
            "state_topic": BASE_TOPIC + "/" + topic,
            "command_topic": BASE_TOPIC + "/" + topic + "/set",
            "icon": icon,
            "device": device_info,
        }
        payload.update(extra)
        pub(f"homeassistant/{component}/gardyn/{IDENTIFIER}_{obj}/config", payload)


def _reservoir_gallons():
    """The last filtered reservoir figure, for sizing a nutrient dose.

    Reads the value this service already recorded rather than triggering the
    ultrasonic sensor again: publishing grow state runs on its own schedule and
    a second reader cross-talks with the water poll, corrupting both.
    """
    try:
        return gallons_from_state(
            state_lib.load_state(), WATER_FULL_CM, WATER_EMPTY_CM, TANK_CAPACITY_GALLONS
        )
    except Exception:
        logger.exception("Could not size the nutrient dose from the water reading")
        return None


def publish_grow_state(client):
    """Publish the whole grow surface (retained) so HA reflects real state.

    Includes ``grow/food``, which used to be published only by the half-hourly
    reminder thread. That left the "Add Plant Food" alarm lit for up to thirty
    minutes after it was acknowledged -- long enough to look broken, and long
    enough to press the button twice.
    """
    try:
        state = grow_lib.load_state()
        client.publish(BASE_TOPIC + "/grow/stage", state.get("stage", ""), retain=True)
        day = grow_lib._days_since(state.get("started"), datetime.now())
        client.publish(BASE_TOPIC + "/grow/day", str(day), retain=True)
        due = grow_lib.due_reminders(state)
        client.publish(BASE_TOPIC + "/grow/reminder", due[-1] if due else "none", retain=True)
        client.publish(BASE_TOPIC + "/grow/food", "ON" if "nutrient" in due else "OFF", retain=True)
        plan = grow_lib.nutrient_plan(state, gallons=_reservoir_gallons())
        client.publish(
            BASE_TOPIC + "/grow/food/dose", grow_lib.format_nutrient_plan(plan), retain=True
        )
    except Exception:
        logger.exception("Error publishing grow state")


def _time_to_ha(hhmm):
    """'HH:MM' (schedule) -> 'HH:MM:SS' (HA time entity)."""
    return (hhmm or "00:00")[:5] + ":00"


def _time_from_ha(value):
    """'HH:MM:SS' (HA) -> 'HH:MM' (schedule); tolerates already-short values."""
    return value.strip()[:5]


def _everyday_light(schedule):
    """The representative daily light window (first day that has one, else default)."""
    for day in sched_lib.DAYS:
        windows = schedule["lights"]["days"].get(day) or []
        if windows:
            return dict(windows[0])
    return {"onTime": "06:00", "offTime": "22:00", "brightness": 70, "rampMinutes": 0}


def _everyday_pump(schedule):
    """The representative daily pump run (first day that has one, else default)."""
    for day in sched_lib.DAYS:
        runs = schedule["pump"]["days"].get(day) or []
        if runs:
            return dict(runs[0])
    return {"time": "12:00", "duration": 5}


def publish_schedule_state(client):
    """Publish schedule toggles + the everyday window/run, retained for HA."""
    try:
        schedule = sched_lib.normalize_schedule(sched_lib.load_schedule())
        client.publish(
            BASE_TOPIC + "/schedule/lights/enabled",
            "ON" if schedule["lights"]["enabled"] else "OFF",
            retain=True,
        )
        client.publish(
            BASE_TOPIC + "/schedule/pump/enabled",
            "ON" if schedule["pump"]["enabled"] else "OFF",
            retain=True,
        )
        client.publish(
            BASE_TOPIC + "/schedule/vacation/enabled",
            "ON" if schedule["vacation"]["enabled"] else "OFF",
            retain=True,
        )
        light = _everyday_light(schedule)
        client.publish(
            BASE_TOPIC + "/schedule/lights/on", _time_to_ha(light["onTime"]), retain=True
        )
        client.publish(
            BASE_TOPIC + "/schedule/lights/off", _time_to_ha(light["offTime"]), retain=True
        )
        client.publish(
            BASE_TOPIC + "/schedule/lights/brightness",
            str(int(light.get("brightness", 70))),
            retain=True,
        )
        pump = _everyday_pump(schedule)
        client.publish(BASE_TOPIC + "/schedule/pump/time", _time_to_ha(pump["time"]), retain=True)
        client.publish(
            BASE_TOPIC + "/schedule/pump/duration", str(int(pump.get("duration", 5))), retain=True
        )
    except Exception:
        logger.exception("Error publishing schedule state")
    publish_next_pump_run(client)
    publish_one_time_state(client)


def publish_one_time_state(client):
    """Publish the manual-run time, the pending one-off, and the hard cap."""
    try:
        client.publish(
            BASE_TOPIC + "/schedule/pump/manual/time", _time_to_ha(manual_pump_time), retain=True
        )
        client.publish(
            BASE_TOPIC + "/schedule/pump/max_seconds", str(MAX_PUMP_RUN_SECONDS), retain=True
        )
        pending = sched_lib.one_time_pump_runs()
        payload = pending[0]["at"].astimezone().isoformat() if pending else PAYLOAD_NONE
        client.publish(BASE_TOPIC + "/schedule/pump/once/next", payload, retain=True)
    except Exception:
        logger.exception("Error publishing one-time pump run state")


# Cleaning duration presets offered to Home Assistant, in minutes. A select
# rather than a free number: these are the only lengths anyone actually asks
# for, and a list cannot produce a value the cap would then reject.
CLEANING_PRESET_MINUTES = [15, 30, 45, 60, 90, 120]


def cleaning_preset_options():
    """The presets that fit under ``CLEANING_MAX_SECONDS``.

    Filtered rather than clamped, so the dashboard can never offer a duration
    the tower will refuse. Always offers at least one option, because a select
    entity with an empty list is an entity Home Assistant cannot render.
    """
    cap_minutes = max(1, CLEANING_MAX_SECONDS // 60)
    options = [m for m in CLEANING_PRESET_MINUTES if m <= cap_minutes]
    return options or [cap_minutes]


def _default_cleaning_minutes():
    """The preset to preselect: the configured default, snapped to the nearest
    offered option so the select always shows a value that is actually in it."""
    options = cleaning_preset_options()
    want = max(1, CLEANING_DEFAULT_SECONDS // 60)
    return min(options, key=lambda m: (abs(m - want), m))


cleaning_minutes = state_lib.load_state().get("cleaning_minutes") or _default_cleaning_minutes()


def publish_cleaning_state(client):
    """Publish the cleaning switch, its duration, and how long is left.

    Remaining time is published as a plain integer of seconds rather than a
    timestamp: it counts down to zero and then stays there, which is what a
    "is this still running?" glance wants, and it needs no timezone to be right.
    """
    try:
        status = cleaning_lib.status()
        client.publish(
            BASE_TOPIC + "/pump/clean/state", "ON" if status["active"] else "OFF", retain=True
        )
        client.publish(
            BASE_TOPIC + "/pump/clean/remaining", str(status["remaining_seconds"]), retain=True
        )
        client.publish(BASE_TOPIC + "/pump/clean/minutes", str(cleaning_minutes), retain=True)
        client.publish(
            BASE_TOPIC + "/pump/clean/result", status["last_result"] or "none", retain=True
        )
        cutoff = status["cutoff_cm"]
        client.publish(
            BASE_TOPIC + "/pump/clean/cutoff",
            f"{cutoff:.2f}" if cutoff else PAYLOAD_NONE,
            retain=True,
        )
    except Exception:
        logger.exception("Error publishing cleaning state")


def handle_cleaning_command(client, payload):
    """ON starts a cleaning run at the selected duration; OFF ends one.

    A refusal is reported through the switch going straight back to OFF plus a
    WARNING (which the 'Last Log' sensor surfaces in Home Assistant). The
    alternative -- leaving the switch optimistically ON -- would show a cleaning
    run that is not happening, which is the worst of both.
    """
    command = (payload or "").strip().upper()
    if command == "ON":
        if cleaning_lib.is_active():
            publish_cleaning_state(client)
            return
        try:
            session = start_cleaning(seconds=cleaning_minutes * 60)
        except (ValueError, CleaningRefused) as exc:
            logger.warning("Cleaning run refused: %s", exc)
            publish_cleaning_state(client)
            return
        logger.info("Cleaning run started from Home Assistant (%ss)", session["seconds"])
    elif command == "OFF":
        if cleaning_lib.is_active():
            stop_cleaning(cleaning_lib.DONE_STOPPED)
    else:
        logger.warning("Ignoring unrecognized cleaning command: %r", payload)
        return

    # Republish both: starting a clean turns the pump on, and the pump entity
    # would otherwise not catch up until the next reconcile poll.
    publish_cleaning_state(client)
    publish_pump_state(client)


def handle_cleaning_minutes(client, payload):
    global cleaning_minutes
    try:
        minutes = int(float(str(payload).strip()))
    except (TypeError, ValueError):
        logger.warning("Ignoring unusable cleaning duration: %r", payload)
        return
    if minutes not in cleaning_preset_options():
        logger.warning("Ignoring out-of-range cleaning duration: %r", minutes)
        return
    cleaning_minutes = minutes
    state_lib.save_state(cleaning_minutes=minutes)
    publish_cleaning_state(client)


@pump_locked
def enforce_cleaning_deadline(client):
    """Backstop for the watchdog in the pump routes.

    That watchdog is a thread, and threads die with their process. This runs on
    the reconcile loop, which is the one thing guaranteed to keep ticking, so a
    cleaning run cannot outlive the deadline just because the thread that owned
    it went away. Returns True when it ended a run.
    """
    try:
        if cleaning_lib.expired():
            logger.warning("Cleaning deadline passed; stopping the pump")
            stop_cleaning(cleaning_lib.DONE_COMPLETED)
            publish_cleaning_state(client)
            return True
        if cleaning_lib.is_active():
            ok, reason = cleaning_lib.water_verdict()
            if not ok:
                logger.warning("Cleaning run stopping: %s", reason)
                stop_cleaning(
                    cleaning_lib.DONE_NO_READING
                    if "reading" in reason
                    else cleaning_lib.DONE_LOW_WATER
                )
                publish_cleaning_state(client)
                return True
    except Exception:
        logger.exception("Error enforcing the cleaning deadline")
    return False


def sync_cleaning_state(client, was_active):
    """Keep Home Assistant's cleaning entities in step. Returns the new state.

    Pulled out of the reconcile loop so the ON->OFF edge is testable: that loop
    is a ``while True``, and the edge is exactly what used to be missed.

    A cleaning run is usually ended by something holding no MQTT client -- the
    watchdog thread in the pump routes, ``POST /pump/clean/stop``, ``POST
    /pump/off``, or the physical button. Each stops the pump and clears the
    session, and none can announce it. Publishing only *while* a run was active
    therefore left the retained "ON" standing: the pump stopped on time and the
    Home Assistant switch sat on forever.
    """
    now_active = cleaning_lib.is_active()
    if enforce_cleaning_deadline(client):
        # It ended the run and published the stop itself.
        return False
    if now_active:
        # Live countdown for "Cleaning Time Left".
        publish_cleaning_state(client)
    elif was_active:
        logger.info("Cleaning run ended outside this service; publishing OFF")
        publish_cleaning_state(client)
    return now_active


def arm_one_time_pump_run(client):
    """Install a single dated cron entry at the manual run time.

    Routed through sched_lib.add_one_time_pump_run(), which writes its own
    marked line rather than going through apply_schedule() -- so pressing this
    can never rewrite or discard the recurring schedule.
    """
    try:
        run = sched_lib.add_one_time_pump_run(manual_pump_time, sched_lib.default_pump_duration())
        logger.info(
            "Armed a one-time pump run at %s for %ss", run["at"].isoformat(), run["seconds"]
        )
    except ValueError as exc:
        logger.warning("Rejected one-time pump run: %s", exc)
    except FileNotFoundError:
        logger.error("Cannot arm a one-time pump run: crontab unavailable")
    publish_one_time_state(client)


def _next_pump_payload():
    """The next scheduled pump run as ISO 8601 with a UTC offset, which is what
    Home Assistant's timestamp device_class needs to render a relative time
    ("in 2 hours"). The reset sentinel when the pump schedule is off or empty."""
    try:
        upcoming = sched_lib.next_pump_run(sched_lib.load_schedule())
    except Exception:
        logger.exception("Error computing the next pump run")
        return PAYLOAD_NONE
    return upcoming.astimezone().isoformat() if upcoming else PAYLOAD_NONE


def publish_next_pump_run(client):
    """Publish when the next scheduled pump run starts."""
    client.publish(BASE_TOPIC + "/schedule/pump/next", _next_pump_payload(), retain=True)


def _apply_schedule(client, schedule):
    """Persist + rewrite crontab (tolerating a missing crontab), then republish."""
    try:
        sched_lib.apply_schedule(schedule)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        # crontab missing/unavailable (e.g. off-Pi) — schedule is still saved.
        logger.warning("Schedule saved but crontab not applied: %s", exc)
    publish_schedule_state(client)


# Each setter below loads the saved schedule, edits it and applies it. The
# whole sequence runs under the schedule lock, which the REST API's apply and
# the nightly refresh also take, so a write from another process cannot land
# between the load and the apply and be silently overwritten. The lock is taken
# inside the pump lock on_message already holds, never the other way round.
def _set_schedule_flag(client, section, enabled):
    """Flip a top-level schedule enable flag, rewrite crontab, and republish state."""
    with sched_lib.locked():
        schedule = sched_lib.normalize_schedule(sched_lib.load_schedule())
        schedule[section]["enabled"] = enabled
        _apply_schedule(client, schedule)


def _set_light_brightness(client, brightness):
    """Set brightness on every existing window, preserving each window's times.

    The counterpart of _set_pump_duration: brightness is a property of each
    window rather than a description of the day, so it applies to all of them
    and the window count is untouched.
    """
    with sched_lib.locked():
        schedule = sched_lib.normalize_schedule(sched_lib.load_schedule())
        touched = 0
        for day in sched_lib.DAYS:
            for window in schedule["lights"]["days"][day]:
                window["brightness"] = brightness
                touched += 1
        if not touched:
            # Nothing scheduled yet, so seed a window per day rather than doing nothing.
            seed = _everyday_light(schedule)
            seed["brightness"] = brightness
            for day in sched_lib.DAYS:
                schedule["lights"]["days"][day] = [dict(seed)]
        logger.info(
            "Set light brightness to %s%% across %s existing window(s)", brightness, touched
        )
        _apply_schedule(client, schedule)


def _set_light_first_window(client, **changes):
    """Move the *first* window of each day, leaving any later windows untouched.

    The counterpart of _set_pump_first_time. A single on/off pair cannot express
    a multi-window day, so this previously wrote one window over all seven days
    and silently discarded the rest -- the same defect the pump setters carried.
    Moving one window is a predictable, reversible edit; collapsing the day to
    it is not.
    """
    with sched_lib.locked():
        schedule = sched_lib.normalize_schedule(sched_lib.load_schedule())
        # Resolved once: appending to an empty day would otherwise change what
        # the representative window is for the days after it.
        seed = _everyday_light(schedule)
        for day in sched_lib.DAYS:
            windows = schedule["lights"]["days"][day]
            if windows:
                windows[0].update(changes)
            else:
                windows.append({**seed, **changes})
        logger.info("Updated the first light window of each day: %s", changes)
        _apply_schedule(client, schedule)


def _set_pump_duration(client, minutes):
    """Set the duration on every existing run, preserving each run's time.

    The previous behaviour rewrote all seven days down to a single run, so
    nudging the duration control silently discarded a multi-cycle schedule --
    seven 3-minute runs became one. This keeps every run and changes only how
    long each lasts, which is what the control appears to promise.
    """
    with sched_lib.locked():
        schedule = sched_lib.normalize_schedule(sched_lib.load_schedule())
        touched = 0
        for day in sched_lib.DAYS:
            for run in schedule["pump"]["days"][day]:
                run["duration"] = minutes
                touched += 1
        if not touched:
            # Nothing scheduled yet, so seed a run per day rather than doing nothing.
            for day in sched_lib.DAYS:
                schedule["pump"]["days"][day] = [{"time": "12:00", "duration": minutes}]
        logger.info("Set pump duration to %s min across %s existing run(s)", minutes, touched)
        _apply_schedule(client, schedule)


def _set_pump_first_time(client, hhmm):
    """Move the *first* run of each day, leaving any later runs untouched.

    A single scalar cannot express a multi-run day. Moving one run is a
    predictable, reversible edit; collapsing the day to it is not.
    """
    with sched_lib.locked():
        schedule = sched_lib.normalize_schedule(sched_lib.load_schedule())
        for day in sched_lib.DAYS:
            runs = schedule["pump"]["days"][day]
            if runs:
                runs[0]["time"] = hhmm
            else:
                runs.append({"time": hhmm, "duration": sched_lib.default_pump_duration(schedule)})
        logger.info("Moved the first pump run of each day to %s", hhmm)
        _apply_schedule(client, schedule)


def on_connect(client, userdata, flags, rc, properties=None):
    logger.info(f"Connected with result code {rc}")
    client.subscribe(BASE_TOPIC + "/#")
    # client.subscribe(BASE_TOPIC + "/light/brightness/set")
    # Mark the device online (counterpart to the LWT 'offline' set before connect).
    client.publish(AVAILABILITY_TOPIC, "online", retain=True)
    send_discovery_messages(client)
    # Both thresholds, before the state that depends on them: the number entity
    # otherwise sits at "unknown" until someone writes it.
    publish_water_thresholds(client)
    publish_water_low_mode(client)
    # Restate the low-water and pump verdicts on every connect so a stale retained
    # "ON" (e.g. from before a restart) clears immediately instead of lingering.
    # Not a new evaluation: the water poll thread owns those, and a second one
    # here counted twice toward the debounce on every restart.
    republish_water_verdict(client)
    publish_watering_skipped(client)
    publish_over_temp_state(client)
    publish_grow_state(client)
    publish_schedule_state(client)
    publish_cleaning_state(client)
    # Report the actuators' true duty cycle so HA never shows a stale retained
    # value. Read-only; restore_actuator_state() owns any actual restoration.
    try:
        publish_light_state(client)
        publish_pump_state(client)
    except Exception:
        logger.exception("Could not publish initial actuator state")

    # Edge-driven so a trip reaches HA in seconds instead of waiting out the
    # half-hour PCB temperature cycle. Rebinding on reconnect is harmless --
    # gpiozero holds one callback per edge, so this replaces rather than stacks.
    if over_temp_alert is not None:
        over_temp_alert.when_pressed = lambda: publish_over_temp_state(client)
        over_temp_alert.when_released = lambda: publish_over_temp_state(client)


@pump_locked
def on_message(client, userdata, msg):
    global brightness, speed, WATER_LOW_CM, manual_pump_time

    # Handle binary payloads (like image topics) — skip decoding
    if msg.topic.endswith("/image/upper_camera") or msg.topic.endswith("/image/lower_camera"):
        logger.debug(f"Received binary image on topic {msg.topic}, skipping decode.")
        return

    try:
        payload = msg.payload.decode("utf-8").strip()
        logger.debug(f"Decoded payload on {msg.topic}: '{payload}'")
    except UnicodeDecodeError:
        logger.error(f"Failed to decode message on topic {msg.topic}. Likely binary.")
        return

    topic_suffix = msg.topic.replace(BASE_TOPIC + "/", "")

    try:
        # === Pump Logic ===
        if topic_suffix in ("pump/command", "pump/speed/set") and state_lib.load_state().get(
            cleaning_lib.UNTIL_KEY
        ):
            if payload.upper() == "OFF" or (topic_suffix == "pump/speed/set" and payload == "0"):
                stop_cleaning()
                _cancel_pump_safety()
                publish_cleaning_state(client)
                publish_pump_state(client)
            else:
                logger.warning("Ordinary pump command refused during cleaning")
                publish_cleaning_state(client)
            return
        if topic_suffix == "pump/command":
            if payload.upper() == "ON":
                if not water_ok_for_pump(client):
                    # Report the real (still stopped) state so HA does not sit
                    # waiting on a transition that never happened.
                    commit_pump_state(client)
                    return
                if speed <= 0:
                    # A previous slider move to 0 must not leave the button inert.
                    speed = DEFAULT_PUMP_SPEED
                pump.set_speed(speed)
                _arm_pump_safety()
                commit_pump_state(client)
            elif payload.upper() == "OFF":
                pump.off()
                _cancel_pump_safety()
                commit_pump_state(client)

        elif topic_suffix == "pump/speed/set" and payload.isdigit():
            requested = int(payload)
            if requested > 100:
                # Validate before touching the global: a stored 150 made every
                # later ON command raise, and the button paths then died with it.
                logger.error("Ignoring out-of-range pump speed %s", payload)
                commit_pump_state(client)
                return
            # The slider must honour the same dry-run guard as the power button.
            if requested > 0 and not water_ok_for_pump(client):
                commit_pump_state(client)
                return
            speed = requested
            pump.set_speed(speed)
            if speed > 0:
                _arm_pump_safety()
            else:
                _cancel_pump_safety()
            commit_pump_state(client)

        # === Light Logic ===
        elif topic_suffix == "light/command":
            if payload.upper() == "ON":
                light.set_duty_cycle(brightness)
                commit_light_state(client)
            elif payload.upper() == "OFF":
                light.off()
                commit_light_state(client)

        elif topic_suffix == "light/brightness/set" and payload.isdigit():
            requested = int(payload)
            if requested > 100:
                logger.error("Ignoring out-of-range brightness %s", payload)
                commit_light_state(client)
                return
            brightness = requested
            light.set_duty_cycle(brightness)
            commit_light_state(client)

        # === Water Level ===
        elif topic_suffix == "water/level/get":
            distance = safe_distance_measure()
            if distance is not None:
                publish_water_readings(client, distance)

        elif topic_suffix == "refresh/all":
            # Camera capture takes several seconds; never block the MQTT loop.
            threading.Thread(target=refresh_all, args=(client,), daemon=True).start()

        elif topic_suffix == "water/low/cm/set":
            if not valid_water_threshold(payload):
                # Past the tank floor, negative, or not a number: none of these
                # is a threshold, and when the cutoff is unset this value *is*
                # the interlock. Republish so the control snaps back.
                logger.error(
                    "Rejecting water low threshold %r (must be 0-%.2f cm)",
                    payload,
                    water_threshold_max(),
                )
                publish_water_thresholds(client)
            else:
                WATER_LOW_CM = float(payload)
                if PUMP_CUTOFF_CM and WATER_LOW_CM > PUMP_CUTOFF_CM:
                    logger.warning(
                        "Water low alert %.2f cm is past the pump cutoff %.2f cm; "
                        "the cutoff keeps the earlier trip",
                        WATER_LOW_CM,
                        PUMP_CUTOFF_CM,
                    )
                # Persist it, or the next restart silently reverts to the .env
                # value while Home Assistant keeps showing this retained one --
                # the dashboard and the running guard disagreeing with nothing
                # to indicate it.
                state_lib.save_state(water_low_cm=WATER_LOW_CM)
                publish_water_thresholds(client)
                publish_water_low_mode(client)
                update_water_low_state(client)

        # === Sensor Data on Request ===
        elif topic_suffix == "pcb/temperature/get":
            pcb_temp = get_pcb_temperature()
            client.publish(BASE_TOPIC + "/pcb/temperature", f"{pcb_temp:.2f}", retain=True)

        elif topic_suffix == "temperature/get":
            temperature = temperature_sensor.read()
            client.publish(BASE_TOPIC + "/temperature", f"{temperature:.2f}", retain=True)

        elif topic_suffix == "humidity/get":
            humidity = humidity_sensor.read()
            client.publish(BASE_TOPIC + "/humidity", f"{humidity:.2f}", retain=True)

        # === Grow cycle (HA control) ===
        elif topic_suffix == "grow/stage/set":
            # Load-modify-save under the grow file's own lock: the REST API
            # edits the same file from another process.
            grow_lib.change_stage(payload)
            publish_grow_state(client)

        elif topic_suffix == "grow/start/set":
            grow_lib.start_cycle()
            publish_grow_state(client)

        elif topic_suffix == "grow/acknowledge/set":
            # Payload is the reminder key, carried by each button's
            # payload_press. Republishing includes grow/food, so the alarm
            # clears in the same round trip rather than waiting for the
            # half-hourly reminder thread.
            grow_lib.acknowledge_reminder(payload)
            logger.info("Acknowledged grow reminder: %s", payload)
            publish_grow_state(client)

        # === Schedule toggles (HA control; rewrites crontab) ===
        elif topic_suffix == "schedule/lights/enabled/set":
            _set_schedule_flag(client, "lights", payload.upper() == "ON")

        elif topic_suffix == "schedule/pump/enabled/set":
            _set_schedule_flag(client, "pump", payload.upper() == "ON")

        elif topic_suffix == "schedule/vacation/enabled/set":
            _set_schedule_flag(client, "vacation", payload.upper() == "ON")

        # === Everyday schedule setters ===
        # Each edits the saved schedule in place rather than replacing it: a
        # scalar from HA cannot express a multi-window/multi-run day, so none of
        # these may collapse one. See the setters for what each touches.
        elif topic_suffix == "schedule/lights/on/set":
            _set_light_first_window(client, onTime=_time_from_ha(payload))

        elif topic_suffix == "schedule/lights/off/set":
            _set_light_first_window(client, offTime=_time_from_ha(payload))

        elif topic_suffix == "schedule/lights/brightness/set" and payload.isdigit():
            _set_light_brightness(client, max(0, min(100, int(payload))))

        elif topic_suffix == "schedule/pump/time/set":
            _set_pump_first_time(client, _time_from_ha(payload))

        elif topic_suffix == "schedule/pump/duration/set" and payload.isdigit():
            _set_pump_duration(client, max(1, min(MAX_PUMP_MINUTES, int(payload))))

        elif topic_suffix == "schedule/pump/manual/time/set":
            manual_pump_time = _time_from_ha(payload)
            state_lib.save_state(manual_pump_time=manual_pump_time)
            publish_one_time_state(client)

        elif topic_suffix == "schedule/pump/manual/run/set":
            arm_one_time_pump_run(client)

        elif topic_suffix == "pump/clean/set":
            handle_cleaning_command(client, payload)

        elif topic_suffix == "pump/clean/minutes/set":
            handle_cleaning_minutes(client, payload)

    except ValueError as e:
        logger.warning(f"Rejected message on topic {msg.topic}: {e}")
    except Exception as e:
        logger.exception(f"Error handling message on topic {msg.topic}: {e}")


def publish_over_temp_state(client):
    """Publish whether the PCT2075's alert pin is asserting.

    Silent when the alert is unavailable: publishing OFF would claim the board
    is fine when nothing is actually watching it, which is the one reading worse
    than none. The entity stays unknown in HA instead, which is honest.
    """
    if over_temp_alert is None:
        return
    asserting = over_temp_alert.is_pressed
    if asserting:
        logger.warning("PCB OVER TEMPERATURE: alert pin asserted (trips at %.1f C)", OVER_TEMP_HIGH)
    client.publish(BASE_TOPIC + "/pcb/over_temp/state", "ON" if asserting else "OFF")


def publish_pcb_temperature(client):
    while True:
        try:
            pcb_temp = get_pcb_temperature()
            logger.info(f"Publishing PCB Temperature: {pcb_temp:.2f}°C")
            client.publish(BASE_TOPIC + "/pcb/temperature", f"{pcb_temp:.2f}", retain=True)
            # The pin's own edges publish immediately; this is the periodic
            # resync, so a missed edge cannot leave HA stuck on a stale state.
            publish_over_temp_state(client)
        except Exception as e:
            logger.error(f"Failed to read or publish PCB temperature: {e}")
        sleep(publish_frequency)


def publish_temperature(client):
    while True:
        try:
            temperature = temperature_sensor.read()
            logger.info(f"Publishing Temperature: {temperature:.2f}°C")
            client.publish(BASE_TOPIC + "/temperature", f"{temperature:.2f}", retain=True)
        except Exception as e:
            logger.error(f"Failed to read or publish ambient temperature: {e}")
        sleep(publish_frequency)


def publish_humidity(client):
    while True:
        try:
            humidity = humidity_sensor.read()
            logger.info(f"Publishing Humidity: {humidity:.2f}%")
            client.publish(BASE_TOPIC + "/humidity", f"{humidity:.2f}", retain=True)
        except Exception as e:
            logger.error(f"Failed to read or publish ambient humidity: {e}")
        sleep(publish_frequency)


def publish_water_level(client):
    while True:
        # One spike-rejected reading drives both the level telemetry and the
        # debounced low-water alert. Checked every few minutes so a transient
        # false alarm self-clears quickly instead of sticking for half an hour.
        distance = evaluate_water_low(client)
        if distance is None:
            distance = measure_distance_median()
        if distance is not None:
            logger.info(f"Publishing Water Level: {distance:.2f}cm airgap")
            publish_water_readings(client, distance)
        waited = 0
        while waited < WATER_CHECK_SECONDS:
            sleep(1)
            waited += 1
            if cleaning_lib.is_active() and waited >= max(1, config.CLEANING_TICK_SECONDS):
                break


@contextmanager
def full_light_for_capture():
    """Hold the light at 100% while the cameras capture, when configured.

    Tower 3's USB camera hub only enumerates reliably while the light is steady
    at 0% or 100%, and a step between two levels resets it now and then. With
    ``LIGHT_ON_VIA_FULL_SECONDS`` set, a capture under a partial light goes to
    full, waits for the hub, captures, and only then steps back down -- so a
    reset on the way down costs nothing until the next capture, which heals it
    again. A no-op when unconfigured, or when the light is already off or full.
    """
    hold = config.LIGHT_ON_VIA_FULL_SECONDS
    level = light.get_brightness() if hold > 0 else 0
    if not (hold > 0 and 0 < level < 100):
        yield
        return
    logger.info("Holding the light at 100%% for %ss so the camera hub enumerates", hold)
    light.set_brightness(100)
    sleep(hold)
    try:
        yield
    finally:
        light.set_brightness(level)


def _persist_camera_health(cam, connected, error):
    """Record a capture verdict so ``GET /camera/health`` can report it.

    Best effort: the state file is for the page's "needs you" list, and a
    problem writing it must not turn a good capture into a failed one.
    """
    try:
        state_lib.save_state(
            **{
                f"camera_{cam}_connected": connected,
                f"camera_{cam}_checked_at": datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                ),
                f"camera_{cam}_error": error,
            }
        )
    except Exception:  # noqa: BLE001 - never let bookkeeping fail a capture
        logger.warning("Could not persist %s camera health", cam, exc_info=True)


def capture_and_publish_images(client):
    """Capture one frame from each camera, archive it, and publish the JPEGs.

    Goes through ``camera_mod.capture`` rather than building its own fswebcam
    argv. That module documents itself as the single home for capture behaviour
    and was being bypassed here, so the two had already drifted -- and, more to
    the point, the lock that stops two captures colliding on one USB node lives
    there. This function runs on the hourly thread *and* on the thread
    ``refresh/all`` spawns, so it was the likeliest pair to collide.

    Each camera is captured, archived and published on its own: a tower with
    one dead camera still gets the other's frame to HA, and the failure is
    raised afterwards so the caller logs it. A camera that fails is marked
    offline on its connectivity topic and its retained frame is cleared from
    the broker, so nothing keeps serving an old picture as current; a camera
    that works is marked online.
    """
    cameras = (
        ("upper", UPPER_CAMERA_DEVICE, UPPER_IMAGE_PATH, BASE_TOPIC + "/image/upper_camera"),
        ("lower", LOWER_CAMERA_DEVICE, LOWER_IMAGE_PATH, BASE_TOPIC + "/image/lower_camera"),
    )
    failures = []
    with full_light_for_capture():
        for cam, device, path, topic in cameras:
            try:
                camera_mod.capture(device, path, CAMERA_RESOLUTION)
            except (subprocess.CalledProcessError, camera_mod.CameraError) as exc:
                failures.append(f"{cam} camera ({device}): {exc}")
                # An empty retained payload deletes the retained message.
                client.publish(topic, payload=b"", qos=0, retain=True)
                client.publish(camera_availability_topic(cam), "offline", retain=True)
                _persist_camera_health(cam, False, str(exc))
                continue
            logger.info(f"Captured image from {cam} camera ({device})")
            # Archive timestamped frames for timelapse assembly.
            camera_mod.archive_frame(path, cam)
            with open(path, "rb") as f:
                client.publish(topic, payload=f.read(), qos=0, retain=True)
            client.publish(camera_availability_topic(cam), "online", retain=True)
            _persist_camera_health(cam, True, None)
            logger.info("Published image to /image/%s_camera", cam)
            # Leaf cover reads the frame already on disk: one ffmpeg decode,
            # no second capture, and it never raises.
            leaf_cover.record(cam, path)
    if failures:
        raise camera_mod.CameraError("; ".join(failures))


def refresh_all(client):
    """Force an immediate read of every sensor, actuator and camera.

    Each step is isolated so one flaky sensor (the AM2320 in particular) cannot
    stop the rest of the refresh. The actuator steps are read-only: they report
    the live duty cycle of the light and pump without changing either.
    """
    logger.info("Refresh All: starting forced poll")

    steps = (
        ("water level", lambda: publish_water_readings(client, safe_distance_measure())),
        ("water low state", lambda: update_water_low_state(client)),
        (
            "pcb temperature",
            lambda: client.publish(
                BASE_TOPIC + "/pcb/temperature", f"{get_pcb_temperature():.2f}", retain=True
            ),
        ),
        ("pcb over-temp state", lambda: publish_over_temp_state(client)),
        (
            "temperature",
            lambda: client.publish(
                BASE_TOPIC + "/temperature", f"{temperature_sensor.read():.2f}", retain=True
            ),
        ),
        (
            "humidity",
            lambda: client.publish(
                BASE_TOPIC + "/humidity", f"{humidity_sensor.read():.2f}", retain=True
            ),
        ),
        ("light state", lambda: publish_light_state(client)),
        ("pump state", lambda: publish_pump_state(client)),
        ("cameras", lambda: capture_and_publish_images(client)),
    )

    failed = []
    for name, step in steps:
        try:
            step()
            logger.info("Refresh All: %s OK", name)
        except Exception as exc:
            failed.append(name)
            logger.error("Refresh All: %s FAILED (%s)", name, exc)

    status = "OK" if not failed else "PARTIAL: " + ", ".join(failed) + " failed"
    client.publish(BASE_TOPIC + "/refresh/status", status, retain=True)
    client.publish(
        BASE_TOPIC + "/refresh/last",
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        retain=True,
    )
    logger.info("Refresh All: finished (%s)", status)


def publish_images(client):
    while True:
        try:
            capture_and_publish_images(client)
        except (subprocess.CalledProcessError, camera_mod.CameraError) as e:
            logger.error(f"Camera capture failed: {e}")
        except Exception:
            logger.exception("Unexpected error during image capture/publish")

        sleep(IMAGE_INTERVAL_SECONDS)


@pump_locked
def restore_actuator_state(client):
    """Restore light/pump to their last persisted state after a restart (#3)."""
    global pump_state, brightness, speed
    saved = state_lib.load_state()
    brightness = saved.get("brightness", brightness)
    speed = saved.get("speed", speed)
    try:
        if saved.get("light_on"):
            light.set_duty_cycle(brightness)
            # Retained state plus brightness, and the toggle flag synced from
            # the pin: a bare unretained "ON" left HA on the old level and left
            # it with nothing at all after its own restart.
            commit_light_state(client)

        # A cleaning run that still has time left is restored *as a cleaning
        # run*, before the ordinary pump restore below gets a chance to arm the
        # five-minute cap over it -- which would end a resumed two-hour clean
        # five minutes after every restart.
        #
        # SIGTERM stops the pump but deliberately leaves the deadline in the
        # state file, so a service restart picks the run back up while a genuine
        # outage long enough to pass the deadline does not: session() reports an
        # elapsed run as no run, and resume_cleaning_if_active() stops it.
        resumed = resume_cleaning_if_active()
        if resumed is not None:
            pump_state = True
            pump.set_speed(resumed["speed"])
            publish_pump_state(client)
            publish_cleaning_state(client)
            logger.info("Restored actuator state mid-clean: %s", saved)
            return

        if saved.get(cleaning_lib.UNTIL_KEY):
            pump_state = False
            return
        if saved.get("pump_on") and pump_allowed()[0]:
            pump.set_speed(speed)
            _arm_pump_safety()
            commit_pump_state(client)
        logger.info("Restored actuator state: %s", saved)
    except Exception as exc:
        logger.error("Failed to restore actuator state: %s", exc)


def reconcile_actuator_state(client):
    """Republish the actuators' real duty cycles on a timer.

    cron, the REST API, the CLI and the physical button all drive the hardware
    without passing through this service, so a service that only publishes what
    it commanded drifts: Home Assistant showed the light OFF while it was on at
    65%, and the pump OFF through a scheduled run. gpiozero reads PWM duty back
    through pigpiod, so polling reports the truth whoever made the change.

    The duty cycles are read straight from pigpiod (silently) and only a change
    triggers a publish, so this neither spams the broker nor the log. It also
    refreshes the persisted actuator state, which the cron path never touches --
    that stale file is why power-loss recovery could not restore a scheduled
    light.
    """
    global light_state, pump_state, brightness, speed
    interval = ACTUATOR_POLL_SECONDS
    if not interval:
        logger.info("Using cleaning safety polling interval while ordinary polling is disabled")
        interval = max(1, config.CLEANING_TICK_SECONDS)

    last = None
    last_next_run = None
    # Whether a cleaning run was active on the previous pass. A run is usually
    # ended by the watchdog thread in the pump routes, by POST /pump/clean/stop,
    # or by POST /pump/off -- none of which hold an MQTT client, so none of them
    # can announce it. Remembering the previous state lets this loop publish the
    # ON->OFF edge on their behalf.
    last_cleaning = cleaning_lib.is_active()
    # Seeded from the file so a restart does not re-announce an old refusal;
    # on_connect has already published it.
    last_skipped = state_lib.load_state().get("watering_refused_at")
    while True:
        try:
            last_skipped = sync_watering_skipped(client, last_skipped)
            # The next-run sensor has to advance once a run has passed. It changes
            # only a handful of times a day, so publish it only when it moves.
            upcoming = _next_pump_payload()
            if upcoming != last_next_run:
                client.publish(BASE_TOPIC + "/schedule/pump/next", upcoming, retain=True)
                last_next_run = upcoming

            with file_lock(config.STATE_FILE + ".pump.lock"):
                light_pct = _live_duty_percent(light)
                pump_pct = _live_duty_percent(pump)

                # The cap belongs to the pump being ON, not to whoever turned it on.
                # cron, the REST API and a water.sh killed before its EXIT trap can
                # all leave the pump energized with nobody holding a deadline for it.
                #
                # Deliberately outside the change-guard below: a *failed* auto-off
                # leaves the duty cycle unchanged, so a check that only ran on change
                # would never notice and the pump would run on unattended.
                # _ensure_pump_safety_armed() will not extend a pending timer, so
                # polling this cannot push the deadline out. A None reading (pigpio
                # unavailable) means "unknown" and is left alone.
                # Before arming anything: a cleaning run past its deadline, or over
                # a tank that has dropped below the cleaning cutoff, ends here. This
                # loop is the one thing guaranteed to keep ticking, so it is the
                # backstop for the watchdog thread in the pump routes.
                was_cleaning = last_cleaning
                last_cleaning = sync_cleaning_state(client, was_cleaning)
                if was_cleaning and not last_cleaning:
                    # The pump was turned off as the run ended; re-read it so the
                    # safety-cap logic below sees the real duty cycle.
                    pump_pct = _live_duty_percent(pump)

                if pump_pct:
                    if _ensure_pump_safety_armed():
                        logger.warning(
                            "Pump running at %s%% with no safety cap pending "
                            "(started outside this service); armed the %ss cap",
                            pump_pct,
                            MAX_PUMP_RUN_SECONDS,
                        )
                elif pump_pct == 0:
                    _cancel_pump_safety()

                snapshot = (light_pct, pump_pct)
                if None not in snapshot and snapshot != last:
                    # Published straight from the polled percentages rather than via a
                    # helper that re-reads the pins, so this needs nothing beyond the
                    # topics the light/pump discovery already declares.
                    client.publish(
                        BASE_TOPIC + "/light/state", "ON" if light_pct > 0 else "OFF", retain=True
                    )
                    client.publish(
                        BASE_TOPIC + "/light/brightness/state", str(light_pct), retain=True
                    )
                    client.publish(
                        BASE_TOPIC + "/pump/state", "ON" if pump_pct > 0 else "OFF", retain=True
                    )
                    client.publish(BASE_TOPIC + "/pump/speed/state", str(pump_pct), retain=True)
                    logger.info(
                        "Actuator state: light %s at %s%%, pump %s at %s%%",
                        "ON" if light_pct > 0 else "OFF",
                        light_pct,
                        "ON" if pump_pct > 0 else "OFF",
                        pump_pct,
                    )
                    light_state = light_pct > 0
                    pump_state = pump_pct > 0
                    if light_pct > 0:
                        brightness = light_pct
                    if pump_pct > 0 and not cleaning_lib.is_active():
                        speed = pump_pct
                    state_lib.save_state(
                        light_on=light_state,
                        brightness=brightness,
                        pump_on=pump_state,
                        speed=speed,
                    )
                    last = snapshot
        except Exception:
            logger.exception("Error reconciling actuator state")
        sleep(interval)


def _live_duty_percent(driver):
    """A driver's current duty cycle as a whole percent, read from pigpiod.

    Deliberately silent -- the drivers' own getters log on every call, which at
    poll frequency would bury the log. Returns None when it cannot be read.
    """
    fraction = current_duty_fraction(getattr(driver.gpio, "pi", None), driver.pin, default=None)
    return None if fraction is None else int(round(fraction * 100))


@pump_locked
def apply_scheduled_state(client):
    """Bring the light in line with what the schedule says should be on now.

    Cron drives the actuators through the ``light``/``water`` CLIs, which never
    touch the persisted actuator state, so ``restore_actuator_state`` can only
    ever recover a state some MQTT/HA action last wrote. After a power cut in the
    middle of a photoperiod that leaves the tower dark until the next scheduled
    on-time -- up to a full day. Replaying the schedule's current expectation on
    startup closes that gap, and runs after the saved-state restore so the
    schedule wins over a stale value.

    The pump is reported but deliberately not started: this runs on every
    connect, and a service that crash-loops would otherwise re-trigger watering
    each time, whereas a missed run self-heals at the next scheduled one.
    """
    global light_state, brightness
    if cleaning_lib.is_active():
        return
    try:
        schedule = sched_lib.load_schedule()
        expected = sched_lib.expected_light_state(schedule)
        if expected is None:
            logger.info("Schedule has no light opinion; leaving the light as-is")
        else:
            should_be_on, level = expected
            if should_be_on:
                light_state = True
                brightness = level
                light.set_duty_cycle(level)
            else:
                light_state = False
                light.off()
            # Report through the shared publisher rather than hand-rolling the
            # topics: this published brightness to `<base>/light/brightness`,
            # which no entity subscribes to -- discovery declares
            # `<base>/light/brightness/state`. One caller owning the topic
            # strings is what stops the pair drifting apart again.
            publish_light_state(client)
            state_lib.save_state(light_on=light_state, brightness=brightness)
            logger.info("Applied scheduled light state: on=%s brightness=%s", should_be_on, level)

        owed = sched_lib.expected_pump_run(schedule)
        if owed:
            logger.warning(
                "A scheduled pump run has %ss left; not auto-starting it. "
                "Next scheduled run will proceed normally.",
                owed,
            )
    except Exception:
        logger.exception("Error applying scheduled state")


def publish_grow_reminders(client):
    """Publish grow stage and any due reminders (thinning/root/harvest/nutrient)."""
    while True:
        try:
            publish_grow_state(client)
            grow_state = grow_lib.load_state()
            client.publish(BASE_TOPIC + "/grow/stage", grow_state.get("stage", ""), retain=True)
            day = grow_lib._days_since(grow_state.get("started"), datetime.now())
            client.publish(BASE_TOPIC + "/grow/day", str(day), retain=True)
            due = grow_lib.due_reminders(grow_state)
            # Dedicated "add plant food" alarm for Home Assistant.
            client.publish(
                BASE_TOPIC + "/grow/food", "ON" if "nutrient" in due else "OFF", retain=True
            )
            # Latest due reminder as a retained sensor value (or "none").
            client.publish(BASE_TOPIC + "/grow/reminder", due[-1] if due else "none", retain=True)
            for reminder in due:
                logger.info("Grow reminder due: %s", reminder)
        except Exception:
            logger.exception("Error publishing grow reminders")
        sleep(int(publish_frequency))


def graceful_shutdown(signum, frame):
    """Turn the pump off and release pigpio cleanly on SIGTERM/SIGINT (#3).

    A cleaning run's deadline is deliberately left in place. Stopping the pump
    is unconditional -- nothing should keep spinning through a shutdown -- but
    discarding the session would turn every `systemctl restart` into a silently
    abandoned clean. Leaving it lets ``restore_actuator_state`` pick the run
    back up, while an outage long enough to pass the deadline still ends it.
    """
    logger.info("Received signal %s; shutting down gracefully", signum)
    if cleaning_lib.is_active():
        logger.info("Shutting down mid-clean; the run resumes if the service returns in time")
    try:
        pump.off()
        # The pump is off now, so say so: the reconcile loop records pump_on for
        # *any* run it observes, cron's included, and restore_actuator_state
        # would otherwise restart a stopped cron run as a fresh 300 s run on the
        # next connect. A cleaning session keeps its own deadline (see above).
        try:
            state_lib.save_state(pump_on=False)
        except Exception:
            logger.exception("Could not record the pump as off at shutdown")
        # gpiozero's DistanceSensor keeps a queue-filling thread reading through
        # pigpio. pump.close() drops that connection, so a sensor left open had
        # its thread die on a dead socket ("OSError: [Errno 9] Bad file
        # descriptor") in the journal at every SIGTERM. Stop it first. Nothing
        # else here runs a background thread: the Buttons only use pigpio
        # callbacks. A failure must not skip the pump close below.
        if distance_sensor is not None:
            try:
                distance_sensor.close()
            except Exception:
                logger.exception("Could not close the distance sensor at shutdown")
        pump.close()
        # Deliberately no light.close(): gpiozero writes 0 to the pin on close,
        # so every `systemctl restart` switched the grow light off, and with the
        # broker unreachable nothing switched it back on until the next cron
        # edge. pigpiod keeps the duty cycle across our restarts; leave it.
    except Exception as exc:
        logger.error("Error during graceful shutdown: %s", exc)
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, graceful_shutdown)
    signal.signal(signal.SIGINT, graceful_shutdown)

    # Before connecting: on_connect publishes the threshold, and the water
    # polling threads compare against it, so both must see the restored value.
    restore_water_threshold()

    logger.info(f"Connecting to {BROKER} on port {PORT} with keep alive {KEEP_ALIVE_INTERVAL}")
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    client.username_pw_set(USERNAME, PASSWORD)
    # Last Will: broker marks us offline in HA if the connection drops.
    client.will_set(AVAILABILITY_TOPIC, "offline", retain=True)

    # Mirror WARNING+ logs to MQTT for the HA 'Last Log' sensor. Skip paho's own
    # logger to avoid any publish/log feedback.
    mqtt_log_handler = MqttLogHandler(client, LOG_TOPIC)
    mqtt_log_handler.addFilter(lambda record: not record.name.startswith("paho"))
    logging.getLogger().addHandler(mqtt_log_handler)

    # Startup recovery runs *before* the broker is involved. It used to live in
    # on_connect, so with Home Assistant's network unreachable the service
    # crash-looped on connect() and nothing restored the light, replayed the
    # schedule, or armed the pump cap and the cleaning backstop. HA is on a
    # different network segment from the towers (DEPLOYMENT.md), so an
    # unreachable broker is this deployment's ordinary failure, not a corner
    # case. Publishes made before the connection simply go nowhere; on_connect
    # republishes the real state once the broker answers.
    restore_actuator_state(client)
    apply_scheduled_state(client)

    actuator_thread = threading.Thread(target=reconcile_actuator_state, args=(client,))
    actuator_thread.daemon = True
    actuator_thread.start()

    # Keep trying rather than exit: a dead connect() left systemd restarting the
    # process every few seconds with none of the protections above running.
    while True:
        try:
            client.connect(BROKER, PORT, KEEP_ALIVE_INTERVAL)
            break
        except (OSError, ValueError) as exc:
            logger.error("Broker %s:%s unreachable (%s); retrying in 30 s", BROKER, PORT, exc)
            sleep(30)

    pcb_temp_thread = threading.Thread(target=publish_pcb_temperature, args=(client,))
    pcb_temp_thread.daemon = True
    pcb_temp_thread.start()

    temperature_thread = threading.Thread(target=publish_temperature, args=(client,))
    temperature_thread.daemon = True
    temperature_thread.start()

    humidity_thread = threading.Thread(target=publish_humidity, args=(client,))
    humidity_thread.daemon = True
    humidity_thread.start()

    water_level_thread = threading.Thread(target=publish_water_level, args=(client,))
    water_level_thread.daemon = True
    water_level_thread.start()

    publish_images_thread = threading.Thread(target=publish_images, args=(client,))
    publish_images_thread.daemon = True
    publish_images_thread.start()

    grow_thread = threading.Thread(target=publish_grow_reminders, args=(client,))
    grow_thread.daemon = True
    grow_thread.start()

    # Recovery ran once at startup, above. It is not repeated on reconnect: a
    # broker blip must not re-arm the pump cap under a running HA-started run,
    # nor re-assert the schedule over a manual light change.
    client.loop_forever()
