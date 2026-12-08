"""
Automation background service.

Runs the state machine on a fixed interval, manages the SwitchBot BLE
scanner and Home Assistant MQTT bridge, handles immediate manual/auto
overrides, persists readings/events, and prunes old SQLite history daily.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from apscheduler.schedulers.background import BackgroundScheduler

from webapp.automation.state_machine import VentDehumStateMachine
from webapp.config import AutomationConfig, FALLBACK_INDOOR_SENSOR_ID
from webapp.controllers.gpio_controller import GPIOController
from webapp.controllers.vent_dehum_controller import VentDehumController
from webapp.database import (
    CycleEvent,
    ManagedSwitchBot,
    SessionLocal,
    SensorReadingRecord,
    SystemState,
    init_db,
    prune_old_records,
)
from webapp.mqtt_bridge import MQTTBridge
from webapp.sensors.dht11_sensor import DHT11Sensor
from webapp.sensors.purpleair_sensor import PurpleAirSensor
from webapp.sensors.registry import SensorRegistry
from webapp.sensors.switchbot_ble import (
    SwitchBotBLEManager,
    SwitchBotCacheEntry,
    SwitchBotSensor,
)

logger = logging.getLogger("vent_automation")

OUTDOOR_SENSOR_ID = "outdoor_purpleair"
INDOOR_SENSOR_ID = "indoor_dht11"


class AutomationService:
    """Lifecycle manager for the automation loop, BLE scanner, and MQTT bridge."""

    def __init__(self, cfg: AutomationConfig) -> None:
        self.cfg = cfg
        self._scheduler: Optional[BackgroundScheduler] = None
        self._state_machine: Optional[VentDehumStateMachine] = None
        self._gpio: Optional[GPIOController] = None
        self._ble_manager: Optional[SwitchBotBLEManager] = None
        self._mqtt_bridge: Optional[MQTTBridge] = None
        self._sb_forward_map: Dict[str, bool] = {}
        self._sb_map_lock = threading.RLock()

    def start(self) -> None:
        logger.info("AutomationService: starting…")
        init_db()

        registry = SensorRegistry.instance()

        outdoor = PurpleAirSensor(sensor_id=OUTDOOR_SENSOR_ID, name="Outdoor PurpleAir")
        indoor = DHT11Sensor(
            sensor_id=INDOOR_SENSOR_ID,
            name="Indoor DHT11",
            gpio_pin=self.cfg.__dict__.get("dht11_gpio_pin", 4),
        )
        registry.register(outdoor)
        registry.register(indoor)

        self._ble_manager = SwitchBotBLEManager()
        self._ble_manager.set_on_update(self._on_switchbot_ble_update)
        self._load_persisted_switchbots(registry)

        self._gpio = GPIOController()
        controller = VentDehumController(
            self._gpio,
            vent_pin=self.cfg.__dict__.get("vent_gpio_pin", 5),
            dehum_pin=self.cfg.__dict__.get("dehum_gpio_pin", 22),
        )

        self._state_machine = VentDehumStateMachine(
            controller=controller,
            registry=registry,
            outdoor_sensor_id=OUTDOOR_SENSOR_ID,
            indoor_sensor_id=self.cfg.indoor_sensor_id,
            cfg=self.cfg,
            fallback_indoor_sensor_id=FALLBACK_INDOOR_SENSOR_ID,
        )

        self._upsert_system_state({})

        self._ble_manager.start()
        self._mqtt_bridge = MQTTBridge(self)
        self._mqtt_bridge.start()

        self._scheduler = BackgroundScheduler(daemon=True)
        self._scheduler.add_job(
            self._run_cycle,
            trigger="interval",
            seconds=self.cfg.update_interval_s,
            next_run_time=datetime.now() + timedelta(seconds=8),  # let BLE scanner hear Office Basement first
            id="automation_cycle",
            replace_existing=True,
            max_instances=1,
        )
        self._scheduler.add_job(
            prune_old_records,
            trigger="interval",
            hours=12,
            id="db_retention_prune",
            replace_existing=True,
            max_instances=1,
        )
        self._scheduler.start()
        logger.info("AutomationService: scheduler started (interval=%ss)", self.cfg.update_interval_s)

    def stop(self) -> None:
        if self._scheduler and self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        if self._mqtt_bridge:
            self._mqtt_bridge.stop()
        if self._ble_manager:
            self._ble_manager.stop()
        if self._gpio:
            self._gpio.cleanup()
        logger.info("AutomationService: stopped")

    # ------------------------------------------------------------------
    # Unified live state & instant controls (used by REST API + MQTT)
    # ------------------------------------------------------------------

    def get_live_system_state(self) -> Dict[str, Any]:
        sm = self._state_machine
        mqtt = self._mqtt_bridge
        base: Dict[str, Any] = {
            "mqtt_configured": bool(mqtt and mqtt.is_configured),
            "mqtt_connected": bool(mqtt and mqtt.is_connected),
            "mqtt_error": mqtt.last_error if mqtt else None,
            "ideal_temperature_f": self.cfg.ideal_temperature_f,
            "ideal_humidity": self.cfg.ideal_humidity,
        }
        if sm is None:
            return base
        ts = sm.last_update_ts or datetime.now(timezone.utc)
        base.update(
            {
                "timestamp": ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "vent_state": bool(sm.controller.get_vent_state()),
                "dehum_state": bool(sm.controller.get_dehumidifier_state()),
                "vent_override": sm.vent_override,
                "dehum_override": sm.dehum_override,
                "vent_override_remaining_s": sm.vent_override_remaining_s(),
                "dehum_override_remaining_s": sm.dehum_override_remaining_s(),
                "vent_reason": sm.last_vent_reason,
                "dehum_reason": sm.last_dehum_reason,
                "automation_mode": sm.automation_mode,
                "indoor_source": sm.active_indoor_source,
                "indoor_sensor_id": sm.cfg.indoor_sensor_id,
                "avg_aqi": round(sm.avg_aqi, 1) if sm.avg_aqi is not None else None,
                "avg_outdoor_temp_f": round(sm.avg_outdoor_temp_f, 1) if sm.avg_outdoor_temp_f is not None else None,
                "avg_outdoor_humidity": round(sm.avg_outdoor_humidity, 1) if sm.avg_outdoor_humidity is not None else None,
                "indoor_temp_f": round(sm.indoor_temp_f, 1) if sm.indoor_temp_f is not None else None,
                "indoor_humidity": round(sm.indoor_humidity, 1) if sm.indoor_humidity is not None else None,
            }
        )
        return base

    def _record_control_event(
        self,
        device: str,
        *,
        state: bool,
        hw_changed: bool,
        override: Optional[bool],
        reason: str,
        is_override: bool,
    ) -> None:
        db = SessionLocal()
        try:
            ts = datetime.now(tz=timezone.utc)
            row = db.query(SystemState).first()
            if row is None:
                row = SystemState(id=1)
                db.add(row)
            row.timestamp = ts
            setattr(row, f"{device}_state", state)
            setattr(row, f"{device}_override", override)
            if hw_changed:
                db.add(
                    CycleEvent(
                        timestamp=ts,
                        event_type=f"{device}_{'on' if state else 'off'}",
                        reason=reason,
                        is_override=is_override,
                    )
                )
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        finally:
            db.close()

    def force_vent(self, state: bool, source: str = "Manual override") -> Dict[str, Any]:
        sm = self._state_machine
        assert sm is not None
        reason = f"{source} — forced {'ON' if state else 'OFF'}"
        new_state, changed = sm.force_vent(state, reason)
        self._record_control_event(
            "vent", state=new_state, hw_changed=changed, override=state, reason=reason, is_override=True
        )
        self.notify_state_changed()
        return self.get_live_system_state()

    def auto_vent(self, source: str = "Returned to Auto") -> Dict[str, Any]:
        sm = self._state_machine
        assert sm is not None
        new_state, changed, reason = sm.clear_vent_override()
        self._record_control_event(
            "vent",
            state=new_state,
            hw_changed=changed,
            override=None,
            reason=f"{source} ({reason})",
            is_override=False,
        )
        self.notify_state_changed()
        return self.get_live_system_state()

    def force_dehum(self, state: bool, source: str = "Manual override") -> Dict[str, Any]:
        sm = self._state_machine
        assert sm is not None
        reason = f"{source} — forced {'ON' if state else 'OFF'}"
        new_state, changed = sm.force_dehum(state, reason)
        self._record_control_event(
            "dehum", state=new_state, hw_changed=changed, override=state, reason=reason, is_override=True
        )
        self.notify_state_changed()
        return self.get_live_system_state()

    def auto_dehum(self, source: str = "Returned to Auto") -> Dict[str, Any]:
        sm = self._state_machine
        assert sm is not None
        new_state, changed, reason = sm.clear_dehum_override()
        self._record_control_event(
            "dehum",
            state=new_state,
            hw_changed=changed,
            override=None,
            reason=f"{source} ({reason})",
            is_override=False,
        )
        self.notify_state_changed()
        return self.get_live_system_state()

    # ------------------------------------------------------------------
    # SwitchBot helpers
    # ------------------------------------------------------------------

    def _load_persisted_switchbots(self, registry: SensorRegistry) -> None:
        db = SessionLocal()
        try:
            rows = db.query(ManagedSwitchBot).all()
        finally:
            db.close()

        with self._sb_map_lock:
            self._sb_forward_map = {}
            for sb in rows:
                sensor = SwitchBotSensor(
                    sensor_id=sb.sensor_id,
                    name=sb.name,
                    mac_address=sb.mac_address,
                    ble_manager=self._ble_manager,
                    model=sb.model,
                    forward_to_ha=sb.forward_to_ha,
                )
                registry.register(sensor)
                self._sb_forward_map[sb.mac_address] = bool(sb.forward_to_ha)

        if rows:
            logger.info("AutomationService: loaded %d persisted SwitchBot sensor(s)", len(rows))

    def refresh_switchbot_index(self) -> None:
        db = SessionLocal()
        try:
            rows = db.query(ManagedSwitchBot).all()
        finally:
            db.close()
        with self._sb_map_lock:
            self._sb_forward_map = {sb.mac_address: bool(sb.forward_to_ha) for sb in rows}

    def _on_switchbot_ble_update(self, entry: SwitchBotCacheEntry) -> None:
        with self._sb_map_lock:
            should_forward = self._sb_forward_map.get(entry.mac_address, False)

        registry = SensorRegistry.instance()
        for sensor in registry:
            if isinstance(sensor, SwitchBotSensor) and sensor.mac_address == entry.mac_address:
                sensor.read()
                break

        if should_forward and self._mqtt_bridge:
            self._mqtt_bridge.publish_switchbot_reading(entry)

    # ------------------------------------------------------------------
    # Accessors
    # ------------------------------------------------------------------

    @property
    def state_machine(self) -> Optional[VentDehumStateMachine]:
        return self._state_machine

    @property
    def ble_manager(self) -> Optional[SwitchBotBLEManager]:
        return self._ble_manager

    @property
    def mqtt_bridge(self) -> Optional[MQTTBridge]:
        return self._mqtt_bridge

    def notify_state_changed(self) -> None:
        if self._mqtt_bridge:
            self._mqtt_bridge.publish_vent_state()

    # ------------------------------------------------------------------
    # Scheduled job
    # ------------------------------------------------------------------

    def _run_cycle(self) -> None:
        if self._state_machine is None:
            return
        try:
            registry = SensorRegistry.instance()
            for sensor in registry:
                if sensor.sensor_id not in (OUTDOOR_SENSOR_ID, INDOOR_SENSOR_ID):
                    try:
                        sensor.read()
                    except Exception:  # noqa: BLE001
                        logger.exception("Error reading sensor %s", sensor.sensor_id)

            result = self._state_machine.update()
            if result is None:
                return
            self._persist(result)
            if self._mqtt_bridge:
                self._mqtt_bridge.publish_vent_state()
        except Exception:  # noqa: BLE001
            logger.exception("AutomationService: unhandled error in cycle")

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------

    def _persist(self, result: dict) -> None:
        db = SessionLocal()
        try:
            ts = datetime.now(tz=timezone.utc)
            registry = SensorRegistry.instance()

            for sensor in registry:
                reading = sensor.last_reading
                if reading and reading.is_valid:
                    for field_name, value in reading.values.items():
                        db.add(
                            SensorReadingRecord(
                                timestamp=ts,
                                sensor_id=sensor.sensor_id,
                                sensor_name=sensor.name,
                                field_name=field_name,
                                value=value,
                            )
                        )

            if result["vent_changed"]:
                db.add(
                    CycleEvent(
                        timestamp=ts,
                        event_type="vent_on" if result["effective_vent"] else "vent_off",
                        reason=result["vent_reason"],
                        is_override=(result["vent_override"] is not None),
                    )
                )
            if result["dehum_changed"]:
                db.add(
                    CycleEvent(
                        timestamp=ts,
                        event_type="dehum_on" if result["effective_dehum"] else "dehum_off",
                        reason=result["dehum_reason"],
                        is_override=(result["dehum_override"] is not None),
                    )
                )

            self._upsert_system_state(result, db, ts)
            db.commit()
        except Exception:  # noqa: BLE001
            logger.exception("AutomationService: DB write failed")
            db.rollback()
        finally:
            db.close()

    def _upsert_system_state(
        self, result: dict, db=None, ts: Optional[datetime] = None
    ) -> None:
        close_after = db is None
        if db is None:
            db = SessionLocal()
        try:
            row = db.query(SystemState).first()
            if row is None:
                row = SystemState(id=1)
                db.add(row)
            row.timestamp = ts or datetime.now(tz=timezone.utc)
            row.vent_state = result.get("effective_vent", False)
            row.dehum_state = result.get("effective_dehum", False)
            row.automation_mode = result.get("automation_mode", "auto")
            row.vent_override = result.get("vent_override")
            row.dehum_override = result.get("dehum_override")
            row.avg_aqi = result.get("avg_aqi")
            row.avg_outdoor_temp_f = result.get("avg_outdoor_temp_f")
            row.avg_outdoor_humidity = result.get("avg_outdoor_humidity")
            row.indoor_temp_f = result.get("indoor_temp_f")
            row.indoor_humidity = result.get("indoor_humidity")
            if close_after:
                db.commit()
        except Exception:  # noqa: BLE001
            logger.exception("AutomationService: system_state upsert failed")
            db.rollback()
        finally:
            if close_after:
                db.close()
