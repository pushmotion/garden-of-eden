import argparse
import logging
import os
import sys
import time

import pigpio
from gpiozero import PWMLED
from gpiozero.pins.pigpio import PiGPIOFactory

# Run directly (`python app/sensors/light/light.py --on`) only this file's
# directory is on sys.path, so `import config` fails. Same fix as humidity.py.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))
import config
from app.lib import cleaning, hardware, state
from app.lib.locking import file_lock, pump_locked


class GPIOController:
    def __init__(self, pin, pin_factory=None):
        self.pin = pin
        self.factory = pin_factory
        if config.PIGPIO_HOST:
            self.pi = pigpio.pi(config.PIGPIO_HOST, config.PIGPIO_PORT)
        else:
            self.pi = pigpio.pi()

        if not self.pi.connected:
            raise RuntimeError(
                "Failed to connect to pigpiod daemon. Ensure it's running and accessible."
            )

    def set_frequency(self, frequency):
        if self.pi:
            self.pi.set_PWM_frequency(self.pin, frequency)
        else:
            raise RuntimeError("pigpio.pi client is not initialized.")


class Light:
    def __init__(self, pin=config.LIGHT_PIN, frequency=config.LIGHT_FREQUENCY, pin_factory=None):
        # pigpiod is running on port 8888
        # Note: for docker: PiGPIOFactory(host='pigpiod', port=8888)
        self.pin = pin
        self.pin_factory = pin_factory if pin_factory else PiGPIOFactory()
        # Open the pigpio client first so the pin's live duty cycle can be read
        # and handed to PWMLED as its initial value. Without that, constructing
        # this driver writes 0 and switches the light off -- which happened on
        # every start of the REST API, undoing the cron schedule.
        self.gpio = GPIOController(pin, pin_factory)
        initial = hardware.current_duty_fraction(getattr(self.gpio, "pi", None), pin)
        self.led = PWMLED(self.pin, pin_factory=self.pin_factory, initial_value=initial)
        self.set_frequency(frequency)
        # A service restart closes the previous driver, which drops the pin to
        # zero for the gap, and the new driver then reads the duty pigpio still
        # reports -- so the hub-resetting off -> partial transition happens
        # without set_duty_cycle ever seeing a zero. Prime here as well.
        if 0 < initial < 1:
            self._pass_through_full(initial * 100)

    def _pass_through_full(self, target_percentage):
        """Hold 100% for LIGHT_ON_VIA_FULL_SECONDS before settling at a partial
        level. Some towers' USB camera hub resets whenever the LED driver starts
        at a partial duty, but comes up and stays up when the light starts at
        full and steps down from there. No-op unless configured."""
        hold = config.LIGHT_ON_VIA_FULL_SECONDS
        if hold <= 0:
            return
        logging.info(f"Light starting at 100% for {hold}s before {target_percentage:g}%")
        self.led.value = 1
        time.sleep(hold)

    def on(self):
        """
        Turn on lights.
        """
        if self.led.value > 0:
            logging.info("Light already on, skipping")
            return

        logging.info("Turning light on")
        self.led.value = 1

    def off(self):
        """
        Turn off lights.
        """
        logging.info("Turning light off")
        self.led.value = 0

    def set_brightness(self, brightness_percentage):
        """
        Wrapper function around set_duty_cycle. Provides more intuitive function name.

        Args:
        - brightness_percentage (int): A value between 0 (off) and 100 (max brightness).
        """
        self.set_duty_cycle(brightness_percentage)

    def get_brightness(self):
        """
        Wrapper function around get_duty_cycle. Provides more intuitive function name.

        Returns:
        - float: The current duty cycle percentage.
        """
        return self.get_duty_cycle()

    def set_frequency(self, frequency):
        logging.info(f"Setting light frequency to {frequency}")
        self.gpio.set_frequency(frequency)

    def set_duty_cycle(self, duty_cycle_percentage):
        """
        Set the duty cycle percentage, i.e. brightness level.

        Args:
        - duty_cycle_percentage (int): A value between 0 (off) and 100 (full brightness).
        """
        if 0 <= duty_cycle_percentage <= 100:
            # gpiozero's PWMLED uses a 0-1 scale for duty cycle
            duty = duty_cycle_percentage / 100.0
            if 0 < duty < 1 and self.led.value == 0:
                self._pass_through_full(duty_cycle_percentage)
            logging.info(f"Setting light duty_cycle to {duty_cycle_percentage}%")
            self.led.value = duty
        else:
            raise ValueError("Speed must be between 0 and 100")

    def get_duty_cycle(self):
        """
        Get the current duty cycle percentage.

        Returns:
        - float: The current duty cycle percentage.
        """
        duty_cycle = self.led.value * 100
        logging.info(f"Light duty_cycle is {duty_cycle}%")
        return duty_cycle

    def close(self):
        self.led.close()


@pump_locked
def scheduled_brightness(light, target, generation):
    """Check ownership and write PWM atomically with cleaning transitions."""
    saved = state.load_state()
    if cleaning.is_active(saved) or saved.get(cleaning.GENERATION_KEY) != generation:
        return False
    light.set_brightness(target)
    return True


def ramp_to(light, target, minutes, scheduled=False):
    """Gradually move brightness from its current level to ``target`` over
    ``minutes`` (sunrise/sunset). ``target`` of 0 ends with the light off."""
    target = max(0, min(100, int(target)))
    generation = state.load_state().get(cleaning.GENERATION_KEY) if scheduled else None

    def apply(value):
        if scheduled:
            return scheduled_brightness(light, value, generation)
        light.set_brightness(value)
        return True

    start = light.get_brightness()
    total = max(0, int(minutes)) * 60
    if total <= 0:
        apply(target)
        return
    steps = max(1, min(int(total), 60))  # at most ~1 update/sec, capped at 60
    delay = total / steps
    for i in range(1, steps + 1):
        value = start + (target - start) * i / steps
        if not apply(int(round(value))):
            return
        if i < steps:
            time.sleep(delay)
    apply(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Control an IoT light.")
    parser.add_argument(
        "--scheduled", action="store_true", help="Skip while cleaning owns the schedule."
    )
    parser.add_argument("--on", action="store_true", help="Turn the light on.")
    parser.add_argument("--off", action="store_true", help="Turn the light off.")
    parser.add_argument(
        "--brightness", type=int, default=None, help="Set the brightness level (0-100)."
    )
    parser.add_argument(
        "--ramp-minutes",
        type=int,
        default=0,
        help="Gradually ramp to --brightness over this many minutes (sunrise/sunset).",
    )

    args = parser.parse_args()

    with file_lock(config.STATE_FILE + ".pump.lock"):
        if args.scheduled and cleaning.is_active():
            raise SystemExit(0)
        light = Light()  # pins/frequency from config

    if args.scheduled:
        target = 0 if args.off else args.brightness if args.brightness is not None else 100
        ramp_to(light, target, args.ramp_minutes, scheduled=True)
    elif args.ramp_minutes and args.brightness is not None:
        ramp_to(light, args.brightness, args.ramp_minutes)
    elif args.on:
        light.on()
        if args.brightness is not None:
            light.set_brightness(args.brightness)
    elif args.off:
        light.off()
    elif args.brightness is not None:
        light.on()
        light.set_brightness(args.brightness)
    else:
        logging.info("No action specified. Use --on, --off, or --brightness.")
