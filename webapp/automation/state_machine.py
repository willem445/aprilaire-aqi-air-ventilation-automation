"""
Ventilation / dehumidification state machine.

Features:
  - Primary indoor climate reference (Office Basement SwitchBot) with
    automatic fallback to the local DHT11 if BLE goes stale/unavailable.
  - Dehumidifier hysteresis (+2.5% ON / -2.0% OFF around ideal_humidity)
    and 5-minute compressor short-cycle protection.
  - Automatic 4-hour expiry on manual overrides + emergency AQI > 100
    smoke cutoff that overrides Force ON immediately.
  - Thread-safe instant manual / return-to-auto actuation.
"""
from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Optional, Tuple

from webapp.config import AutomationConfig, FALLBACK_INDOOR_SENSOR_ID
from webapp.controllers.vent_dehum_controller import VentDehumController
from webapp.sensors.base import SensorReading
from webapp.sensors.registry import SensorRegistry

logger = logging.getLogger("vent_automation")


def _fmt_duration(seconds: float) -> str:
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m = rem // 60
    if h > 0:
        return f"{h}h {m}m"
    return f"{max(1, m)}m"


class VentDehumStateMachine:
    """Thread-safe sense -> decide -> act controller for Vent & Dehumidifier."""

    def __init__(
        self,
        controller: VentDehumController,
        registry: SensorRegistry,
        outdoor_sensor_id: str,
        indoor_sensor_id: str,
        cfg: AutomationConfig,
        fallback_indoor_sensor_id: str = FALLBACK_INDOOR_SENSOR_ID,
    ) -> None:
        self.controller = controller
        self.registry = registry
        self.outdoor_sensor_id = outdoor_sensor_id
        self.indoor_sensor_id = indoor_sensor_id
        self.fallback_indoor_sensor_id = fallback_indoor_sensor_id
        self.cfg = cfg

        self._lock = threading.RLock()

        # Override flags + timestamps for auto-expiry
        self.vent_override: Optional[bool] = None
        self.dehum_override: Optional[bool] = None
        self._vent_override_since: Optional[datetime] = None
        self._dehum_override_since: Optional[datetime] = None
        self._vent_override_base_reason: str = ""
        self._dehum_override_base_reason: str = ""

        # Smoothing buffers
        self._aqi_hist: deque = deque(maxlen=cfg.smoothing_samples)
        self._out_hum_hist: deque = deque(maxlen=cfg.smoothing_samples)
        self._out_temp_hist: deque = deque(maxlen=cfg.smoothing_samples)
        self._in_temp_hist: deque = deque(maxlen=cfg.smoothing_samples)
        self._in_hum_hist: deque = deque(maxlen=cfg.smoothing_samples)
        self._last_indoor_source_id: Optional[str] = None

        # Rate-limiting
        self._last_vent_change: Optional[datetime] = None
        self._last_dehum_change: Optional[datetime] = None

        # Cycle tracking
        self._limited_mode: bool = False
        self._limited_cycle_start: Optional[datetime] = None
        self._quick_vent_mode: bool = False
        self._quick_vent_start: Optional[datetime] = None

        # Live status & explanations
        self.automation_mode: str = "auto"
        self.active_indoor_source: str = "Starting…"
        self.last_desired_vent: bool = False
        self.last_desired_dehum: bool = False
        self.last_auto_vent_reason: str = "Waiting for first sensor cycle"
        self.last_auto_dehum_reason: str = "Waiting for first sensor cycle"
        self.last_vent_reason: str = "Waiting for first sensor cycle"
        self.last_dehum_reason: str = "Waiting for first sensor cycle"
        self.last_update_ts: Optional[datetime] = None

        # Latest smoothed values
        self.avg_aqi: Optional[float] = None
        self.avg_outdoor_temp_f: Optional[float] = None
        self.avg_outdoor_humidity: Optional[float] = None
        self.indoor_temp_f: Optional[float] = None
        self.indoor_humidity: Optional[float] = None

    @staticmethod
    def _now() -> datetime:
        return datetime.now()

    @staticmethod
    def _avg(d: deque) -> float:
        return sum(d) / len(d) if d else 0.0

    def _override_remaining(self, since: Optional[datetime]) -> Optional[int]:
        if since is None or self.cfg.override_timeout_s <= 0:
            return None
        rem = self.cfg.override_timeout_s - (self._now() - since).total_seconds()
        return max(0, int(rem))

    def vent_override_remaining_s(self) -> Optional[int]:
        with self._lock:
            if self.vent_override is None:
                return None
            return self._override_remaining(self._vent_override_since)

    def dehum_override_remaining_s(self) -> Optional[int]:
        with self._lock:
            if self.dehum_override is None:
                return None
            return self._override_remaining(self._dehum_override_since)

    def set_indoor_sensor(self, sensor_id: str) -> None:
        with self._lock:
            self.indoor_sensor_id = sensor_id
            self.cfg.indoor_sensor_id = sensor_id
            self._in_temp_hist.clear()
            self._in_hum_hist.clear()
            self._last_indoor_source_id = None
            logger.info("VentSM: primary indoor sensor set to %s", sensor_id)

    # ------------------------------------------------------------------
    # Immediate manual / auto control helpers (< 1 ms, lock-protected)
    # ------------------------------------------------------------------

    def force_vent(self, state: bool, reason: str) -> Tuple[bool, bool]:
        with self._lock:
            prev = self.controller.get_vent_state()
            self.vent_override = state
            self._vent_override_since = self._now()
            self._vent_override_base_reason = reason
            if state:
                self.controller.activate_vent()
            else:
                self.controller.deactivate_vent()
            self._last_vent_change = self._now()
            rem = self._override_remaining(self._vent_override_since)
            self.last_vent_reason = f"{reason} ({_fmt_duration(rem)} left)" if rem else reason
            self.last_update_ts = datetime.now(timezone.utc)
            return state, (state != prev)

    def clear_vent_override(self) -> Tuple[bool, bool, str]:
        with self._lock:
            prev = self.controller.get_vent_state()
            self.vent_override = None
            self._vent_override_since = None
            self._vent_override_base_reason = ""
            self._last_vent_change = None
            target = self.last_desired_vent
            if target != prev:
                if target:
                    self.controller.activate_vent()
                else:
                    self.controller.deactivate_vent()
                self._last_vent_change = self._now()
            self.last_vent_reason = self.last_auto_vent_reason
            self.last_update_ts = datetime.now(timezone.utc)
            return target, (target != prev), self.last_vent_reason

    def force_dehum(self, state: bool, reason: str) -> Tuple[bool, bool]:
        with self._lock:
            prev = self.controller.get_dehumidifier_state()
            self.dehum_override = state
            self._dehum_override_since = self._now()
            self._dehum_override_base_reason = reason
            if state:
                self.controller.activate_dehumidifier()
            else:
                self.controller.deactivate_dehumidifier()
            self._last_dehum_change = self._now()
            rem = self._override_remaining(self._dehum_override_since)
            self.last_dehum_reason = f"{reason} ({_fmt_duration(rem)} left)" if rem else reason
            self.last_update_ts = datetime.now(timezone.utc)
            return state, (state != prev)

    def clear_dehum_override(self) -> Tuple[bool, bool, str]:
        with self._lock:
            prev = self.controller.get_dehumidifier_state()
            self.dehum_override = None
            self._dehum_override_since = None
            self._dehum_override_base_reason = ""
            self._last_dehum_change = None
            target = self.last_desired_dehum
            if target != prev:
                if target:
                    self.controller.activate_dehumidifier()
                else:
                    self.controller.deactivate_dehumidifier()
                self._last_dehum_change = self._now()
            self.last_dehum_reason = self.last_auto_dehum_reason
            self.last_update_ts = datetime.now(timezone.utc)
            return target, (target != prev), self.last_dehum_reason

    # ------------------------------------------------------------------
    # Main scheduled update
    # ------------------------------------------------------------------

    def _read_indoor_with_fallback(self) -> Tuple[Optional[SensorReading], str, str]:
        """
        Read primary indoor sensor (e.g. Office Basement SwitchBot).
        Falls back to DHT11 if missing, invalid, or stale.
        """
        primary_id = self.cfg.indoor_sensor_id or self.indoor_sensor_id
        if primary_id and primary_id != self.fallback_indoor_sensor_id:
            r = self.registry.read(primary_id)
            if (
                r is not None
                and r.is_valid
                and not r.metadata.get("stale", False)
                and "temperature_f" in r.values
                and "humidity" in r.values
            ):
                return r, primary_id, r.sensor_name

        fb = self.registry.read(self.fallback_indoor_sensor_id)
        if fb is not None and fb.is_valid:
            label = (
                f"{fb.sensor_name} (fallback)"
                if primary_id and primary_id != self.fallback_indoor_sensor_id
                else fb.sensor_name
            )
            return fb, self.fallback_indoor_sensor_id, label

        return None, "fallback", "Fallback defaults"

    def update(self) -> Optional[dict]:
        """Run one full automation cycle."""
        out_reading: Optional[SensorReading] = self.registry.read(self.outdoor_sensor_id)
        if out_reading is None or not out_reading.is_valid:
            err = out_reading.error if out_reading else "sensor not registered"
            logger.error(f"VentSM: Outdoor sensor read failed — {err}")
            return None

        in_reading, in_src_id, in_src_name = self._read_indoor_with_fallback()

        with self._lock:
            now = self._now()
            cfg = self.cfg

            # Check manual override auto-expiry
            if self.vent_override is not None and cfg.override_timeout_s > 0:
                rem = self._override_remaining(self._vent_override_since)
                if rem == 0:
                    logger.info("VentSM: Vent manual override expired — returning to Auto")
                    self.vent_override = None
                    self._vent_override_since = None
                    self._vent_override_base_reason = ""
                    self._last_vent_change = None

            if self.dehum_override is not None and cfg.override_timeout_s > 0:
                rem = self._override_remaining(self._dehum_override_since)
                if rem == 0:
                    logger.info("VentSM: Dehumidifier manual override expired — returning to Auto")
                    self.dehum_override = None
                    self._dehum_override_since = None
                    self._dehum_override_base_reason = ""
                    self._last_dehum_change = None

            outdoor_aqi = out_reading.values.get("pm25_aqi", 0.0)
            outdoor_hum = out_reading.values.get("humidity", 0.0)
            outdoor_temp = out_reading.values.get("temperature_f", 0.0)

            self._aqi_hist.append(outdoor_aqi)
            self._out_hum_hist.append(outdoor_hum)
            self._out_temp_hist.append(outdoor_temp)

            avg_aqi = self._avg(self._aqi_hist)
            avg_outdoor_hum = self._avg(self._out_hum_hist)
            avg_outdoor_temp = self._avg(self._out_temp_hist)

            # Clear indoor smoothing window if source changed (e.g., fallback <-> Office Basement)
            if in_src_id != self._last_indoor_source_id:
                self._in_temp_hist.clear()
                self._in_hum_hist.clear()
                self._last_indoor_source_id = in_src_id
            self.active_indoor_source = in_src_name

            if in_reading and in_reading.is_valid:
                self._in_temp_hist.append(in_reading.values.get("temperature_f", 70.0))
                self._in_hum_hist.append(in_reading.values.get("humidity", 40.0))

            has_valid_indoor = bool(self._in_temp_hist and self._in_hum_hist)
            if has_valid_indoor:
                indoor_temp = self._avg(self._in_temp_hist)
                indoor_hum = self._avg(self._in_hum_hist)
            else:
                indoor_temp = 70.0
                indoor_hum = 40.0
                logger.warning("VentSM: No valid indoor sensor yet — holding dehum OFF")

            self.avg_aqi = avg_aqi
            self.avg_outdoor_temp_f = avg_outdoor_temp
            self.avg_outdoor_humidity = avg_outdoor_hum
            self.indoor_temp_f = indoor_temp
            self.indoor_humidity = indoor_hum

            logger.info(
                "VentSM [%s]: AQI=%.1f out=%.1f°F/%.0f%% | in=%.1f°F/%.0f%%",
                in_src_name, avg_aqi, avg_outdoor_temp, avg_outdoor_hum, indoor_temp, indoor_hum,
            )

            temp_in_range = cfg.min_outdoor_temp_f <= avg_outdoor_temp <= cfg.max_outdoor_temp_f
            temp_would_bring_closer = (
                abs(avg_outdoor_temp - cfg.ideal_temperature_f)
                < abs(indoor_temp - cfg.ideal_temperature_f)
            )
            outdoor_cooler_than_ideal = avg_outdoor_temp < cfg.ideal_temperature_f
            outdoor_too_cold = avg_outdoor_temp < (cfg.ideal_temperature_f - 15)
            indoor_warmer_than_ideal = indoor_temp > cfg.ideal_temperature_f
            outdoor_hotter_than_ideal = avg_outdoor_temp > cfg.ideal_temperature_f

            desired_vent = False
            desired_dehum = False
            vent_reason = ""
            dehum_reason = ""

            current_vent = self.controller.get_vent_state()
            current_dehum = self.controller.get_dehumidifier_state()

            # ---- Vent decision ------------------------------------------
            emergency_smoke = avg_aqi > cfg.emergency_aqi_threshold
            if emergency_smoke:
                desired_vent = False
                vent_reason = f"Emergency AQI {avg_aqi:.0f} > {cfg.emergency_aqi_threshold} — vent CLOSED"
                self.automation_mode = "aqi_emergency"
            elif avg_aqi > cfg.aqi_threshold:
                desired_vent = False
                vent_reason = f"AQI {avg_aqi:.0f} > threshold {cfg.aqi_threshold}"
                self.automation_mode = "aqi_block"
            elif not temp_in_range:
                desired_vent = False
                vent_reason = f"Outdoor {avg_outdoor_temp:.1f}°F outside {cfg.min_outdoor_temp_f:.0f}–{cfg.max_outdoor_temp_f:.0f}°F"
                self.automation_mode = "temp_block"
            elif avg_outdoor_hum > cfg.max_outdoor_humidity:
                desired_vent = False
                vent_reason = f"Outdoor humidity {avg_outdoor_hum:.0f}% > max {cfg.max_outdoor_humidity:.0f}%"
                self.automation_mode = "humidity_block"
            else:
                if temp_would_bring_closer:
                    self._limited_mode = False
                    self._limited_cycle_start = None
                    self._quick_vent_mode = False
                    self._quick_vent_start = None
                    desired_vent = True
                    vent_reason = f"Outdoor {avg_outdoor_temp:.0f}°F moves {in_src_name} closer to {cfg.ideal_temperature_f:.0f}°F"
                    self.automation_mode = "auto"
                elif (outdoor_hotter_than_ideal or outdoor_too_cold) and temp_in_range:
                    self._quick_vent_mode = True
                    if self._quick_vent_start is None:
                        self._quick_vent_start = now
                    elapsed = (now - self._quick_vent_start).total_seconds()
                    phase = elapsed % 3600
                    if phase < cfg.quick_vent_s:
                        rem = int((cfg.quick_vent_s - phase) / 60) + 1
                        desired_vent = True
                        vent_reason = f"Quick-vent cycle — ON ({rem}m left)"
                        self.automation_mode = "quick"
                    else:
                        rem = int((3600 - phase) / 60) + 1
                        desired_vent = False
                        vent_reason = f"Quick-vent cycle — OFF (next in {rem}m)"
                        self.automation_mode = "quick"
                else:
                    self._limited_mode = True
                    if self._limited_cycle_start is None:
                        self._limited_cycle_start = now
                    elapsed = (now - self._limited_cycle_start).total_seconds()
                    cycle_len = cfg.limited_on_s + cfg.limited_off_s
                    phase = elapsed % cycle_len
                    if phase < cfg.limited_on_s:
                        rem = int((cfg.limited_on_s - phase) / 60) + 1
                        desired_vent = True
                        vent_reason = f"Limited cycle — ON ({rem}m left)"
                        self.automation_mode = "limited"
                    else:
                        rem = int((cycle_len - phase) / 60) + 1
                        desired_vent = False
                        vent_reason = f"Limited cycle — OFF (next in {rem}m)"
                        self.automation_mode = "limited"

            # ---- Dehumidifier decision (with hysteresis around ideal_humidity) ----
            on_thresh = cfg.ideal_humidity + cfg.dehum_hysteresis_on
            off_thresh = max(15.0, cfg.ideal_humidity - cfg.dehum_hysteresis_off)
            high_hum_force = max(on_thresh + 2.5, cfg.vent_with_dehum_humidity_threshold)

            if not has_valid_indoor:
                desired_dehum = False
                dehum_reason = "Waiting for valid indoor sensor reading"
            elif current_dehum:
                # Hysteresis hold: stay ON until humidity drops to off_thresh
                if indoor_hum > off_thresh:
                    desired_dehum = True
                    dehum_reason = f"{in_src_name} {indoor_hum:.0f}% > stop target {off_thresh:.0f}% — running"
                else:
                    desired_dehum = False
                    dehum_reason = f"{in_src_name} {indoor_hum:.0f}% reached target ({off_thresh:.0f}%)"
            else:
                if indoor_hum >= on_thresh:
                    venting_helpful_cool = (
                        desired_vent
                        and outdoor_cooler_than_ideal
                        and temp_would_bring_closer
                        and indoor_warmer_than_ideal
                    )
                    venting_drier_air = desired_vent and (avg_outdoor_hum < indoor_hum - 5.0)
                    if (venting_helpful_cool or venting_drier_air) and indoor_hum < high_hum_force:
                        desired_dehum = False
                        dehum_reason = f"Venting drier/cooler air ({indoor_hum:.0f}% < {high_hum_force:.0f}%) — dehum OFF"
                    else:
                        desired_dehum = True
                        dehum_reason = f"{in_src_name} {indoor_hum:.0f}% >= start target {on_thresh:.0f}% — dehum ON"
                else:
                    desired_dehum = False
                    dehum_reason = f"{in_src_name} {indoor_hum:.0f}% within target ({cfg.ideal_humidity:.0f}%)"

            self.last_desired_vent = desired_vent
            self.last_desired_dehum = desired_dehum
            self.last_auto_vent_reason = vent_reason
            self.last_auto_dehum_reason = dehum_reason

            # Emergency smoke safety overrides manual Force ON!
            if emergency_smoke and self.vent_override is True:
                logger.warning("VentSM: Emergency AQI %.0f > %d — cancelling manual Vent Force ON!", avg_aqi, cfg.emergency_aqi_threshold)
                self.vent_override = None
                self._vent_override_since = None
                self._vent_override_base_reason = ""
                vent_reason = f"Emergency AQI {avg_aqi:.0f} > {cfg.emergency_aqi_threshold} — Force ON cancelled"
                self.last_auto_vent_reason = vent_reason

            effective_vent = desired_vent if self.vent_override is None else self.vent_override
            effective_dehum = desired_dehum if self.dehum_override is None else self.dehum_override

            if self.vent_override is None:
                self.last_vent_reason = vent_reason
            else:
                rem = self._override_remaining(self._vent_override_since)
                base = self._vent_override_base_reason or f"Manual override — forced {'ON' if self.vent_override else 'OFF'}"
                self.last_vent_reason = f"{base} ({_fmt_duration(rem)} left)" if rem else base

            if self.dehum_override is None:
                self.last_dehum_reason = dehum_reason
            else:
                rem = self._override_remaining(self._dehum_override_since)
                base = self._dehum_override_base_reason or f"Manual override — forced {'ON' if self.dehum_override else 'OFF'}"
                self.last_dehum_reason = f"{base} ({_fmt_duration(rem)} left)" if rem else base

            vent_changed = False
            dehum_changed = False

            # Immediate AQI shutdown (no debounce)
            if (emergency_smoke or (self.vent_override is None and avg_aqi > cfg.aqi_threshold)) and current_vent:
                self.controller.deactivate_vent()
                self._last_vent_change = now
                vent_changed = True
            elif effective_vent != current_vent:
                if self._last_vent_change is None or (
                    now - self._last_vent_change
                ).total_seconds() >= cfg.min_change_interval_s:
                    if effective_vent:
                        self.controller.activate_vent()
                    else:
                        self.controller.deactivate_vent()
                    self._last_vent_change = now
                    vent_changed = True

            # Dehumidifier uses 5-minute compressor short-cycle protection
            if effective_dehum != current_dehum:
                if self._last_dehum_change is None or (
                    now - self._last_dehum_change
                ).total_seconds() >= cfg.min_dehum_change_interval_s:
                    if effective_dehum:
                        self.controller.activate_dehumidifier()
                    else:
                        self.controller.deactivate_dehumidifier()
                    self._last_dehum_change = now
                    dehum_changed = True

            self.last_update_ts = datetime.now(timezone.utc)
            actual_vent = self.controller.get_vent_state()
            actual_dehum = self.controller.get_dehumidifier_state()

            return {
                "desired_vent": desired_vent,
                "desired_dehum": desired_dehum,
                "effective_vent": actual_vent,
                "effective_dehum": actual_dehum,
                "vent_changed": vent_changed,
                "dehum_changed": dehum_changed,
                "vent_reason": self.last_vent_reason,
                "dehum_reason": self.last_dehum_reason,
                "automation_mode": self.automation_mode,
                "avg_aqi": avg_aqi,
                "avg_outdoor_temp_f": avg_outdoor_temp,
                "avg_outdoor_humidity": avg_outdoor_hum,
                "indoor_temp_f": indoor_temp,
                "indoor_humidity": indoor_hum,
                "indoor_source": self.active_indoor_source,
                "vent_override": self.vent_override,
                "dehum_override": self.dehum_override,
            }
