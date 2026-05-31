"""
DHT11 temperature / humidity sensor — concrete BaseSensor implementation.

Falls back gracefully when RPi.GPIO / dht11 packages are not available
(e.g. during development on a non-Pi machine).
"""
from __future__ import annotations

import logging
import time
from typing import Dict

from .base import BaseSensor, SensorReading

logger = logging.getLogger("vent_automation")

# Optional hardware imports — allow dev/testing on non-Pi hardware
try:
    import dht11 as _dht11_lib  # type: ignore

    _HW_AVAILABLE = True
except ImportError:  # pragma: no cover
    _HW_AVAILABLE = False
    logger.warning("DHT11: dht11 package not available — sensor will return mock data")


class DHT11Sensor(BaseSensor):
    """
    Reads temperature and humidity from a DHT11 sensor via GPIO.

    Parameters
    ----------
    sensor_id:
        Unique string identifier used in the registry and API.
    name:
        Human-readable display name.
    gpio_pin:
        BCM GPIO pin number the DATA line is connected to (default 4).
    """

    def __init__(
        self,
        sensor_id: str = "indoor_dht11",
        name: str = "Indoor DHT11",
        gpio_pin: int = 4,
    ) -> None:
        super().__init__(sensor_id=sensor_id, name=name, sensor_type="dht11")
        self.gpio_pin = gpio_pin
        self._read_interval = 2.0  # DHT11 minimum safe re-read interval (s)
        self._last_read_time: float = 0.0

        if _HW_AVAILABLE:
            self._dht11_instance = _dht11_lib.DHT11(pin=self.gpio_pin)
            logger.info(f"DHT11: Initialised on GPIO pin {self.gpio_pin}")
        else:
            self._dht11_instance = None

    # ------------------------------------------------------------------
    # BaseSensor interface
    # ------------------------------------------------------------------

    def get_schema(self) -> Dict[str, str]:
        return {
            "temperature_f": "°F",
            "temperature_c": "°C",
            "humidity": "%",
        }

    def read(self) -> SensorReading:
        now = time.time()
        # Respect the DHT11 minimum inter-read interval
        if (now - self._last_read_time) < self._read_interval:
            if self._last_reading is not None:
                return self._last_reading
            # Not enough time has passed and we have no prior reading yet
            return self._make_error_reading(
                "DHT11: Too soon since last read — no prior data available"
            )

        if not _HW_AVAILABLE or self._dht11_instance is None:
            return self._make_mock_reading()

        for attempt in range(3):
            try:
                result = self._dht11_instance.read()
                if result.is_valid():
                    temp_c: float = result.temperature
                    humidity: float = result.humidity
                    if 0 <= humidity <= 100 and -40 <= temp_c <= 80:
                        self._last_read_time = now
                        return self._make_reading(
                            {
                                "temperature_c": round(temp_c, 1),
                                "temperature_f": round(temp_c * 9.0 / 5.0 + 32.0, 1),
                                "humidity": round(humidity, 1),
                            }
                        )
                    logger.warning(
                        f"DHT11: Out-of-range values — temp={temp_c}°C humidity={humidity}%"
                    )
                else:
                    logger.warning(f"DHT11: Read error code {result.error_code}")
            except Exception as exc:  # noqa: BLE001
                logger.error(f"DHT11: Exception during read: {exc}")

            if attempt < 2:
                time.sleep(0.5)

        self._last_read_time = now
        return self._make_error_reading("DHT11: Failed to get valid reading after 3 attempts")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_mock_reading(self) -> SensorReading:
        """Return synthetic data when hardware is unavailable."""
        import math  # noqa: PLC0415

        t = time.time()
        temp_c = 22.0 + 2.0 * math.sin(t / 600)
        humidity = 45.0 + 5.0 * math.cos(t / 900)
        return self._make_reading(
            {
                "temperature_c": round(temp_c, 1),
                "temperature_f": round(temp_c * 9.0 / 5.0 + 32.0, 1),
                "humidity": round(humidity, 1),
            },
            metadata={"mock": True},
        )
