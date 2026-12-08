"""
SwitchBot Bluetooth Low Energy (BLE) passive/duty-cycled scanner and BaseSensor.

Decodes SwitchBot Meter, Meter Plus, Outdoor Meter, and Meter Pro BLE
advertisements (service UUID 0xFD3D and Woan manufacturer ID 0x0969) without
pairing or requiring a SwitchBot Hub.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from webapp.config import (
    SWITCHBOT_SCAN_OFF_S,
    SWITCHBOT_SCAN_ON_S,
    SWITCHBOT_STALE_SECONDS,
)
from webapp.sensors.base import BaseSensor, SensorReading

logger = logging.getLogger("vent_automation")

SWITCHBOT_SERVICE_UUID = "0000fd3d-0000-1000-8000-00805f9b34fb"
SWITCHBOT_MANUFACTURER_ID = 0x0969  # Woan Technology (SwitchBot)

SWITCHBOT_MODELS: Dict[int, str] = {
    0x54: "SwitchBot Meter",
    0x69: "SwitchBot Meter Plus",
    0x77: "SwitchBot Outdoor Meter",
    0x34: "SwitchBot Meter Pro",
    0x35: "SwitchBot Meter Pro (CO2)",
}

_MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def normalize_mac(mac: str) -> str:
    """Validate and normalize a Bluetooth MAC address to AA:BB:CC:DD:EE:FF."""
    cleaned = mac.strip().upper().replace("-", ":")
    if not _MAC_RE.match(cleaned):
        raise ValueError(f"Invalid Bluetooth MAC address: {mac!r}")
    return cleaned


def make_switchbot_sensor_id(mac: str) -> str:
    """Build a stable sensor_id slug from a SwitchBot MAC address."""
    norm = normalize_mac(mac)
    return f"switchbot_{norm.replace(':', '').lower()}"


@dataclass
class SwitchBotCacheEntry:
    mac_address: str
    model: str = "SwitchBot Meter"
    temperature_c: Optional[float] = None
    temperature_f: Optional[float] = None
    humidity: Optional[int] = None
    battery: Optional[int] = None
    rssi: Optional[int] = None
    last_seen: Optional[datetime] = None

    def age_seconds(self) -> Optional[float]:
        if self.last_seen is None:
            return None
        return max(0.0, (datetime.now(timezone.utc) - self.last_seen).total_seconds())

    def to_dict(self) -> Dict[str, Any]:
        age = self.age_seconds()
        return {
            "mac_address": self.mac_address,
            "model": self.model,
            "temperature_c": self.temperature_c,
            "temperature_f": self.temperature_f,
            "humidity": self.humidity,
            "battery": self.battery,
            "rssi": self.rssi,
            "last_seen": self.last_seen.isoformat() if self.last_seen else None,
            "age_seconds": round(age, 1) if age is not None else None,
        }


def parse_switchbot_advertisement(
    mac: str,
    rssi: Optional[int],
    manufacturer_data: Dict[int, bytes],
    service_data: Dict[str, bytes],
    existing: Optional[SwitchBotCacheEntry] = None,
) -> Optional[SwitchBotCacheEntry]:
    """
    Decode SwitchBot thermometer/hygrometer BLE advertisement data.

    Merges with *existing* so fields sent in alternating packets (e.g., battery
    and model byte in 0xFD3D vs temp/humidity in 0x0969) are preserved.
    Returns None if this advertisement is not a SwitchBot meter.
    """
    sdata = None
    for k, v in service_data.items():
        if k.lower() == SWITCHBOT_SERVICE_UUID or k.lower().endswith("fd3d"):
            sdata = v
            break
    mdata = manufacturer_data.get(SWITCHBOT_MANUFACTURER_ID)

    if sdata is None and mdata is None:
        return None

    model = existing.model if existing else "SwitchBot Meter"
    battery = existing.battery if existing else None
    temp_c = existing.temperature_c if existing else None
    temp_f = existing.temperature_f if existing else None
    humidity = existing.humidity if existing else None
    is_meter = existing is not None

    # 1. Service Data (0xFD3D): model byte, battery, and (on Meter / Meter Plus) temp & humidity
    if sdata and len(sdata) >= 3:
        device_type = sdata[0] & 0x7F
        if device_type in SWITCHBOT_MODELS:
            model = SWITCHBOT_MODELS[device_type]
            is_meter = True
            batt_val = sdata[2] & 0x7F
            if 0 <= batt_val <= 100:
                battery = batt_val
            if len(sdata) >= 6 and device_type in (0x54, 0x69):
                dec = (sdata[3] & 0x0F) * 0.1
                whole = sdata[4] & 0x7F
                sign = 1.0 if (sdata[4] & 0x80) else -1.0
                cand_c = round(sign * (whole + dec), 1)
                cand_h = sdata[5] & 0x7F
                if -40.0 <= cand_c <= 85.0 and 0 <= cand_h <= 100:
                    temp_c = cand_c
                    temp_f = round(cand_c * 9.0 / 5.0 + 32.0, 1)
                    humidity = cand_h
        elif not is_meter and mdata is None:
            return None

    # 2. Manufacturer Data (0x0969): temp & humidity on Meter, Meter Plus, Outdoor Meter, Meter Pro
    if mdata and len(mdata) >= 11:
        dec = (mdata[8] & 0x0F) * 0.1
        whole = mdata[9] & 0x7F
        sign = 1.0 if (mdata[9] & 0x80) else -1.0
        cand_c = round(sign * (whole + dec), 1)
        cand_h = mdata[10] & 0x7F
        if -40.0 <= cand_c <= 85.0 and 0 <= cand_h <= 100:
            is_meter = True
            temp_c = cand_c
            temp_f = round(cand_c * 9.0 / 5.0 + 32.0, 1)
            humidity = cand_h

    if not is_meter or temp_c is None:
        return None

    return SwitchBotCacheEntry(
        mac_address=normalize_mac(mac),
        model=model,
        temperature_c=temp_c,
        temperature_f=temp_f,
        humidity=humidity,
        battery=battery,
        rssi=rssi if rssi is not None else (existing.rssi if existing else None),
        last_seen=datetime.now(timezone.utc),
    )


class SwitchBotBLEManager:
    """
    Background BLE scanner for SwitchBot meters.

    Runs a gentle duty-cycled BleakScanner loop (scan on -> sleep off) in a
    dedicated daemon thread to minimize 2.4 GHz Wi-Fi/BT contention on the
    Raspberry Pi Zero 2 W while keeping sensor data fresh.
    """

    def __init__(
        self,
        scan_on_s: float = SWITCHBOT_SCAN_ON_S,
        scan_off_s: float = SWITCHBOT_SCAN_OFF_S,
    ) -> None:
        self._scan_on_s = scan_on_s
        self._scan_off_s = scan_off_s
        self._cache: Dict[str, SwitchBotCacheEntry] = {}
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._on_update: Optional[Callable[[SwitchBotCacheEntry], None]] = None
        self._available: bool = False
        self._last_error: Optional[str] = None
        self._scanning_now: bool = False

    def set_on_update(self, callback: Optional[Callable[[SwitchBotCacheEntry], None]]) -> None:
        self._on_update = callback

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    @property
    def is_scanning(self) -> bool:
        return self._scanning_now

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._run_thread,
            name="switchbot-ble-scanner",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "SwitchBotBLEManager: started (scan=%.0fs on / %.0fs off)",
            self._scan_on_s,
            self._scan_off_s,
        )

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        logger.info("SwitchBotBLEManager: stopped")

    def trigger_scan_and_wait(self, wait_s: float = 8.0) -> List[SwitchBotCacheEntry]:
        """Wake the scanner immediately if sleeping and wait briefly for advertisements."""
        self._wake_event.set()
        deadline = time.monotonic() + max(1.0, min(wait_s, 15.0))
        while time.monotonic() < deadline and not self._stop_event.is_set():
            time.sleep(0.25)
        return self.list_nearby()

    def get_cached(self, mac: str) -> Optional[SwitchBotCacheEntry]:
        norm = normalize_mac(mac)
        with self._lock:
            return self._cache.get(norm)

    def list_nearby(self, max_age_s: float = 1800.0) -> List[SwitchBotCacheEntry]:
        with self._lock:
            entries = list(self._cache.values())
        result = []
        for entry in entries:
            age = entry.age_seconds()
            if age is None or age <= max_age_s:
                result.append(entry)
        result.sort(key=lambda e: e.mac_address)
        return result

    def _run_thread(self) -> None:
        try:
            import bleak  # noqa: F401, PLC0415
            self._available = True
        except ImportError as exc:
            self._available = False
            self._last_error = f"bleak not installed: {exc}"
            logger.warning("SwitchBotBLEManager: %s", self._last_error)
            return

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._scan_loop())
        finally:
            loop.close()

    async def _scan_loop(self) -> None:
        from bleak import BleakScanner  # noqa: PLC0415

        def _on_detect(device, adv) -> None:
            try:
                norm_mac = normalize_mac(device.address)
            except ValueError:
                return
            with self._lock:
                existing = self._cache.get(norm_mac)
                parsed = parse_switchbot_advertisement(
                    mac=norm_mac,
                    rssi=getattr(adv, "rssi", None),
                    manufacturer_data=dict(adv.manufacturer_data or {}),
                    service_data=dict(adv.service_data or {}),
                    existing=existing,
                )
                if parsed is None:
                    return
                self._cache[norm_mac] = parsed
            if self._on_update:
                try:
                    self._on_update(parsed)
                except Exception:  # noqa: BLE001
                    logger.exception("SwitchBotBLEManager: on_update callback failed")

        while not self._stop_event.is_set():
            self._wake_event.clear()
            scanner = None
            try:
                scanner = BleakScanner(detection_callback=_on_detect)
                self._scanning_now = True
                await scanner.start()
                self._last_error = None
                end_time = time.monotonic() + self._scan_on_s
                while time.monotonic() < end_time and not self._stop_event.is_set():
                    await asyncio.sleep(0.5)
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)
                logger.warning("SwitchBotBLEManager: scan error: %s", exc)
            finally:
                self._scanning_now = False
                if scanner is not None:
                    try:
                        await scanner.stop()
                    except Exception:  # noqa: BLE001
                        pass

            sleep_end = time.monotonic() + self._scan_off_s
            while (
                time.monotonic() < sleep_end
                and not self._stop_event.is_set()
                and not self._wake_event.is_set()
            ):
                await asyncio.sleep(0.25)


class SwitchBotSensor(BaseSensor):
    """
    BaseSensor adapter for a managed SwitchBot BLE thermometer/hygrometer.
    """

    def __init__(
        self,
        sensor_id: str,
        name: str,
        mac_address: str,
        ble_manager: SwitchBotBLEManager,
        model: Optional[str] = None,
        forward_to_ha: bool = True,
        stale_seconds: int = SWITCHBOT_STALE_SECONDS,
    ) -> None:
        super().__init__(sensor_id=sensor_id, name=name, sensor_type="switchbot_ble")
        self.mac_address = normalize_mac(mac_address)
        self.ble_manager = ble_manager
        self.model = model or "SwitchBot Meter"
        self.forward_to_ha = forward_to_ha
        self._stale_seconds = stale_seconds

    def get_schema(self) -> Dict[str, str]:
        return {
            "temperature_f": "°F",
            "humidity": "%",
            "battery": "%",
            "rssi": "dBm",
        }

    def read(self) -> SensorReading:
        entry = self.ble_manager.get_cached(self.mac_address)
        if entry is None or entry.temperature_f is None:
            return self._make_error_reading(
                f"Waiting for BLE broadcast from {self.mac_address}"
            )

        self.model = entry.model or self.model
        age = entry.age_seconds()
        is_stale = age is not None and age > self._stale_seconds

        values: Dict[str, float] = {}
        if entry.temperature_f is not None:
            values["temperature_f"] = float(entry.temperature_f)
        if entry.humidity is not None:
            values["humidity"] = float(entry.humidity)
        if entry.battery is not None:
            values["battery"] = float(entry.battery)
        if entry.rssi is not None:
            values["rssi"] = float(entry.rssi)

        return self._make_reading(
            values=values,
            metadata={
                "mac_address": self.mac_address,
                "model": self.model,
                "stale": is_stale,
                "age_seconds": round(age, 1) if age is not None else None,
                "forward_to_ha": self.forward_to_ha,
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        d = super().to_dict()
        d["mac_address"] = self.mac_address
        d["model"] = self.model
        d["forward_to_ha"] = self.forward_to_ha
        return d
