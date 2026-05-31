"""
Sensor API routes.

GET  /api/sensors                    — list all registered sensors
GET  /api/sensors/{sensor_id}        — current reading for one sensor
GET  /api/sensors/{sensor_id}/history — time-series history from DB
POST /api/sensors/register           — dynamically register a generic HTTP-JSON sensor
DELETE /api/sensors/{sensor_id}      — unregister a sensor
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, HttpUrl
from sqlalchemy.orm import Session

from webapp.config import DASHBOARD_HISTORY_LIMIT
from webapp.database import SensorReadingRecord, get_db
from webapp.sensors.registry import SensorRegistry

router = APIRouter(prefix="/api/sensors", tags=["sensors"])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class RegisterSensorRequest(BaseModel):
    sensor_id: str
    name: str
    base_url: str
    sensor_type: str = "purpleair"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("", response_model=List[Dict[str, Any]])
def list_sensors():
    """Return metadata for every registered sensor."""
    registry = SensorRegistry.instance()
    return [s.to_dict() for s in registry]


@router.get("/{sensor_id}", response_model=Dict[str, Any])
def get_sensor(sensor_id: str):
    """Return the latest reading for *sensor_id* (triggers a live read)."""
    registry = SensorRegistry.instance()
    reading = registry.read(sensor_id)
    if reading is None:
        raise HTTPException(status_code=404, detail=f"Sensor '{sensor_id}' not found")
    return reading.to_dict()


@router.get("/{sensor_id}/history", response_model=List[Dict[str, Any]])
def get_sensor_history(
    sensor_id: str,
    field: Optional[str] = Query(None, description="Filter by field name"),
    hours: int = Query(24, ge=1, le=168, description="Look-back window in hours"),
    db: Session = Depends(get_db),
):
    """
    Return historical readings for *sensor_id* from the database.

    Results are grouped into rows, each containing a timestamp and all
    field values recorded at that timestamp.
    """
    since = datetime.utcnow() - timedelta(hours=hours)
    q = (
        db.query(SensorReadingRecord)
        .filter(
            SensorReadingRecord.sensor_id == sensor_id,
            SensorReadingRecord.timestamp >= since,
        )
        .order_by(SensorReadingRecord.timestamp)
        .limit(DASHBOARD_HISTORY_LIMIT)
    )
    if field:
        q = q.filter(SensorReadingRecord.field_name == field)

    rows = q.all()

    # Pivot into [{timestamp, field1: v1, field2: v2, …}, …]
    pivoted: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        key = row.timestamp.isoformat()
        if key not in pivoted:
            pivoted[key] = {"timestamp": key, "sensor_id": sensor_id}
        pivoted[key][row.field_name] = row.value

    return list(pivoted.values())


@router.post("/register", status_code=201, response_model=Dict[str, Any])
def register_sensor(body: RegisterSensorRequest):
    """
    Dynamically register a new HTTP-JSON sensor (PurpleAir-compatible endpoint).
    """
    from webapp.sensors.purpleair_sensor import PurpleAirSensor  # noqa: PLC0415

    registry = SensorRegistry.instance()
    if registry.get(body.sensor_id):
        raise HTTPException(
            status_code=409,
            detail=f"Sensor '{body.sensor_id}' is already registered",
        )

    sensor = PurpleAirSensor(
        sensor_id=body.sensor_id,
        name=body.name,
        base_url=body.base_url,
    )
    registry.register(sensor)
    return sensor.to_dict()


@router.delete("/{sensor_id}", status_code=204)
def unregister_sensor(sensor_id: str):
    """Remove a sensor from the registry (does not delete its history)."""
    registry = SensorRegistry.instance()
    # Prevent removing the two built-in sensors
    if sensor_id in ("outdoor_purpleair", "indoor_dht11"):
        raise HTTPException(
            status_code=400, detail="Built-in sensors cannot be unregistered"
        )
    if not registry.unregister(sensor_id):
        raise HTTPException(status_code=404, detail=f"Sensor '{sensor_id}' not found")
