"""
Home Assistant MQTT Auto-Discovery bridge.

Publishes:
  1. Vent Automation Pi controller device:
     - Vent & Dehumidifier binary_sensors (live GPIO state)
     - Vent & Dehumidifier switches (Force ON / Force OFF toggles)
     - Vent Mode & Dehumidifier Mode selects (Auto / Force ON / Force OFF)
     - Automation Mode, Indoor Temp, Indoor Humidity sensors
     - Target Temperature & Target Humidity number controls
  2. Managed SwitchBot BLE sensors (one HA device per forwarded SwitchBot):
     - Temperature (°F), Humidity (%), Battery (%), Signal Strength (dBm)
     - Dynamically added / renamed / removed in HA when edited in the Web UI
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from webapp.config import (
    MQTT_DISCOVERY_PREFIX,
    MQTT_HOST,
    MQTT_PASSWORD,
    MQTT_PORT,
    MQTT_TOPIC_PREFIX,
    MQTT_USER,
)
from webapp.database import CycleEvent, ManagedSwitchBot, SessionLocal, SystemState
from webapp.sensors.registry import SensorRegistry
from webapp.sensors.switchbot_ble import SwitchBotCacheEntry, normalize_mac

logger = logging.getLogger("vent_automation")

DEVICE_ID = "ventpi_controller"


class MQTTBridge:
    """Manages the paho-mqtt connection, HA discovery, and command handling."""

    def __init__(self, automation_service: Any) -> None:
        self._svc = automation_service
        self._host = MQTT_HOST.strip()
        self._last_boiler_temp_f: Optional[float] = None
        self._last_boiler_humidity: Optional[float] = None
        self._last_boiler_ts: float = 0.0
        self._port = MQTT_PORT
        self._user = MQTT_USER.strip()
        self._password = MQTT_PASSWORD
        self._prefix = MQTT_TOPIC_PREFIX.strip("/") or "ventpi"
        self._discovery = MQTT_DISCOVERY_PREFIX.strip("/") or "homeassistant"

        self._client = None
        self._connected = False
        self._last_error: Optional[str] = None
        self._lock = threading.RLock()
        self._last_sb_pub: Dict[str, Tuple[float, Optional[float], Optional[int], Optional[int]]] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self._host)

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    @property
    def avail_topic(self) -> str:
        return f"{self._prefix}/availability"

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if not self._host:
            logger.info("MQTTBridge: MQTT_HOST not set — running without MQTT forwarding")
            return

        try:
            import paho.mqtt.client as mqtt  # noqa: PLC0415
        except ImportError as exc:
            self._last_error = f"paho-mqtt not installed: {exc}"
            logger.warning("MQTTBridge: %s", self._last_error)
            return

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"{self._prefix}-bridge",
            clean_session=True,
        )
        if self._user:
            client.username_pw_set(self._user, self._password)

        client.will_set(self.avail_topic, payload="offline", qos=1, retain=True)
        client.reconnect_delay_set(min_delay=2, max_delay=30)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message

        self._client = client
        try:
            client.connect_async(self._host, self._port, keepalive=60)
            client.loop_start()
            logger.info("MQTTBridge: connecting to %s:%s", self._host, self._port)
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
            logger.warning("MQTTBridge: initial connect error: %s", exc)

    def stop(self) -> None:
        if self._client is None:
            return
        try:
            if self._connected:
                self._client.publish(self.avail_topic, payload="offline", qos=1, retain=True)
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        self._connected = False
        logger.info("MQTTBridge: stopped")

    # ------------------------------------------------------------------
    # paho callbacks
    # ------------------------------------------------------------------

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code == 0 or str(reason_code) == "Success":
            self._connected = True
            self._last_error = None
            logger.info("MQTTBridge: connected to %s:%s", self._host, self._port)
            client.publish(self.avail_topic, payload="online", qos=1, retain=True)
            client.subscribe(f"{self._prefix}/cmd/#", qos=1)
            client.subscribe(f"{self._discovery}/status", qos=0)
            self.publish_all_discovery()
            self.publish_vent_state()
            self.publish_all_switchbot_states()
        else:
            self._connected = False
            self._last_error = f"Connect refused: {reason_code}"
            logger.warning("MQTTBridge: %s", self._last_error)

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties) -> None:
        was_connected = self._connected
        self._connected = False
        if was_connected:
            logger.warning("MQTTBridge: disconnected (%s)", reason_code)

    def _on_message(self, client, userdata, msg) -> None:
        topic = msg.topic
        payload = msg.payload.decode("utf-8", errors="ignore").strip()
        logger.info("MQTTBridge: received %s -> %r", topic, payload)

        if topic == f"{self._discovery}/status":
            if payload.lower() == "online":
                self.publish_all_discovery()
                self.publish_vent_state()
                self.publish_all_switchbot_states()
            return

        try:
            self._handle_command(topic, payload)
        except Exception:  # noqa: BLE001
            logger.exception("MQTTBridge: failed handling command %s=%r", topic, payload)

    # ------------------------------------------------------------------
    # Command handling (HA -> Vent Pi)
    # ------------------------------------------------------------------

    def _record_override(
        self,
        device: str,
        *,
        state: Optional[bool],
        override: Optional[bool],
        reason: str,
    ) -> None:
        db = SessionLocal()
        try:
            ts = datetime.now(tz=timezone.utc)
            row = db.query(SystemState).first()
            if row is None:
                row = SystemState(id=1)
                db.add(row)
            prev_state = getattr(row, f"{device}_state")
            row.timestamp = ts
            setattr(row, f"{device}_override", override)
            if state is not None:
                setattr(row, f"{device}_state", state)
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
        except Exception:  # noqa: BLE001
            db.rollback()
        finally:
            db.close()

    def _handle_command(self, topic: str, payload: str) -> None:
        sm = self._svc.state_machine
        if sm is None:
            return
        cmd_prefix = f"{self._prefix}/cmd/"
        if not topic.startswith(cmd_prefix):
            return
        action = topic[len(cmd_prefix):]

        if action == "vent":
            if payload.upper() == "ON":
                self._svc.force_vent(True, source="Home Assistant")
            elif payload.upper() == "OFF":
                self._svc.force_vent(False, source="Home Assistant")

        elif action == "dehum":
            if payload.upper() == "ON":
                self._svc.force_dehum(True, source="Home Assistant")
            elif payload.upper() == "OFF":
                self._svc.force_dehum(False, source="Home Assistant")

        elif action == "vent_mode":
            if payload == "Force ON":
                self._svc.force_vent(True, source="Home Assistant")
            elif payload == "Force OFF":
                self._svc.force_vent(False, source="Home Assistant")
            elif payload == "Auto":
                self._svc.auto_vent(source="Home Assistant")

        elif action == "dehum_mode":
            if payload == "Force ON":
                self._svc.force_dehum(True, source="Home Assistant")
            elif payload == "Force OFF":
                self._svc.force_dehum(False, source="Home Assistant")
            elif payload == "Auto":
                self._svc.auto_dehum(source="Home Assistant")

        elif action == "target_temp":
            val = max(55.0, min(85.0, float(payload)))
            self._svc.cfg.ideal_temperature_f = val
            sm.cfg = self._svc.cfg
            self.publish_vent_state()

        elif action == "target_humidity":
            val = max(20.0, min(70.0, float(payload)))
            self._svc.cfg.ideal_humidity = val
            sm.cfg = self._svc.cfg
            self.publish_vent_state()

    # ------------------------------------------------------------------
    # Publishing helpers
    # ------------------------------------------------------------------

    def _pub(self, topic: str, payload: Any, retain: bool = True) -> None:
        if self._client is None or not self._connected:
            return
        body = payload if isinstance(payload, str) else json.dumps(payload)
        self._client.publish(topic, payload=body, qos=1, retain=retain)

    def _ventpi_device_block(self) -> Dict[str, Any]:
        return {
            "identifiers": [DEVICE_ID],
            "name": "Vent Automation Pi",
            "manufacturer": "Raspberry Pi",
            "model": "Zero 2 W (Aprilaire Vent Controller)",
            "configuration_url": "https://vent.hh94.xyz",
        }

    def publish_all_discovery(self) -> None:
        if not self._connected:
            return
        self._publish_vent_discovery()

        db = SessionLocal()
        try:
            rows = db.query(ManagedSwitchBot).all()
        finally:
            db.close()

        for sb in rows:
            if sb.forward_to_ha:
                self.publish_switchbot_discovery(
                    mac_address=sb.mac_address,
                    name=sb.name,
                    model=sb.model,
                )

    def _publish_vent_discovery(self) -> None:
        dev = self._ventpi_device_block()
        p = self._prefix
        d = self._discovery
        avail = self.avail_topic
        state_topic = f"{p}/state/system"

        entities = [
            (
                f"{d}/switch/{DEVICE_ID}_vent/config",
                {
                    "name": "Fresh Air Vent",
                    "unique_id": f"{DEVICE_ID}_vent_switch",
                    "state_topic": state_topic,
                    "value_template": "{{ 'ON' if value_json.vent_state else 'OFF' }}",
                    "command_topic": f"{p}/cmd/vent",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "icon": "mdi:air-filter",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/switch/{DEVICE_ID}_dehum/config",
                {
                    "name": "Dehumidifier",
                    "unique_id": f"{DEVICE_ID}_dehum_switch",
                    "state_topic": state_topic,
                    "value_template": "{{ 'ON' if value_json.dehum_state else 'OFF' }}",
                    "command_topic": f"{p}/cmd/dehum",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "icon": "mdi:air-humidifier-off",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/select/{DEVICE_ID}_vent_mode/config",
                {
                    "name": "Vent Mode",
                    "unique_id": f"{DEVICE_ID}_vent_mode",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.vent_mode }}",
                    "command_topic": f"{p}/cmd/vent_mode",
                    "options": ["Auto", "Force ON", "Force OFF"],
                    "icon": "mdi:fan-auto",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/select/{DEVICE_ID}_dehum_mode/config",
                {
                    "name": "Dehumidifier Mode",
                    "unique_id": f"{DEVICE_ID}_dehum_mode",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.dehum_mode }}",
                    "command_topic": f"{p}/cmd/dehum_mode",
                    "options": ["Auto", "Force ON", "Force OFF"],
                    "icon": "mdi:water-percent-alert",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/binary_sensor/{DEVICE_ID}_vent_status/config",
                {
                    "name": "Vent Damper",
                    "unique_id": f"{DEVICE_ID}_vent_status",
                    "state_topic": state_topic,
                    "value_template": "{{ 'ON' if value_json.vent_state else 'OFF' }}",
                    "device_class": "opening",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/binary_sensor/{DEVICE_ID}_dehum_status/config",
                {
                    "name": "Dehumidifier Running",
                    "unique_id": f"{DEVICE_ID}_dehum_status",
                    "state_topic": state_topic,
                    "value_template": "{{ 'ON' if value_json.dehum_state else 'OFF' }}",
                    "device_class": "running",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/sensor/{DEVICE_ID}_automation_mode/config",
                {
                    "name": "Automation Mode",
                    "unique_id": f"{DEVICE_ID}_automation_mode",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.automation_mode }}",
                    "icon": "mdi:state-machine",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/sensor/{DEVICE_ID}_indoor_temp/config",
                {
                    "name": "Boiler Room Temperature",
                    "unique_id": f"{DEVICE_ID}_indoor_temp",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.boiler_room_temp_f if value_json.boiler_room_temp_f is not none else '' }}",
                    "device_class": "temperature",
                    "unit_of_measurement": "°F",
                    "state_class": "measurement",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/sensor/{DEVICE_ID}_indoor_humidity/config",
                {
                    "name": "Boiler Room Humidity",
                    "unique_id": f"{DEVICE_ID}_indoor_humidity",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.boiler_room_humidity if value_json.boiler_room_humidity is not none else '' }}",
                    "device_class": "humidity",
                    "unit_of_measurement": "%",
                    "state_class": "measurement",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/number/{DEVICE_ID}_target_temp/config",
                {
                    "name": "Target Temperature",
                    "unique_id": f"{DEVICE_ID}_target_temp",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.ideal_temperature_f }}",
                    "command_topic": f"{p}/cmd/target_temp",
                    "min": 55,
                    "max": 85,
                    "step": 0.5,
                    "unit_of_measurement": "°F",
                    "device_class": "temperature",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
            (
                f"{d}/number/{DEVICE_ID}_target_humidity/config",
                {
                    "name": "Target Humidity",
                    "unique_id": f"{DEVICE_ID}_target_humidity",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.ideal_humidity }}",
                    "command_topic": f"{p}/cmd/target_humidity",
                    "min": 20,
                    "max": 70,
                    "step": 1,
                    "unit_of_measurement": "%",
                    "device_class": "humidity",
                    "availability_topic": avail,
                    "device": dev,
                },
            ),
        ]

        for topic, cfg in entities:
            self._pub(topic, cfg, retain=True)

    def publish_vent_state(self) -> None:
        if not self._connected or self._svc.state_machine is None:
            return
        sm = self._svc.state_machine
        ctrl = sm.controller
        cfg = self._svc.cfg

        def _mode(override: Optional[bool]) -> str:
            if override is True:
                return "Force ON"
            if override is False:
                return "Force OFF"
            return "Auto"

        boiler_temp_f: Optional[float] = None
        boiler_humidity: Optional[float] = None
        dht = SensorRegistry.instance().get("indoor_dht11")
        dht_reading = dht.last_reading if dht else None
        now = time.time()
        if dht_reading and dht_reading.is_valid:
            t = dht_reading.values.get("temperature_f")
            h = dht_reading.values.get("humidity")
            if t is not None:
                boiler_temp_f = round(float(t), 1)
                self._last_boiler_temp_f = boiler_temp_f
            if h is not None:
                boiler_humidity = round(float(h), 1)
                self._last_boiler_humidity = boiler_humidity
            if t is not None or h is not None:
                self._last_boiler_ts = now
        elif (now - self._last_boiler_ts) <= 300.0:
            boiler_temp_f = self._last_boiler_temp_f
            boiler_humidity = self._last_boiler_humidity

        payload = {
            "vent_state": bool(ctrl.get_vent_state()),
            "dehum_state": bool(ctrl.get_dehumidifier_state()),
            "vent_mode": _mode(sm.vent_override),
            "dehum_mode": _mode(sm.dehum_override),
            "automation_mode": sm.automation_mode,
            "indoor_temp_f": round(sm.indoor_temp_f, 1) if sm.indoor_temp_f else None,
            "indoor_humidity": round(sm.indoor_humidity, 1) if sm.indoor_humidity else None,
            "boiler_room_temp_f": boiler_temp_f,
            "boiler_room_humidity": boiler_humidity,
            "ideal_temperature_f": cfg.ideal_temperature_f,
            "ideal_humidity": cfg.ideal_humidity,
        }
        self._pub(f"{self._prefix}/state/system", payload, retain=True)

    # ------------------------------------------------------------------
    # SwitchBot discovery & state publishing
    # ------------------------------------------------------------------

    @staticmethod
    def _sb_slug(mac_address: str) -> str:
        return normalize_mac(mac_address).replace(":", "").lower()

    def publish_switchbot_discovery(
        self,
        mac_address: str,
        name: str,
        model: Optional[str] = None,
    ) -> None:
        if not self._connected:
            return
        slug = self._sb_slug(mac_address)
        d = self._discovery
        p = self._prefix
        state_topic = f"{p}/switchbot/{slug}/state"
        dev = {
            "identifiers": [f"ventpi_switchbot_{slug}"],
            "connections": [["mac", normalize_mac(mac_address)]],
            "name": name,
            "manufacturer": "SwitchBot",
            "model": model or "SwitchBot Meter",
            "via_device": DEVICE_ID,
            "configuration_url": "https://vent.hh94.xyz",
        }

        sensors = [
            (
                f"{d}/sensor/ventpi_sb_{slug}_temperature/config",
                {
                    "name": "Temperature",
                    "unique_id": f"ventpi_sb_{slug}_temperature",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.temperature_f }}",
                    "device_class": "temperature",
                    "unit_of_measurement": "°F",
                    "state_class": "measurement",
                    "expire_after": 900,
                    "availability_topic": self.avail_topic,
                    "device": dev,
                },
            ),
            (
                f"{d}/sensor/ventpi_sb_{slug}_humidity/config",
                {
                    "name": "Humidity",
                    "unique_id": f"ventpi_sb_{slug}_humidity",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.humidity }}",
                    "device_class": "humidity",
                    "unit_of_measurement": "%",
                    "state_class": "measurement",
                    "expire_after": 900,
                    "availability_topic": self.avail_topic,
                    "device": dev,
                },
            ),
            (
                f"{d}/sensor/ventpi_sb_{slug}_battery/config",
                {
                    "name": "Battery",
                    "unique_id": f"ventpi_sb_{slug}_battery",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.battery if value_json.battery is not none else '' }}",
                    "device_class": "battery",
                    "unit_of_measurement": "%",
                    "state_class": "measurement",
                    "entity_category": "diagnostic",
                    "expire_after": 3600,
                    "availability_topic": self.avail_topic,
                    "device": dev,
                },
            ),
            (
                f"{d}/sensor/ventpi_sb_{slug}_rssi/config",
                {
                    "name": "Signal Strength",
                    "unique_id": f"ventpi_sb_{slug}_rssi",
                    "state_topic": state_topic,
                    "value_template": "{{ value_json.rssi if value_json.rssi is not none else '' }}",
                    "device_class": "signal_strength",
                    "unit_of_measurement": "dBm",
                    "state_class": "measurement",
                    "entity_category": "diagnostic",
                    "expire_after": 900,
                    "availability_topic": self.avail_topic,
                    "device": dev,
                },
            ),
        ]

        for topic, cfg in sensors:
            self._pub(topic, cfg, retain=True)

    def remove_switchbot_discovery(self, mac_address: str) -> None:
        if not self._connected:
            return
        slug = self._sb_slug(mac_address)
        d = self._discovery
        p = self._prefix
        for suffix in ("temperature", "humidity", "battery", "rssi"):
            self._pub(f"{d}/sensor/ventpi_sb_{slug}_{suffix}/config", "", retain=True)
        self._pub(f"{p}/switchbot/{slug}/state", "", retain=True)
        with self._lock:
            self._last_sb_pub.pop(normalize_mac(mac_address), None)

    def publish_switchbot_reading(
        self,
        entry: SwitchBotCacheEntry,
        *,
        force: bool = False,
    ) -> None:
        if not self._connected or entry.temperature_f is None:
            return
        mac = normalize_mac(entry.mac_address)
        now = time.monotonic()
        with self._lock:
            prev = self._last_sb_pub.get(mac)
            if not force and prev is not None:
                prev_ts, prev_t, prev_h, prev_b = prev
                changed = (
                    prev_t != entry.temperature_f
                    or prev_h != entry.humidity
                    or prev_b != entry.battery
                )
                if not changed and (now - prev_ts) < 30.0:
                    return
            self._last_sb_pub[mac] = (now, entry.temperature_f, entry.humidity, entry.battery)

        slug = self._sb_slug(mac)
        payload = {
            "temperature_f": entry.temperature_f,
            "temperature_c": entry.temperature_c,
            "humidity": entry.humidity,
            "battery": entry.battery,
            "rssi": entry.rssi,
            "last_seen": entry.last_seen.isoformat() if entry.last_seen else None,
        }
        self._pub(f"{self._prefix}/switchbot/{slug}/state", payload, retain=True)

    def publish_all_switchbot_states(self) -> None:
        if not self._connected or self._svc.ble_manager is None:
            return
        db = SessionLocal()
        try:
            rows = db.query(ManagedSwitchBot).filter(ManagedSwitchBot.forward_to_ha.is_(True)).all()
        finally:
            db.close()

        for sb in rows:
            entry = self._svc.ble_manager.get_cached(sb.mac_address)
            if entry is not None:
                self.publish_switchbot_reading(entry, force=True)
