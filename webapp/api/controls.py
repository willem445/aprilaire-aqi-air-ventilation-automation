"""
Control / override API routes.

All override endpoints immediately update hardware, state machine, DB, and MQTT
and return the full live system state so the UI updates in one round-trip.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/controls", tags=["controls"])


def _get_service(request: Request):
    svc = getattr(request.app.state, "automation_service", None)
    if svc is None or svc.state_machine is None:
        raise HTTPException(status_code=503, detail="Automation service not running")
    return svc


@router.get("", response_model=Dict[str, Any])
def get_controls(request: Request):
    return _get_service(request).get_live_system_state()


@router.post("/vent/on", response_model=Dict[str, Any])
def vent_on(request: Request):
    return _get_service(request).force_vent(True, source="Manual override")


@router.post("/vent/off", response_model=Dict[str, Any])
def vent_off(request: Request):
    return _get_service(request).force_vent(False, source="Manual override")


@router.delete("/vent", response_model=Dict[str, Any])
def vent_auto(request: Request):
    return _get_service(request).auto_vent(source="Returned to Auto")


@router.post("/dehum/on", response_model=Dict[str, Any])
def dehum_on(request: Request):
    return _get_service(request).force_dehum(True, source="Manual override")


@router.post("/dehum/off", response_model=Dict[str, Any])
def dehum_off(request: Request):
    return _get_service(request).force_dehum(False, source="Manual override")


@router.delete("/dehum", response_model=Dict[str, Any])
def dehum_auto(request: Request):
    return _get_service(request).auto_dehum(source="Returned to Auto")


class ConfigPatch(BaseModel):
    aqi_threshold: Optional[int] = Field(None, ge=0, le=500)
    emergency_aqi_threshold: Optional[int] = Field(None, ge=25, le=500)
    ideal_humidity: Optional[float] = Field(None, ge=0, le=100)
    dehum_hysteresis_on: Optional[float] = Field(None, ge=0.5, le=15)
    dehum_hysteresis_off: Optional[float] = Field(None, ge=0.5, le=15)
    ideal_temperature_f: Optional[float] = Field(None, ge=-40, le=150)
    max_outdoor_humidity: Optional[float] = Field(None, ge=0, le=100)
    min_outdoor_temp_f: Optional[float] = Field(None, ge=-40, le=150)
    max_outdoor_temp_f: Optional[float] = Field(None, ge=-40, le=150)
    min_dehum_change_interval_s: Optional[int] = Field(None, ge=60, le=3600)
    override_timeout_s: Optional[int] = Field(None, ge=0, le=86400)
    limited_on_s: Optional[int] = Field(None, ge=60)
    limited_off_s: Optional[int] = Field(None, ge=60)
    quick_vent_s: Optional[int] = Field(None, ge=60)
    indoor_sensor_id: Optional[str] = None


@router.get("/config", response_model=Dict[str, Any])
def get_config(request: Request):
    svc = _get_service(request)
    cfg = svc.cfg
    return {
        "aqi_threshold": cfg.aqi_threshold,
        "emergency_aqi_threshold": cfg.emergency_aqi_threshold,
        "ideal_humidity": cfg.ideal_humidity,
        "dehum_hysteresis_on": cfg.dehum_hysteresis_on,
        "dehum_hysteresis_off": cfg.dehum_hysteresis_off,
        "ideal_temperature_f": cfg.ideal_temperature_f,
        "max_outdoor_humidity": cfg.max_outdoor_humidity,
        "min_outdoor_temp_f": cfg.min_outdoor_temp_f,
        "max_outdoor_temp_f": cfg.max_outdoor_temp_f,
        "min_dehum_change_interval_s": cfg.min_dehum_change_interval_s,
        "override_timeout_s": cfg.override_timeout_s,
        "limited_on_s": cfg.limited_on_s,
        "limited_off_s": cfg.limited_off_s,
        "quick_vent_s": cfg.quick_vent_s,
        "update_interval_s": cfg.update_interval_s,
        "indoor_sensor_id": cfg.indoor_sensor_id,
    }


@router.patch("/config", response_model=Dict[str, Any])
def patch_config(body: ConfigPatch, request: Request):
    svc = _get_service(request)
    cfg = svc.cfg
    data = body.model_dump(exclude_none=True)
    new_indoor = data.pop("indoor_sensor_id", None)
    for field_name, value in data.items():
        setattr(cfg, field_name, value)
    svc.state_machine.cfg = cfg
    if new_indoor:
        svc.state_machine.set_indoor_sensor(new_indoor)
    svc.notify_state_changed()
    return get_config(request)
