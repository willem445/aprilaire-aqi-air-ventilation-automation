"""
PurpleAir local sensor — concrete BaseSensor implementation.

Reads JSON data from a PurpleAir sensor running on the local network
(the sensor exposes an HTTP endpoint at /json?live=true).
"""
from __future__ import annotations

import json
import logging
import math
import time
from typing import Any, Dict, Optional

import requests

from webapp.config import PURPLEAIR_TEMP_OFFSET_F
from .base import BaseSensor, SensorReading

logger = logging.getLogger("vent_automation")


class PurpleAirSensor(BaseSensor):
    """
    Fetches real-time air quality, temperature, and humidity data from a
    locally-hosted PurpleAir sensor.

    Parameters
    ----------
    sensor_id:
        Unique string identifier (default ``"outdoor_purpleair"``).
    name:
        Human-readable display name.
    base_url:
        HTTP base URL of the PurpleAir sensor (default ``"http://192.168.4.4"``).
    timeout:
        HTTP request timeout in seconds.
    """

    def __init__(
        self,
        sensor_id: str = "outdoor_purpleair",
        name: str = "Outdoor PurpleAir",
        base_url: str = "http://192.168.4.4",
        timeout: int = 10,
    ) -> None:
        super().__init__(sensor_id=sensor_id, name=name, sensor_type="purpleair")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._raw_data: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # BaseSensor interface
    # ------------------------------------------------------------------

    def get_schema(self) -> Dict[str, str]:
        return {
            "pm25_aqi": "AQI",
            "pm25_aqi_b": "AQI (ch B)",
            "temperature_f": "°F",
            "humidity": "%",
            "dewpoint_f": "°F",
            "pressure": "hPa",
            "pm2_5_cf_1": "µg/m³",
            "pm2_5_atm": "µg/m³",
            "rssi": "dBm",
        }

    def read(self) -> SensorReading:
        try:
            url = f"{self.base_url}/json?live=true"
            response = requests.get(url, timeout=self.timeout)
            response.raise_for_status()
            self._raw_data = response.json()
        except requests.RequestException as exc:
            logger.error(f"PurpleAir: HTTP error — {exc}")
            if self._last_reading and self._last_reading.is_valid:
                # Return stale data flagged with metadata
                stale = SensorReading(
                    sensor_id=self.sensor_id,
                    sensor_name=self.name,
                    timestamp=self._last_reading.timestamp,
                    values=self._last_reading.values,
                    metadata={**self._last_reading.metadata, "stale": True},
                    is_valid=True,
                    error=None,
                )
                return stale
            return self._make_error_reading(f"PurpleAir: HTTP error — {exc}")
        except (json.JSONDecodeError, ValueError) as exc:
            logger.error(f"PurpleAir: JSON parse error — {exc}")
            return self._make_error_reading(f"PurpleAir: JSON parse error — {exc}")

        values: Dict[str, float] = {
            "pm25_aqi": float(self._raw_data.get("pm2.5_aqi", 0)),
            "pm25_aqi_b": float(self._raw_data.get("pm2.5_aqi_b", 0)),
            "temperature_f": round(float(self._raw_data.get("current_temp_f_680", self._raw_data.get("current_temp_f", 0))) + PURPLEAIR_TEMP_OFFSET_F, 1),
            "humidity": float(self._raw_data.get("current_humidity", 0)),
            "dewpoint_f": float(self._raw_data.get("current_dewpoint_f", 0)),
            "pressure": float(self._raw_data.get("pressure", 0)),
            "pm2_5_cf_1": float(self._raw_data.get("pm2_5_cf_1", 0)),
            "pm2_5_cf_1_b": float(self._raw_data.get("pm2_5_cf_1_b", 0)),
            "pm2_5_atm": float(self._raw_data.get("pm2_5_atm", 0)),
            "pm2_5_atm_b": float(self._raw_data.get("pm2_5_atm_b", 0)),
            "pm1_0_atm": float(self._raw_data.get("pm1_0_atm", 0)),
            "pm10_0_atm": float(self._raw_data.get("pm10_0_atm", 0)),
            "rssi": float(self._raw_data.get("rssi", 0)),
        }
        metadata: Dict[str, Any] = {
            "sensor_id_remote": self._raw_data.get("SensorId", ""),
            "device_id": self._raw_data.get("Id", 0),
            "version": self._raw_data.get("version", ""),
            "uptime": self._raw_data.get("uptime", 0),
            "place": self._raw_data.get("place", ""),
            "p25aqic": self._raw_data.get("p25aqic", ""),
        }
        return self._make_reading(values, metadata)

    # ------------------------------------------------------------------
    # Convenience accessor used by the state machine
    # ------------------------------------------------------------------

    def get_raw_data(self) -> Dict[str, Any]:
        return self._raw_data.copy()
