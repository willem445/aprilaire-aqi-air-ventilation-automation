"""
Abstract base class for all sensors.

Every sensor implementation must subclass BaseSensor and implement:
  - read() -> SensorReading
  - get_schema() -> dict[str, str]   (field_name -> display unit)
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional


@dataclass
class SensorReading:
    """A single snapshot of sensor values."""

    sensor_id: str
    sensor_name: str
    timestamp: datetime
    # Arbitrary numeric values keyed by field name, e.g. {"temperature_f": 72.3}
    values: Dict[str, float]
    # Extra non-numeric metadata (units, labels, …)
    metadata: Dict[str, Any] = field(default_factory=dict)
    is_valid: bool = True
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sensor_id": self.sensor_id,
            "sensor_name": self.sensor_name,
            "timestamp": self.timestamp.isoformat(),
            "values": self.values,
            "metadata": self.metadata,
            "is_valid": self.is_valid,
            "error": self.error,
        }


class BaseSensor(ABC):
    """
    Abstract base sensor.

    Subclass this to add a new sensor to the registry.  The only contract
    is:
      1. Call super().__init__(sensor_id, name) in your constructor.
      2. Implement read() — it must always return a SensorReading, even on
         failure (set is_valid=False and populate error).
      3. Implement get_schema() — maps field names to human-readable units
         so the dashboard can display labels without hard-coding them.
    """

    def __init__(self, sensor_id: str, name: str, sensor_type: str = "generic"):
        self.sensor_id: str = sensor_id
        self.name: str = name
        self.sensor_type: str = sensor_type
        self._last_reading: Optional[SensorReading] = None

    # ------------------------------------------------------------------
    # Abstract interface
    # ------------------------------------------------------------------

    @abstractmethod
    def read(self) -> SensorReading:
        """Read sensor and return a SensorReading (valid or not)."""

    @abstractmethod
    def get_schema(self) -> Dict[str, str]:
        """
        Return {field_name: unit_label} for every value this sensor produces.
        Example: {"temperature_f": "°F", "humidity": "%"}
        """

    # ------------------------------------------------------------------
    # Helpers available to all subclasses
    # ------------------------------------------------------------------

    @property
    def last_reading(self) -> Optional[SensorReading]:
        return self._last_reading

    @property
    def is_data_available(self) -> bool:
        return self._last_reading is not None and self._last_reading.is_valid

    def _make_reading(
        self,
        values: Dict[str, float],
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SensorReading:
        reading = SensorReading(
            sensor_id=self.sensor_id,
            sensor_name=self.name,
            timestamp=datetime.now(),
            values=values,
            metadata=metadata or {},
            is_valid=True,
        )
        self._last_reading = reading
        return reading

    def _make_error_reading(self, error: str) -> SensorReading:
        reading = SensorReading(
            sensor_id=self.sensor_id,
            sensor_name=self.name,
            timestamp=datetime.now(),
            values={},
            is_valid=False,
            error=error,
        )
        self._last_reading = reading
        return reading

    def to_dict(self) -> Dict[str, Any]:
        """Serialise sensor metadata for the /api/sensors endpoint."""
        return {
            "sensor_id": self.sensor_id,
            "name": self.name,
            "sensor_type": self.sensor_type,
            "schema": self.get_schema(),
            "last_reading": (
                self._last_reading.to_dict() if self._last_reading else None
            ),
        }

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} id={self.sensor_id!r} name={self.name!r}>"
