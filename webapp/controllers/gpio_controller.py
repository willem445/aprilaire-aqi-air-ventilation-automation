"""
GPIO controller — thin wrapper around RPi.GPIO with graceful fallback
for development on non-Raspberry Pi hardware.
"""
from __future__ import annotations

import logging
from typing import Dict

logger = logging.getLogger("vent_automation")

# Optional hardware import
try:
    import RPi.GPIO as GPIO  # type: ignore

    _HW_AVAILABLE = True
except ImportError:
    _HW_AVAILABLE = False
    logger.warning(
        "RPi.GPIO not available — GPIOController running in SIMULATION mode"
    )


class GPIOController:
    """
    Manages Raspberry Pi GPIO output pins.

    When ``RPi.GPIO`` is not installed (development machine) the controller
    silently simulates state changes without touching real hardware.
    """

    def __init__(self) -> None:
        self._pin_states: Dict[int, int] = {}  # pin -> 0 or 1
        if _HW_AVAILABLE:
            GPIO.setwarnings(False)
            GPIO.setmode(GPIO.BCM)
            logger.info("GPIOController: Initialised (hardware mode)")
        else:
            logger.info("GPIOController: Initialised (simulation mode)")

    # ------------------------------------------------------------------
    # Pin setup
    # ------------------------------------------------------------------

    def setup_output(self, pin: int) -> None:
        """Configure *pin* as a digital output initialised LOW."""
        self._pin_states[pin] = 0
        if _HW_AVAILABLE:
            GPIO.setup(pin, GPIO.OUT)
            GPIO.output(pin, GPIO.LOW)
        logger.info(f"GPIO {pin}: configured as output (LOW)")

    def setup_input(self, pin: int) -> None:
        """Configure *pin* as a digital input."""
        if _HW_AVAILABLE:
            GPIO.setup(pin, GPIO.IN)
            self._pin_states[pin] = GPIO.input(pin)
        else:
            self._pin_states[pin] = 0
        logger.info(f"GPIO {pin}: configured as input")

    # ------------------------------------------------------------------
    # Output control
    # ------------------------------------------------------------------

    def turn_on(self, pin: int) -> None:
        """Drive *pin* HIGH."""
        if _HW_AVAILABLE:
            GPIO.output(pin, GPIO.HIGH)
        self._pin_states[pin] = 1
        logger.info(f"GPIO {pin}: ON")

    def turn_off(self, pin: int) -> None:
        """Drive *pin* LOW."""
        if _HW_AVAILABLE:
            GPIO.output(pin, GPIO.LOW)
        self._pin_states[pin] = 0
        logger.info(f"GPIO {pin}: OFF")

    def toggle(self, pin: int) -> int:
        """Toggle *pin* and return new state (0 or 1)."""
        new_state = 1 - self._pin_states.get(pin, 0)
        if new_state:
            self.turn_on(pin)
        else:
            self.turn_off(pin)
        return new_state

    def read_pin(self, pin: int) -> int:
        """Return current state of *pin* (0 or 1)."""
        if _HW_AVAILABLE and pin in self._pin_states:
            try:
                state = GPIO.input(pin)
                self._pin_states[pin] = state
                return state
            except Exception:  # noqa: BLE001
                pass
        return self._pin_states.get(pin, 0)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def cleanup(self) -> None:
        """Release all GPIO resources."""
        if _HW_AVAILABLE:
            GPIO.cleanup()
        self._pin_states.clear()
        logger.info("GPIOController: cleanup complete")
