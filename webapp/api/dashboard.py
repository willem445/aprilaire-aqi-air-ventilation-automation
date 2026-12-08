"""
Dashboard data API routes.

GET /api/dashboard/summary — live in-memory system snapshot + sensor readings (< 2 ms)
GET /api/dashboard/events  — cycle events with UTC ISO timestamps + initial states
GET /api/dashboard/history — time-bucketed, full-window multi-sensor time-series
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from webapp.database import CycleEvent, get_db
from webapp.sensors.registry import SensorRegistry

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

CHART_FIELDS = ("pm25_aqi", "pm25_aqi_b", "pm2_5_atm", "temperature_f", "humidity")


def _to_utc_z(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.isoformat() + "Z"
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _bucket_seconds(hours: int) -> int:
    if hours <= 6:
        return 120   # 2-minute buckets (~180 pts)
    if hours <= 24:
        return 300   # 5-minute buckets (~288 pts)
    if hours <= 48:
        return 600   # 10-minute buckets (~288 pts)
    return 1800      # 30-minute buckets (~336 pts for 7d)


@router.get("/summary", response_model=Dict[str, Any])
def get_summary(request: Request):
    """Return live in-memory hardware state and latest sensor readings."""
    registry = SensorRegistry.instance()
    svc = getattr(request.app.state, "automation_service", None)

    sensors_data = {}
    for sensor in registry:
        reading = sensor.last_reading
        sensors_data[sensor.sensor_id] = {
            "name": sensor.name,
            "sensor_type": sensor.sensor_type,
            "schema": sensor.get_schema(),
            "reading": reading.to_dict() if reading else None,
        }

    system = svc.get_live_system_state() if svc else {}
    return {"sensors": sensors_data, "system": system}


@router.get("/events", response_model=Dict[str, Any])
def get_events(
    request: Request,
    hours: int = Query(24, ge=1, le=168),
    db: Session = Depends(get_db),
):
    """
    Return vent/dehum cycle events for the requested window, plus the
    initial state at the start of the window so timeline plots never show
    false OFF bars when a device was already running.
    """
    now_utc = datetime.utcnow()
    since = now_utc - timedelta(hours=hours)

    rows = (
        db.query(CycleEvent)
        .filter(CycleEvent.timestamp >= since)
        .order_by(CycleEvent.timestamp.asc())
        .limit(2000)
        .all()
    )

    def _prior_state(prefix: str, fallback: bool) -> bool:
        prev = (
            db.query(CycleEvent)
            .filter(
                CycleEvent.timestamp < since,
                CycleEvent.event_type.like(f"{prefix}_%"),
            )
            .order_by(CycleEvent.timestamp.desc())
            .first()
        )
        if prev is not None:
            return prev.event_type.endswith("_on")
        return fallback

    svc = getattr(request.app.state, "automation_service", None)
    live = svc.get_live_system_state() if svc else {}

    # If no events occurred before `since`, infer from the first in-window event (opposite),
    # or fall back to the live state if there are no events in the window at all.
    vent_in_win = [r for r in rows if r.event_type.startswith("vent_")]
    dehum_in_win = [r for r in rows if r.event_type.startswith("dehum_")]

    vent_fallback = (
        (not vent_in_win[0].event_type.endswith("_on"))
        if vent_in_win
        else bool(live.get("vent_state", False))
    )
    dehum_fallback = (
        (not dehum_in_win[0].event_type.endswith("_on"))
        if dehum_in_win
        else bool(live.get("dehum_state", False))
    )

    return {
        "window": {
            "start": _to_utc_z(since),
            "end": _to_utc_z(now_utc),
        },
        "initial_vent_state": _prior_state("vent", vent_fallback),
        "initial_dehum_state": _prior_state("dehum", dehum_fallback),
        "events": [
            {
                "id": r.id,
                "timestamp": _to_utc_z(r.timestamp),
                "event_type": r.event_type,
                "reason": r.reason,
                "is_override": r.is_override,
            }
            for r in rows
        ],
    }


@router.get("/history", response_model=Dict[str, Any])
def get_history(
    hours: int = Query(24, ge=1, le=168),
    db: Session = Depends(get_db),
):
    """
    Return time-bucketed, full-window sensor history with aligned (t, v) arrays
    per (sensor_id, field_name) and explicit UTC ISO-8601 timestamps.
    """
    now_utc = datetime.utcnow()
    since = now_utc - timedelta(hours=hours)
    bucket = _bucket_seconds(hours)

    sql = text(
        """
        SELECT
            sensor_id,
            field_name,
            CAST(strftime('%s', timestamp) / :bucket AS INTEGER) * :bucket AS bucket_ts,
            ROUND(AVG(value), 2) AS avg_val
        FROM sensor_readings
        WHERE timestamp >= :since
          AND field_name IN ('pm25_aqi', 'pm25_aqi_b', 'pm2_5_atm', 'temperature_f', 'humidity')
        GROUP BY sensor_id, field_name, bucket_ts
        ORDER BY bucket_ts ASC
        """
    )

    rows = db.execute(
        sql,
        {"bucket": bucket, "since": since.strftime("%Y-%m-%d %H:%M:%S")},
    ).fetchall()

    registry = SensorRegistry.instance()
    reg_meta = {
        s.sensor_id: {"name": s.name, "sensor_type": s.sensor_type}
        for s in registry
    }

    series: Dict[str, Dict[str, Any]] = {}
    for sensor_id, field_name, bucket_ts, avg_val in rows:
        if bucket_ts is None or avg_val is None:
            continue
        if sensor_id not in series:
            meta = reg_meta.get(sensor_id, {"name": sensor_id, "sensor_type": "unknown"})
            series[sensor_id] = {
                "name": meta["name"],
                "sensor_type": meta["sensor_type"],
                "fields": {},
            }
        fields = series[sensor_id]["fields"]
        if field_name not in fields:
            fields[field_name] = {"t": [], "v": []}
        ts_iso = datetime.fromtimestamp(int(bucket_ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")
        fields[field_name]["t"].append(ts_iso)
        fields[field_name]["v"].append(float(avg_val))

    return {
        "window": {
            "start": _to_utc_z(since),
            "end": _to_utc_z(now_utc),
            "hours": hours,
            "bucket_seconds": bucket,
        },
        "series": series,
    }
