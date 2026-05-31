"""
Dashboard data API routes.

GET /api/dashboard/summary      — latest system snapshot (sensors + states)
GET /api/dashboard/events       — recent cycle events (for timeline plot)
GET /api/dashboard/history      — multi-sensor time-series for chart rendering
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from webapp.config import DASHBOARD_HISTORY_LIMIT
from webapp.database import CycleEvent, SensorReadingRecord, SystemState, get_db
from webapp.sensors.registry import SensorRegistry

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("/summary", response_model=Dict[str, Any])
def get_summary(db: Session = Depends(get_db)):
    """
    Return the latest system state plus one live reading per registered sensor.
    This is polled every few seconds by the dashboard.
    """
    registry = SensorRegistry.instance()
    state_row = db.query(SystemState).first()

    sensors_data = {}
    for sensor in registry:
        reading = sensor.last_reading
        sensors_data[sensor.sensor_id] = {
            "name": sensor.name,
            "sensor_type": sensor.sensor_type,
            "schema": sensor.get_schema(),
            "reading": reading.to_dict() if reading else None,
        }

    system = {}
    if state_row:
        system = {
            "timestamp": state_row.timestamp.isoformat() if state_row.timestamp else None,
            "vent_state": state_row.vent_state,
            "dehum_state": state_row.dehum_state,
            "automation_mode": state_row.automation_mode,
            "vent_override": state_row.vent_override,
            "dehum_override": state_row.dehum_override,
            "avg_aqi": state_row.avg_aqi,
            "avg_outdoor_temp_f": state_row.avg_outdoor_temp_f,
            "avg_outdoor_humidity": state_row.avg_outdoor_humidity,
            "indoor_temp_f": state_row.indoor_temp_f,
            "indoor_humidity": state_row.indoor_humidity,
        }

    return {"sensors": sensors_data, "system": system}


@router.get("/events", response_model=List[Dict[str, Any]])
def get_events(
    hours: int = Query(24, ge=1, le=168),
    db: Session = Depends(get_db),
):
    """
    Return recent vent/dehum cycle events for timeline plotting.
    Events are returned newest-first.
    """
    since = datetime.utcnow() - timedelta(hours=hours)
    rows = (
        db.query(CycleEvent)
        .filter(CycleEvent.timestamp >= since)
        .order_by(CycleEvent.timestamp.desc())
        .limit(1000)
        .all()
    )
    return [
        {
            "id": r.id,
            "timestamp": r.timestamp.isoformat(),
            "event_type": r.event_type,
            "reason": r.reason,
            "is_override": r.is_override,
        }
        for r in rows
    ]


@router.get("/history", response_model=Dict[str, Any])
def get_history(
    hours: int = Query(24, ge=1, le=168),
    db: Session = Depends(get_db),
):
    """
    Return time-series sensor data suitable for Plotly charting.

    Response shape:
    {
      "outdoor_purpleair": {
        "timestamps": [...],
        "pm25_aqi": [...],
        "temperature_f": [...],
        ...
      },
      "indoor_dht11": { ... },
      ...
    }
    """
    since = datetime.utcnow() - timedelta(hours=hours)
    rows = (
        db.query(SensorReadingRecord)
        .filter(SensorReadingRecord.timestamp >= since)
        .order_by(SensorReadingRecord.timestamp)
        .limit(DASHBOARD_HISTORY_LIMIT)
        .all()
    )

    # Pivot into per-sensor, per-field arrays
    data: Dict[str, Dict[str, list]] = {}
    for row in rows:
        sid = row.sensor_id
        if sid not in data:
            data[sid] = {"timestamps": []}
        ts_str = row.timestamp.isoformat()
        if (
            not data[sid]["timestamps"]
            or data[sid]["timestamps"][-1] != ts_str
        ):
            data[sid]["timestamps"].append(ts_str)
        if row.field_name not in data[sid]:
            data[sid][row.field_name] = []
        data[sid][row.field_name].append(row.value)

    return data
