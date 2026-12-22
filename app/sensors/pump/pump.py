import argparse
import os
import sys

import pigpio
from gpiozero import PWMLED
from gpiozero.pins.pigpio import PiGPIOFactory

# Run directly (`python app/sensors/pump/pump.py --off`) only this file's
# directory is on sys.path, so `import config` fails. Same fix as humidity.py.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))
import config
from app.lib import hardware


class GPIOController:
    def __init__(self, pin, pin_factory=None):
        self.pin = pin
        self.pin_factory = pin_factory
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


class Pump:
    def __init__(self, pin=config.PUMP_PIN, frequency=config.PUMP_FREQUENCY, pin_factory=None):
        # pigpiod is running on port 8888
        # Note: for docker: PiGPIOFactory(host='pigpiod', port=8888)
        self.pin = pin
        self.pin_factory = pin_factory if pin_factory else PiGPIOFactory()
        # See Light.__init__: read the live duty cycle before constructing PWMLED
        # so instantiating this driver cannot cut a scheduled pump run short.
        self.gpio = GPIOController(pin, self.pin_factory)
        initial = (
            0
            if config.PUMP_MAINTENANCE
            else hardware.current_duty_fraction(getattr(self.gpio, "pi", None), pin)
        )
        self.pump = PWMLED(self.pin, pin_factory=self.pin_factory, initial_value=initial)
        self.set_frequency(frequency)

    def on(self):
        """
        Turn pump on. Default to 30 percent duty.
        """
        print("Turning pump on")
        if config.PUMP_MAINTENANCE:
            self.pump.value = 0
            raise RuntimeError("Pump disabled for maintenance")
        self.pump.value = 1

    def off(self):
        """
        Turn pump off.
        """
        print("Turning pump off")
        self.pump.value = 0

    def set_speed(self, speed_percentage):
        """
        Wrapper function around set_duty_cycle. Provides more intuitive function name.

        Args:
        - speed_percentage (int): A value between 0 (stopped) and 100 (max speed).
        """
        self.set_duty_cycle(speed_percentage)

    def get_speed(self):
        """
        Wrapper function around get_duty_cycle. Provides more intuitive function name.

        Returns:
        - float: The current duty cycle percentage.
        """
        return self.get_duty_cycle()

    def set_frequency(self, frequency):
        """
        Change driving frequency.
        """
        print(f"Setting pump frequency to {frequency}")
        self.gpio.set_frequency(frequency)

    def set_duty_cycle(self, duty_cycle_percentage):
        """
        Adjust the speed of the pump.

        Args:
        - duty_cycle_percentage (int): A value between 0 (off) and 100 (full brightness).
        """
        if 0 <= duty_cycle_percentage <= 100:
            if config.PUMP_MAINTENANCE and duty_cycle_percentage > 0:
                self.pump.value = 0
                raise RuntimeError("Pump disabled for maintenance")
            # gpiozero's PWMLED uses a 0-1 scale for duty cycle
            duty = duty_cycle_percentage / 100.0
            print(f"Setting pump duty_cycle to {duty_cycle_percentage}%")
            self.pump.value = duty
        else:
            raise ValueError("Speed must be between 0 and 1")

    def get_duty_cycle(self):
        """
        Get the current duty cycle percentage.

        Returns:
        - float: The current duty cycle percentage.
        """
        duty_cycle_percentage = self.pump.value * 100
        print(f"Pump duty_cycle is {duty_cycle_percentage}%")
        return duty_cycle_percentage

    def close(self):
        self.pump.close()
        if getattr(self.gpio, "pi", None):
            self.gpio.pi.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Control a pump.")
    parser.add_argument("--on", action="store_true", help="Turn the pump on.")
    parser.add_argument("--off", action="store_true", help="Turn the pump off.")
    parser.add_argument(
        "--stop-cleaning", action="store_true", help="Also end cleaning ownership on OFF."
    )
    parser.add_argument(
        "--override-low-water-level",
        action="store_true",
        help="Explicitly bypass the ordinary water guard.",
    )
    parser.add_argument("--speed", type=int, default=None, help="Set the pump speed (0-100).")
    parser.add_argument(
        "--factory-host", type=str, default=None, help="GPIO factory host for remote access."
    )
    parser.add_argument(
        "--factory-port", type=int, default=None, help="GPIO factory port for remote access."
    )

    args = parser.parse_args()

    pin_factory = None
    if args.factory_host and args.factory_port:
        pin_factory = PiGPIOFactory(host=args.factory_host, port=args.factory_port)

    from app.lib import cleaning as cleaning_lib
    from app.lib.locking import file_lock
    from app.lib.water_guard import pump_allowed

    def guard_allows():
        """The dry-run verdict, failing open the way ``water_guard.main`` does.

        ``bin/water.sh`` has already consulted the guard through a catch-all that
        allows the run on any exception. This second look must not be stricter
        than the first: a corrupt state file or a PermissionError here was the
        one path that could still refuse to water.
        """
        try:
            return pump_allowed()[0]
        except Exception as exc:  # noqa: BLE001 - deliberately broad, see above
            print(f"water guard failed ({exc!r}); allowing the run", file=sys.stderr)
            return True

    # "Off" is always allowed and never guarded, however it is spelled.
    wants_off = args.off or args.speed == 0

    with file_lock(config.STATE_FILE + ".pump.lock"):
        pump = Pump(pin_factory=pin_factory)  # pins/frequency from config
        if wants_off:
            if args.stop_cleaning:
                from app.lib import state
                from app.lib.light_schedule import restore

                was_cleaning = bool(state.load_state().get(cleaning_lib.UNTIL_KEY))
                try:
                    pump.off()
                    state.save_state(pump_on=False)
                finally:
                    cleaning_lib.clear()
                    if was_cleaning:
                        restore()
            elif not cleaning_lib.is_active():
                pump.off()
        elif args.on or args.speed is not None:
            if cleaning_lib.is_active():
                print("Cleaning owns the pump; ordinary command skipped")
            elif not args.override_low_water_level and not guard_allows():
                raise SystemExit("Pump refused: water below cutoff")
            else:
                if args.speed is not None:
                    pump.set_speed(args.speed)
                else:
                    pump.on()
        else:
            print("No action specified. Use --on, --off, or --speed.")
