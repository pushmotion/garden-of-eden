import os
import sys
import unittest
from unittest.mock import patch

# Add the root directory to the Python path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.sensors.light.light import Light


class TestLight(unittest.TestCase):
    @patch("app.sensors.light.light.PWMLED")
    @patch("app.sensors.light.light.PiGPIOFactory")
    @patch("app.sensors.light.light.pigpio.pi")
    def setUp(self, MockPi, MockFactory, MockPWMLED):
        self.mock_led = MockPWMLED.return_value
        self.mock_led.value = 0
        self.mock_pi = MockPi.return_value
        self.light = Light(18)

    def test_turn_on_from_0(self):
        self.mock_led.value = 0
        self.light.on()
        self.assertEqual(self.mock_led.value, 1)
        self.assertLogs("Turning light on")

    def test_turn_on_from_nonzero(self):
        self.mock_led.value = 0.5
        self.light.on()
        self.assertEqual(self.mock_led.value, 0.5)
        self.assertLogs("Light already on, skipping")

    def test_off(self):
        self.mock_led.value = 1
        self.light.off()
        self.assertEqual(self.mock_led.value, 0)
        self.assertLogs("Turning light off")

    def test_set_brightness_valid(self):
        valid_brightness = 70
        self.light.set_brightness(valid_brightness)
        self.assertEqual(self.mock_led.value * 100, valid_brightness)

    @patch("app.sensors.light.light.time.sleep")
    def test_off_to_partial_passes_through_full_when_configured(self, mock_sleep):
        self.mock_led.value = 0
        with patch("app.sensors.light.light.config.LIGHT_ON_VIA_FULL_SECONDS", 5):
            self.light.set_brightness(65)
        mock_sleep.assert_called_once_with(5)
        self.assertEqual(self.mock_led.value, 0.65)

    @patch("app.sensors.light.light.time.sleep")
    def test_partial_to_partial_skips_the_full_hold(self, mock_sleep):
        self.mock_led.value = 0.8
        with patch("app.sensors.light.light.config.LIGHT_ON_VIA_FULL_SECONDS", 5):
            self.light.set_brightness(65)
        mock_sleep.assert_not_called()
        self.assertEqual(self.mock_led.value, 0.65)

    @patch("app.sensors.light.light.time.sleep")
    def test_full_hold_off_by_default(self, mock_sleep):
        self.mock_led.value = 0
        with patch("app.sensors.light.light.config.LIGHT_ON_VIA_FULL_SECONDS", 0):
            self.light.set_brightness(65)
        mock_sleep.assert_not_called()

    @patch("app.sensors.light.light.time.sleep")
    def test_full_hold_skipped_for_off_and_full(self, mock_sleep):
        with patch("app.sensors.light.light.config.LIGHT_ON_VIA_FULL_SECONDS", 5):
            self.mock_led.value = 0
            self.light.set_brightness(100)
            self.light.set_brightness(0)
        mock_sleep.assert_not_called()

    @patch("app.sensors.light.light.time.sleep")
    @patch("app.sensors.light.light.hardware.current_duty_fraction", return_value=0.65)
    @patch("app.sensors.light.light.PWMLED")
    @patch("app.sensors.light.light.PiGPIOFactory")
    @patch("app.sensors.light.light.pigpio.pi")
    def test_construction_primes_when_pin_already_partial(self, *mocks):
        mock_sleep = mocks[-1]
        mock_led = mocks[2].return_value
        with patch("app.sensors.light.light.config.LIGHT_ON_VIA_FULL_SECONDS", 5):
            Light(18)
        mock_sleep.assert_called_once_with(5)
        self.assertEqual(mock_led.value, 1)

    @patch("app.sensors.light.light.time.sleep")
    @patch("app.sensors.light.light.hardware.current_duty_fraction", return_value=0)
    @patch("app.sensors.light.light.PWMLED")
    @patch("app.sensors.light.light.PiGPIOFactory")
    @patch("app.sensors.light.light.pigpio.pi")
    def test_construction_does_not_prime_when_pin_off(self, *mocks):
        with patch("app.sensors.light.light.config.LIGHT_ON_VIA_FULL_SECONDS", 5):
            Light(18)
        mocks[-1].assert_not_called()

    def test_set_brightness_invalid(self):
        with self.assertRaises(ValueError):
            self.light.set_brightness(110)

    def test_set_frequency(self):
        freq = 10000  # 10kHz
        self.light.set_frequency(freq)
        self.mock_pi.set_PWM_frequency.assert_called_with(18, freq)

    def test_close(self):
        self.light.close()
        self.mock_led.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
