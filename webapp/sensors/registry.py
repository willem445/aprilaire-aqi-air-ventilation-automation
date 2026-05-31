"""
Thread-safe registry of active sensors.

Usage
-----
    registry = SensorRegistry.instance()
    registry.register(MyNewSensor("my-sensor", "My Sensor"))
    reading = registry.read("my-sensor")
    all_readings = registry.read_all()
    registry.unregister("my-sensor")
"""
from __future__ import annotations

import threading
from typing import Dict, Iterator, List, Optional

from .base import BaseSensor, SensorReading


class SensorRegistry:
    """
    Global singleton registry for all active sensors.

    Sensors can be added or removed at runtime, making it easy to extend
    the system with new hardware without restarting the service.
    """

    _instance: Optional["SensorRegistry"] = None
    _lock: threading.Lock = threading.Lock()

    def __init__(self) -> None:
        self._sensors: Dict[str, BaseSensor] = {}
        self._rw_lock = threading.RLock()

    # ------------------------------------------------------------------
    # Singleton access
    # ------------------------------------------------------------------

    @classmethod
    def instance(cls) -> "SensorRegistry":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    # ------------------------------------------------------------------
    # Mutation
    # ------------------------------------------------------------------

    def register(self, sensor: BaseSensor) -> None:
        """Add (or replace) a sensor in the registry."""
        with self._rw_lock:
            self._sensors[sensor.sensor_id] = sensor

    def unregister(self, sensor_id: str) -> bool:
        """Remove a sensor by ID.  Returns True if found and removed."""
        with self._rw_lock:
            if sensor_id in self._sensors:
                del self._sensors[sensor_id]
                return True
            return False

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def get(self, sensor_id: str) -> Optional[BaseSensor]:
        with self._rw_lock:
            return self._sensors.get(sensor_id)

    def list_sensors(self) -> List[BaseSensor]:
        with self._rw_lock:
            return list(self._sensors.values())

    def __iter__(self) -> Iterator[BaseSensor]:
        with self._rw_lock:
            yield from list(self._sensors.values())

    def __len__(self) -> int:
        with self._rw_lock:
            return len(self._sensors)

    # ------------------------------------------------------------------
    # Bulk reads
    # ------------------------------------------------------------------

    def read(self, sensor_id: str) -> Optional[SensorReading]:
        """Read a single sensor.  Returns None if not found."""
        with self._rw_lock:
            sensor = self._sensors.get(sensor_id)
        return sensor.read() if sensor else None

    def read_all(self) -> Dict[str, SensorReading]:
        """Read every registered sensor and return a mapping of id -> reading."""
        with self._rw_lock:
            sensors = list(self._sensors.values())
        return {s.sensor_id: s.read() for s in sensors}
