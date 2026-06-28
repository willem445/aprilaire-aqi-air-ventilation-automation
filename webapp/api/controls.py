"""
Control / override API routes.

GET    /api/controls               — current vent + dehum state & overrides
POST   /api/controls/vent/on       — force vent ON
POST   /api/controls/vent/off      — force vent OFF
DELETE /api/controls/vent          — clear vent override (return to auto)
POST   /api/controls/dehum/on      — force dehumidifier ON
POST   /api/controls/dehum/off     — force dehumidifier OFF
DELETE /api/controls/dehum         — clear dehum override (return to auto)
GET    /api/controls/config        — read current automation thresholds
PATCH  /api/controls/config        — update automation thresholds at runtime
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from webapp.database import CycleEvent, SessionLocal, SystemState

router = APIRouter(prefix="/api/controls", tags=["controls"])


def _get_service(request: Request):
    svc = request.app.state.automation_service
    if svc is None or svc.state_machine is None:
        raise HTTPException(status_code=503, detail="Automation service not running")
    return svc


def _record_override(
    device: str,
    *,
    state: Optional[bool],
    override: Optional[bool],
    reason: str,
) -> None:
    """
    Immediately reflect a manual override in the database so the dashboard
    updates without waiting for the next automation cycle.

    Updates the live ``SystemState`` row and, when the hardware state actually
    changed, appends a ``CycleEvent`` so the runtime timeline stays accurate.
    """
    db = SessionLocal()
    try:
        ts = datetime.now(tz=timezone.utc)
        row = db.query(SystemState).first()
        if row is None:
            row = SystemState(id=1)
            db.add(row)

        state_col = f"{device}_state"
        override_col = f"{device}_override"
        prev_state = getattr(row, state_col)

        row.timestamp = ts
        setattr(row, override_col, override)
        if state is not None:
            setattr(row, state_col, state)
            if state != prev_state:
                db.add(
                    CycleEvent(
                        timestamp=ts,
                        event_type=f"{device}_{'on' if state else 'off'}",
                        reason=reason,
                        is_override=True,
                    )
                )
        db.commit()
    except Exception:  # noqa: BLE001 — best-effort UI freshness, never block the request
        db.rollback()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@router.get("", response_model=Dict[str, Any])
def get_controls(request: Request):
    """Return current hardware states, override flags, and automation mode."""
    svc = _get_service(request)
    sm = svc.state_machine
    ctrl = sm.controller

    return {
        "vent_state": ctrl.get_vent_state(),
        "dehum_state": ctrl.get_dehumidifier_state(),
        "vent_override": sm.vent_override,
        "dehum_override": sm.dehum_override,
        "automation_mode": sm.automation_mode,
        "avg_aqi": sm.avg_aqi,
        "avg_outdoor_temp_f": sm.avg_outdoor_temp_f,
        "avg_outdoor_humidity": sm.avg_outdoor_humidity,
        "indoor_temp_f": sm.indoor_temp_f,
        "indoor_humidity": sm.indoor_humidity,
    }


# ---------------------------------------------------------------------------
# Vent overrides
# ---------------------------------------------------------------------------


@router.post("/vent/on", response_model=Dict[str, Any])
def vent_on(request: Request):
    """Force vent ON (override automation)."""
    svc = _get_service(request)
    svc.set_vent_override(True)
    svc.state_machine.controller.activate_vent()
    _record_override("vent", state=True, override=True, reason="Manual override — forced ON")
    return {"vent_override": True, "vent_state": True}


@router.post("/vent/off", response_model=Dict[str, Any])
def vent_off(request: Request):
    """Force vent OFF (override automation)."""
    svc = _get_service(request)
    svc.set_vent_override(False)
    svc.state_machine.controller.deactivate_vent()
    _record_override("vent", state=False, override=False, reason="Manual override — forced OFF")
    return {"vent_override": False, "vent_state": False}


@router.delete("/vent", response_model=Dict[str, Any])
def vent_auto(request: Request):
    """Clear vent override — return to automatic control."""
    svc = _get_service(request)
    svc.set_vent_override(None)
    _record_override("vent", state=None, override=None, reason="Returned to auto")
    return {"vent_override": None}


# ---------------------------------------------------------------------------
# Dehumidifier overrides
# ---------------------------------------------------------------------------


@router.post("/dehum/on", response_model=Dict[str, Any])
def dehum_on(request: Request):
    """Force dehumidifier ON (override automation)."""
    svc = _get_service(request)
    svc.set_dehum_override(True)
    svc.state_machine.controller.activate_dehumidifier()
    _record_override("dehum", state=True, override=True, reason="Manual override — forced ON")
    return {"dehum_override": True, "dehum_state": True}


@router.post("/dehum/off", response_model=Dict[str, Any])
def dehum_off(request: Request):
    """Force dehumidifier OFF (override automation)."""
    svc = _get_service(request)
    svc.set_dehum_override(False)
    svc.state_machine.controller.deactivate_dehumidifier()
    _record_override("dehum", state=False, override=False, reason="Manual override — forced OFF")
    return {"dehum_override": False, "dehum_state": False}


@router.delete("/dehum", response_model=Dict[str, Any])
def dehum_auto(request: Request):
    """Clear dehumidifier override — return to automatic control."""
    svc = _get_service(request)
    svc.set_dehum_override(None)
    _record_override("dehum", state=None, override=None, reason="Returned to auto")
    return {"dehum_override": None}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class ConfigPatch(BaseModel):
    aqi_threshold: Optional[int] = Field(None, ge=0, le=500)
    ideal_humidity: Optional[float] = Field(None, ge=0, le=100)
    ideal_temperature_f: Optional[float] = Field(None, ge=-40, le=150)
    max_outdoor_humidity: Optional[float] = Field(None, ge=0, le=100)
    min_outdoor_temp_f: Optional[float] = Field(None, ge=-40, le=150)
    max_outdoor_temp_f: Optional[float] = Field(None, ge=-40, le=150)
    limited_on_s: Optional[int] = Field(None, ge=60)
    limited_off_s: Optional[int] = Field(None, ge=60)
    quick_vent_s: Optional[int] = Field(None, ge=60)


@router.get("/config", response_model=Dict[str, Any])
def get_config(request: Request):
    """Return the current automation thresholds."""
    svc = _get_service(request)
    cfg = svc.cfg
    return {
        "aqi_threshold": cfg.aqi_threshold,
        "ideal_humidity": cfg.ideal_humidity,
        "ideal_temperature_f": cfg.ideal_temperature_f,
        "max_outdoor_humidity": cfg.max_outdoor_humidity,
        "min_outdoor_temp_f": cfg.min_outdoor_temp_f,
        "max_outdoor_temp_f": cfg.max_outdoor_temp_f,
        "limited_on_s": cfg.limited_on_s,
        "limited_off_s": cfg.limited_off_s,
        "quick_vent_s": cfg.quick_vent_s,
        "update_interval_s": cfg.update_interval_s,
    }


@router.patch("/config", response_model=Dict[str, Any])
def patch_config(body: ConfigPatch, request: Request):
    """Update one or more automation thresholds without restarting the service."""
    svc = _get_service(request)
    cfg = svc.cfg
    for field_name, value in body.model_dump(exclude_none=True).items():
        setattr(cfg, field_name, value)
    # Propagate to state machine
    svc.state_machine.cfg = cfg
    return get_config(request)
