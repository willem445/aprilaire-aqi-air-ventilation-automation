"""
Vent and dehumidifier controller — drives two GPIO output pins.
"""
from __future__ import annotations

import logging

from .gpio_controller import GPIOController

logger = logging.getLogger("vent_automation")


class VentDehumController:
    """
    High-level controller for the fresh-air vent relay and dehumidifier relay.

    Parameters
    ----------
    gpio:
        Shared GPIOController instance.
    vent_pin:
        BCM GPIO pin number for the vent relay (default 5).
    dehum_pin:
        BCM GPIO pin number for the dehumidifier relay (default 22).
    """

    def __init__(
        self,
        gpio: GPIOController,
        vent_pin: int = 5,
        dehum_pin: int = 22,
    ) -> None:
        self.gpio = gpio
        self.vent_pin = vent_pin
        self.dehum_pin = dehum_pin

        self.gpio.setup_output(self.vent_pin)
        self.gpio.setup_output(self.dehum_pin)

    # ------------------------------------------------------------------
    # Vent
    # ------------------------------------------------------------------

    def activate_vent(self) -> None:
        logger.info("Vent: OPEN")
        self.gpio.turn_on(self.vent_pin)

    def deactivate_vent(self) -> None:
        logger.info("Vent: CLOSED")
        self.gpio.turn_off(self.vent_pin)

    def get_vent_state(self) -> bool:
        return bool(self.gpio.read_pin(self.vent_pin))

    # ------------------------------------------------------------------
    # Dehumidifier
    # ------------------------------------------------------------------

    def activate_dehumidifier(self) -> None:
        logger.info("Dehumidifier: ON")
        self.gpio.turn_on(self.dehum_pin)

    def deactivate_dehumidifier(self) -> None:
        logger.info("Dehumidifier: OFF")
        self.gpio.turn_off(self.dehum_pin)

    def get_dehumidifier_state(self) -> bool:
        return bool(self.gpio.read_pin(self.dehum_pin))
