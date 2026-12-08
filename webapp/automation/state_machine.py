"""
Ventilation / dehumidification state machine.

Thread-safe sense -> decide -> act cycle with immediate manual override
and immediate return-to-auto support.
"""
from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Optional, Tuple

from webapp.config import AutomationConfig
from webapp.controllers.vent_dehum_controller import VentDehumController
from webapp.sensors.base import SensorReading
from webapp.sensors.registry import SensorRegistry

logger = logging.getLogger("vent_automation")


class VentDehumStateMachine:
    """
    One call to :meth:`update` performs a full sense -> decide -> act cycle.

    Override flags
    --------------
    ``vent_override`` / ``dehum_override``:
        * ``None``  — follow automation logic (default)
        * ``True``  — force the device ON regardless of conditions
        * ``False`` — force the device OFF regardless of conditions
    """

    def __init__(
        self,
        controller: VentDehumController,
        registry: SensorRegistry,
        outdoor_sensor_id: str,
        indoor_sensor_id: str,
        cfg: AutomationConfig,
    ) -> None:
        self.controller = controller
        self.registry = registry
        self.outdoor_sensor_id = outdoor_sensor_id
        self.indoor_sensor_id = indoor_sensor_id
        self.cfg = cfg

        self._lock = threading.RLock()

        # Override flags
        self.vent_override: Optional[bool] = None
        self.dehum_override: Optional[bool] = None

        # Smoothing buffers
        self._aqi_hist: deque = deque(maxlen=cfg.smoothing_samples)
        self._out_hum_hist: deque = deque(maxlen=cfg.smoothing_samples)
        self._out_temp_hist: deque = deque(maxlen=cfg.smoothing_samples)
        self._in_temp_hist: deque = deque(maxlen=cfg.smoothing_samples)
        self._in_hum_hist: deque = deque(maxlen=cfg.smoothing_samples)

        # Rate-limiting
        self._last_vent_change: Optional[datetime] = None
        self._last_dehum_change: Optional[datetime] = None

        # Cycle tracking
        self._limited_mode: bool = False
        self._limited_cycle_start: Optional[datetime] = None
        self._quick_vent_mode: bool = False
        self._quick_vent_start: Optional[datetime] = None

        # Current automation mode + live explanations
        self.automation_mode: str = "auto"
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

    # ------------------------------------------------------------------
    # Immediate manual / auto control helpers (< 1 ms, lock-protected)
    # ------------------------------------------------------------------

    def force_vent(self, state: bool, reason: str) -> Tuple[bool, bool]:
        """Force vent ON/OFF immediately. Returns (new_state, hw_changed)."""
        with self._lock:
            prev = self.controller.get_vent_state()
            self.vent_override = state
            if state:
                self.controller.activate_vent()
            else:
                self.controller.deactivate_vent()
            self._last_vent_change = self._now()
            self.last_vent_reason = reason
            self.last_update_ts = datetime.now(timezone.utc)
            return state, (state != prev)

    def clear_vent_override(self) -> Tuple[bool, bool, str]:
        """Return vent to Auto and immediately apply the last automation decision."""
        with self._lock:
            prev = self.controller.get_vent_state()
            self.vent_override = None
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
        """Force dehumidifier ON/OFF immediately. Returns (new_state, hw_changed)."""
        with self._lock:
            prev = self.controller.get_dehumidifier_state()
            self.dehum_override = state
            if state:
                self.controller.activate_dehumidifier()
            else:
                self.controller.deactivate_dehumidifier()
            self._last_dehum_change = self._now()
            self.last_dehum_reason = reason
            self.last_update_ts = datetime.now(timezone.utc)
            return state, (state != prev)

    def clear_dehum_override(self) -> Tuple[bool, bool, str]:
        """Return dehumidifier to Auto and immediately apply the last automation decision."""
        with self._lock:
            prev = self.controller.get_dehumidifier_state()
            self.dehum_override = None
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

    def update(self) -> Optional[dict]:
        """Run one full automation cycle."""
        # Perform network/GPIO sensor I/O outside the state lock so UI clicks stay instant
        out_reading: Optional[SensorReading] = self.registry.read(self.outdoor_sensor_id)
        if out_reading is None or not out_reading.is_valid:
            err = out_reading.error if out_reading else "sensor not registered"
            logger.error(f"VentSM: Outdoor sensor read failed — {err}")
            return None

        in_reading: Optional[SensorReading] = self.registry.read(self.indoor_sensor_id)

        with self._lock:
            outdoor_aqi = out_reading.values.get("pm25_aqi", 0.0)
            outdoor_hum = out_reading.values.get("humidity", 0.0)
            outdoor_temp = out_reading.values.get("temperature_f", 0.0)

            self._aqi_hist.append(outdoor_aqi)
            self._out_hum_hist.append(outdoor_hum)
            self._out_temp_hist.append(outdoor_temp)

            avg_aqi = self._avg(self._aqi_hist)
            avg_outdoor_hum = self._avg(self._out_hum_hist)
            avg_outdoor_temp = self._avg(self._out_temp_hist)

            if in_reading and in_reading.is_valid:
                self._in_temp_hist.append(in_reading.values.get("temperature_f", 70.0))
                self._in_hum_hist.append(in_reading.values.get("humidity", 40.0))

            if self._in_temp_hist and self._in_hum_hist:
                indoor_temp = self._avg(self._in_temp_hist)
                indoor_hum = self._avg(self._in_hum_hist)
            else:
                indoor_temp = 70.0
                indoor_hum = 40.0
                logger.warning("VentSM: Using fallback indoor values")

            self.avg_aqi = avg_aqi
            self.avg_outdoor_temp_f = avg_outdoor_temp
            self.avg_outdoor_humidity = avg_outdoor_hum
            self.indoor_temp_f = indoor_temp
            self.indoor_humidity = indoor_hum

            logger.info(
                f"VentSM: avg AQI={avg_aqi:.1f}, out hum={avg_outdoor_hum:.1f}%, "
                f"out temp={avg_outdoor_temp:.1f}°F | "
                f"indoor hum={indoor_hum:.1f}%, indoor temp={indoor_temp:.1f}°F"
            )

            cfg = self.cfg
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

            # ---- Vent decision ------------------------------------------
            if avg_aqi > cfg.aqi_threshold:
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
                    vent_reason = "Outdoor temp moves indoor closer to target"
                    self.automation_mode = "auto"
                elif (outdoor_hotter_than_ideal or outdoor_too_cold) and temp_in_range:
                    self._quick_vent_mode = True
                    if self._quick_vent_start is None:
                        self._quick_vent_start = self._now()
                    elapsed = (self._now() - self._quick_vent_start).total_seconds()
                    phase = elapsed % (60 * 60)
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
                        self._limited_cycle_start = self._now()
                    elapsed = (self._now() - self._limited_cycle_start).total_seconds()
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

            # ---- Dehumidifier decision ----------------------------------
            if indoor_hum > cfg.ideal_humidity and indoor_hum > 50:
                if outdoor_cooler_than_ideal:
                    if desired_vent:
                        if temp_would_bring_closer and indoor_warmer_than_ideal:
                            desired_dehum = False
                            dehum_reason = "Venting cooler helpful air — dehum OFF"
                        else:
                            desired_dehum = True
                            dehum_reason = "Venting cooler humid air — compensating"
                    else:
                        desired_dehum = False
                        dehum_reason = "Not venting, outdoor cooler — dehum OFF"
                elif indoor_warmer_than_ideal:
                    if desired_vent:
                        desired_dehum = False
                        dehum_reason = "Venting warmer drier air — dehum OFF"
                    elif indoor_hum > 60:
                        desired_dehum = True
                        dehum_reason = f"Indoor humidity {indoor_hum:.0f}% > 60% — dehum ON"
                    else:
                        desired_dehum = False
                        dehum_reason = f"Indoor humidity {indoor_hum:.0f}% below 60% limit"
                else:
                    desired_dehum = False
                    dehum_reason = "Conditions don't require dehumidification"
            else:
                desired_dehum = False
                dehum_reason = f"Indoor humidity {indoor_hum:.0f}% within target"

            self.last_desired_vent = desired_vent
            self.last_desired_dehum = desired_dehum
            self.last_auto_vent_reason = vent_reason
            self.last_auto_dehum_reason = dehum_reason

            effective_vent = desired_vent if self.vent_override is None else self.vent_override
            effective_dehum = desired_dehum if self.dehum_override is None else self.dehum_override

            if self.vent_override is None:
                self.last_vent_reason = vent_reason
            if self.dehum_override is None:
                self.last_dehum_reason = dehum_reason

            now = self._now()
            current_vent = self.controller.get_vent_state()
            current_dehum = self.controller.get_dehumidifier_state()

            vent_changed = False
            dehum_changed = False

            # AQI overshoot forces vent closed immediately when not overridden
            if self.vent_override is None and avg_aqi > cfg.aqi_threshold and current_vent:
                self.controller.deactivate_vent()
                self._last_vent_change = now
                vent_changed = True
                effective_vent = False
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

            if effective_dehum != current_dehum:
                if self._last_dehum_change is None or (
                    now - self._last_dehum_change
                ).total_seconds() >= cfg.min_change_interval_s:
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
                "vent_override": self.vent_override,
                "dehum_override": self.dehum_override,
            }
