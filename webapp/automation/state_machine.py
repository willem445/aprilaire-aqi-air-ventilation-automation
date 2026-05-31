"""
Ventilation / dehumidification state machine.

Identical logic to the original automate_vent_pi.py but:
  - Sensors are looked up via the SensorRegistry rather than injected directly.
  - vent_override / dehum_override flags let the web UI force a state.
  - Every state change is persisted to the database via the provided DB session.
  - The automation_mode string is tracked so the dashboard can display it.
"""
from __future__ import annotations

import logging
from collections import deque
from datetime import datetime
from typing import Optional

from webapp.config import AutomationConfig
from webapp.controllers.vent_dehum_controller import VentDehumController
from webapp.sensors.base import SensorReading
from webapp.sensors.registry import SensorRegistry

logger = logging.getLogger("vent_automation")


class VentDehumStateMachine:
    """
    One call to :meth:`update` performs a full sense → decide → act cycle.

    Override flags
    --------------
    ``vent_override`` / ``dehum_override``:
        * ``None``  — follow automation logic (default)
        * ``True``  — force the device ON regardless of conditions
        * ``False`` — force the device OFF regardless of conditions

    The automation logic still runs every cycle so sensor data is always
    recorded; overrides only affect the final command sent to the controller.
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

        # Override flags (set by the API)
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

        # Current automation mode label (for the dashboard)
        self.automation_mode: str = "auto"

        # Latest smoothed values (exposed for the API)
        self.avg_aqi: float = 0.0
        self.avg_outdoor_temp_f: float = 0.0
        self.avg_outdoor_humidity: float = 0.0
        self.indoor_temp_f: float = 0.0
        self.indoor_humidity: float = 0.0

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _now() -> datetime:
        return datetime.now()

    @staticmethod
    def _avg(d: deque) -> float:
        return sum(d) / len(d) if d else 0.0

    # ------------------------------------------------------------------
    # Main update
    # ------------------------------------------------------------------

    def update(self) -> Optional[dict]:
        """
        Run one full automation cycle.

        Returns a dict with the decided states and reason strings, or None
        if a critical sensor read failed.
        """
        # ---- Read outdoor sensor ----------------------------------------
        out_reading: Optional[SensorReading] = self.registry.read(self.outdoor_sensor_id)
        if out_reading is None or not out_reading.is_valid:
            err = out_reading.error if out_reading else "sensor not registered"
            logger.error(f"VentSM: Outdoor sensor read failed — {err}")
            return None

        outdoor_aqi = out_reading.values.get("pm25_aqi", 0.0)
        outdoor_hum = out_reading.values.get("humidity", 0.0)
        outdoor_temp = out_reading.values.get("temperature_f", 0.0)

        self._aqi_hist.append(outdoor_aqi)
        self._out_hum_hist.append(outdoor_hum)
        self._out_temp_hist.append(outdoor_temp)

        avg_aqi = self._avg(self._aqi_hist)
        avg_outdoor_hum = self._avg(self._out_hum_hist)
        avg_outdoor_temp = self._avg(self._out_temp_hist)

        # ---- Read indoor sensor -----------------------------------------
        in_reading: Optional[SensorReading] = self.registry.read(self.indoor_sensor_id)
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

        # Store for API access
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

        # ---- Evaluate conditions ----------------------------------------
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

        # ---- Vent decision ----------------------------------------------
        if avg_aqi > cfg.aqi_threshold:
            desired_vent = False
            vent_reason = f"AQI {avg_aqi:.0f} > threshold {cfg.aqi_threshold}"
            self.automation_mode = "aqi_block"
        elif not temp_in_range:
            desired_vent = False
            vent_reason = f"Outdoor temp {avg_outdoor_temp:.1f}°F outside allowed range"
            self.automation_mode = "temp_block"
        elif avg_outdoor_hum > cfg.max_outdoor_humidity:
            desired_vent = False
            vent_reason = f"Outdoor humidity {avg_outdoor_hum:.1f}% > max {cfg.max_outdoor_humidity}%"
            self.automation_mode = "humidity_block"
        else:
            if temp_would_bring_closer:
                self._limited_mode = False
                self._limited_cycle_start = None
                self._quick_vent_mode = False
                self._quick_vent_start = None
                desired_vent = True
                vent_reason = "Outdoor temp moves us closer to ideal"
                self.automation_mode = "auto"
            elif (outdoor_hotter_than_ideal or outdoor_too_cold) and temp_in_range:
                self._quick_vent_mode = True
                if self._quick_vent_start is None:
                    self._quick_vent_start = self._now()
                    logger.info("VentSM: Entering quick-vent mode")
                elapsed = (self._now() - self._quick_vent_start).total_seconds()
                cycle_len = 60 * 60  # 60-minute total cycle
                phase = elapsed % cycle_len
                if phase < cfg.quick_vent_s:
                    desired_vent = True
                    vent_reason = "Quick-vent cycle — ON phase"
                    self.automation_mode = "quick"
                else:
                    desired_vent = False
                    vent_reason = "Quick-vent cycle — OFF phase"
                    self.automation_mode = "quick"
            else:
                self._limited_mode = True
                if self._limited_cycle_start is None:
                    self._limited_cycle_start = self._now()
                    logger.info("VentSM: Entering limited-vent mode")
                elapsed = (self._now() - self._limited_cycle_start).total_seconds()
                cycle_len = cfg.limited_on_s + cfg.limited_off_s
                phase = elapsed % cycle_len
                if phase < cfg.limited_on_s:
                    desired_vent = True
                    vent_reason = "Limited cycle — ON phase"
                    self.automation_mode = "limited"
                else:
                    desired_vent = False
                    vent_reason = "Limited cycle — OFF phase"
                    self.automation_mode = "limited"

        logger.info(f"VentSM: desired_vent={desired_vent} — {vent_reason}")

        # ---- Dehumidifier decision --------------------------------------
        if indoor_hum > cfg.ideal_humidity and indoor_hum > 50:
            if outdoor_cooler_than_ideal:
                if desired_vent:
                    if temp_would_bring_closer and indoor_warmer_than_ideal:
                        desired_dehum = False
                        dehum_reason = "Venting cooler air (helpful for temp) — dehum OFF"
                    else:
                        desired_dehum = True
                        dehum_reason = "Venting cooler humid air — dehum ON to compensate"
                else:
                    desired_dehum = False
                    dehum_reason = "Not venting, outdoor cooler — dehum OFF"
            elif indoor_warmer_than_ideal:
                if desired_vent:
                    desired_dehum = False
                    dehum_reason = "Venting warmer drier air — dehum OFF"
                elif indoor_hum > 60:
                    desired_dehum = True
                    dehum_reason = f"Indoor humidity {indoor_hum:.1f}% > 60% and not venting — dehum ON"
                else:
                    desired_dehum = False
                    dehum_reason = "Humidity elevated but not critical — dehum OFF"
            else:
                desired_dehum = False
                dehum_reason = "Conditions don't require dehumidification"
        else:
            desired_dehum = False
            dehum_reason = f"Indoor humidity {indoor_hum:.1f}% within ideal range"

        logger.info(f"VentSM: desired_dehum={desired_dehum} — {dehum_reason}")

        # ---- Apply overrides --------------------------------------------
        effective_vent = desired_vent if self.vent_override is None else self.vent_override
        effective_dehum = desired_dehum if self.dehum_override is None else self.dehum_override

        # ---- Actuate with debounce / rate-limiting ----------------------
        now = self._now()
        current_vent = self.controller.get_vent_state()
        current_dehum = self.controller.get_dehumidifier_state()

        vent_changed = False
        dehum_changed = False

        # AQI overshoot forces vent closed immediately (no debounce)
        if avg_aqi > cfg.aqi_threshold and current_vent:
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

        return {
            "desired_vent": desired_vent,
            "desired_dehum": desired_dehum,
            "effective_vent": effective_vent,
            "effective_dehum": effective_dehum,
            "vent_changed": vent_changed,
            "dehum_changed": dehum_changed,
            "vent_reason": vent_reason,
            "dehum_reason": dehum_reason,
            "automation_mode": self.automation_mode,
            "avg_aqi": avg_aqi,
            "avg_outdoor_temp_f": avg_outdoor_temp,
            "avg_outdoor_humidity": avg_outdoor_hum,
            "indoor_temp_f": indoor_temp,
            "indoor_humidity": indoor_hum,
            "vent_override": self.vent_override,
            "dehum_override": self.dehum_override,
        }
