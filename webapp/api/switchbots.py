"""
SwitchBot BLE sensor forwarder API routes.

GET    /api/switchbots              — list managed SwitchBots + live readings + MQTT status
GET    /api/switchbots/nearby       — list nearby SwitchBots heard over BLE (?rescan=true)
POST   /api/switchbots              — add a SwitchBot by MAC + name (persists + forwards to HA)
PATCH  /api/switchbots/{sensor_id}  — rename or toggle forward_to_ha
DELETE /api/switchbots/{sensor_id}  — remove from DB, registry, and Home Assistant MQTT
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from webapp.database import ManagedSwitchBot, get_db
from webapp.sensors.registry import SensorRegistry
from webapp.sensors.switchbot_ble import (
    SwitchBotSensor,
    make_switchbot_sensor_id,
    normalize_mac,
)

router = APIRouter(prefix="/api/switchbots", tags=["switchbots"])


def _get_service(request: Request):
    svc = getattr(request.app.state, "automation_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="Automation service not running")
    return svc


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class AddSwitchBotRequest(BaseModel):
    mac_address: str = Field(..., min_length=11, max_length=32)
    name: str = Field(..., min_length=1, max_length=128)
    forward_to_ha: bool = True


class UpdateSwitchBotRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=128)
    forward_to_ha: Optional[bool] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _serialize_managed(sb: ManagedSwitchBot, ble_manager) -> Dict[str, Any]:
    entry = ble_manager.get_cached(sb.mac_address) if ble_manager else None
    return {
        "sensor_id": sb.sensor_id,
        "name": sb.name,
        "mac_address": sb.mac_address,
        "model": (entry.model if entry else None) or sb.model or "SwitchBot Meter",
        "forward_to_ha": bool(sb.forward_to_ha),
        "created_at": sb.created_at.isoformat() if sb.created_at else None,
        "live": entry.to_dict() if entry else None,
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("", response_model=Dict[str, Any])
def list_switchbots(request: Request, db: Session = Depends(get_db)):
    svc = _get_service(request)
    rows = db.query(ManagedSwitchBot).order_by(ManagedSwitchBot.created_at.asc()).all()
    mqtt = svc.mqtt_bridge
    ble = svc.ble_manager
    return {
        "mqtt": {
            "configured": bool(mqtt and mqtt.is_configured),
            "connected": bool(mqtt and mqtt.is_connected),
            "last_error": mqtt.last_error if mqtt else None,
        },
        "ble": {
            "available": bool(ble and ble.is_available),
            "scanning": bool(ble and ble.is_scanning),
            "last_error": ble.last_error if ble else None,
        },
        "devices": [_serialize_managed(r, ble) for r in rows],
    }


@router.get("/nearby", response_model=List[Dict[str, Any]])
def list_nearby_switchbots(
    request: Request,
    rescan: bool = Query(False, description="Wake BLE scanner and wait ~8s for fresh broadcasts"),
    db: Session = Depends(get_db),
):
    svc = _get_service(request)
    ble = svc.ble_manager
    if ble is None:
        return []

    entries = ble.trigger_scan_and_wait(8.0) if rescan else ble.list_nearby()
    managed = {r.mac_address: r for r in db.query(ManagedSwitchBot).all()}

    result = []
    for e in entries:
        d = e.to_dict()
        row = managed.get(e.mac_address)
        d["managed"] = row is not None
        d["sensor_id"] = row.sensor_id if row else None
        d["name"] = row.name if row else None
        result.append(d)
    return result


@router.post("", status_code=201, response_model=Dict[str, Any])
def add_switchbot(
    body: AddSwitchBotRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    svc = _get_service(request)
    try:
        mac = normalize_mac(body.mac_address)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name cannot be empty")

    existing = db.query(ManagedSwitchBot).filter(ManagedSwitchBot.mac_address == mac).first()
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"SwitchBot {mac} is already added as '{existing.name}'",
        )

    sensor_id = make_switchbot_sensor_id(mac)
    cached = svc.ble_manager.get_cached(mac) if svc.ble_manager else None
    model = cached.model if cached else "SwitchBot Meter"

    sb = ManagedSwitchBot(
        sensor_id=sensor_id,
        name=name,
        mac_address=mac,
        model=model,
        forward_to_ha=body.forward_to_ha,
    )
    db.add(sb)
    db.commit()
    db.refresh(sb)

    sensor = SwitchBotSensor(
        sensor_id=sb.sensor_id,
        name=sb.name,
        mac_address=sb.mac_address,
        ble_manager=svc.ble_manager,
        model=sb.model,
        forward_to_ha=sb.forward_to_ha,
    )
    sensor.read()
    SensorRegistry.instance().register(sensor)
    svc.refresh_switchbot_index()

    if svc.mqtt_bridge and sb.forward_to_ha:
        svc.mqtt_bridge.publish_switchbot_discovery(
            mac_address=sb.mac_address,
            name=sb.name,
            model=sb.model,
        )
        if cached is not None:
            svc.mqtt_bridge.publish_switchbot_reading(cached, force=True)

    return _serialize_managed(sb, svc.ble_manager)


@router.patch("/{sensor_id}", response_model=Dict[str, Any])
def update_switchbot(
    sensor_id: str,
    body: UpdateSwitchBotRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    svc = _get_service(request)
    sb = db.query(ManagedSwitchBot).filter(ManagedSwitchBot.sensor_id == sensor_id).first()
    if sb is None:
        raise HTTPException(status_code=404, detail=f"SwitchBot '{sensor_id}' not found")

    if body.name is not None:
        cleaned = body.name.strip()
        if not cleaned:
            raise HTTPException(status_code=400, detail="Name cannot be empty")
        sb.name = cleaned
    if body.forward_to_ha is not None:
        sb.forward_to_ha = body.forward_to_ha

    db.commit()
    db.refresh(sb)

    sensor = SensorRegistry.instance().get(sensor_id)
    if isinstance(sensor, SwitchBotSensor):
        sensor.name = sb.name
        sensor.forward_to_ha = sb.forward_to_ha

    svc.refresh_switchbot_index()

    if svc.mqtt_bridge:
        if sb.forward_to_ha:
            svc.mqtt_bridge.publish_switchbot_discovery(
                mac_address=sb.mac_address,
                name=sb.name,
                model=sb.model,
            )
            cached = svc.ble_manager.get_cached(sb.mac_address) if svc.ble_manager else None
            if cached is not None:
                svc.mqtt_bridge.publish_switchbot_reading(cached, force=True)
        else:
            svc.mqtt_bridge.remove_switchbot_discovery(sb.mac_address)

    return _serialize_managed(sb, svc.ble_manager)


@router.delete("/{sensor_id}", status_code=204)
def remove_switchbot(
    sensor_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    svc = _get_service(request)
    sb = db.query(ManagedSwitchBot).filter(ManagedSwitchBot.sensor_id == sensor_id).first()
    if sb is None:
        raise HTTPException(status_code=404, detail=f"SwitchBot '{sensor_id}' not found")

    mac = sb.mac_address
    db.delete(sb)
    db.commit()

    SensorRegistry.instance().unregister(sensor_id)
    svc.refresh_switchbot_index()

    if svc.mqtt_bridge:
        svc.mqtt_bridge.remove_switchbot_discovery(mac)
