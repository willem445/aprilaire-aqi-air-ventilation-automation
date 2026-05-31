"""
Automation background service.

Uses APScheduler to run the state machine on a fixed interval and
persists sensor readings + cycle events to the database.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler

from webapp.automation.state_machine import VentDehumStateMachine
from webapp.config import AutomationConfig
from webapp.controllers.gpio_controller import GPIOController
from webapp.controllers.vent_dehum_controller import VentDehumController
from webapp.database import (
    CycleEvent,
    SessionLocal,
    SensorReadingRecord,
    SystemState,
    init_db,
)
from webapp.sensors.dht11_sensor import DHT11Sensor
from webapp.sensors.purpleair_sensor import PurpleAirSensor
from webapp.sensors.registry import SensorRegistry

logger = logging.getLogger("vent_automation")

# IDs used to look up the two built-in sensors
OUTDOOR_SENSOR_ID = "outdoor_purpleair"
INDOOR_SENSOR_ID = "indoor_dht11"


class AutomationService:
    """
    Lifecycle manager for the background automation loop.

    Call :meth:`start` once at application startup and :meth:`stop` at
    shutdown.  The service can be accessed at runtime to read/write the
    override flags.
    """

    def __init__(self, cfg: AutomationConfig) -> None:
        self.cfg = cfg
        self._scheduler: Optional[BackgroundScheduler] = None
        self._state_machine: Optional[VentDehumStateMachine] = None
        self._gpio: Optional[GPIOController] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Initialise hardware, register sensors, and start the scheduler."""
        logger.info("AutomationService: starting…")
        init_db()

        registry = SensorRegistry.instance()

        # Register built-in sensors
        outdoor = PurpleAirSensor(
            sensor_id=OUTDOOR_SENSOR_ID,
            name="Outdoor PurpleAir",
        )
        indoor = DHT11Sensor(
            sensor_id=INDOOR_SENSOR_ID,
            name="Indoor DHT11",
            gpio_pin=self.cfg.__dict__.get("dht11_gpio_pin", 4),
        )
        registry.register(outdoor)
        registry.register(indoor)

        # Hardware controllers
        self._gpio = GPIOController()
        controller = VentDehumController(
            self._gpio,
            vent_pin=self.cfg.__dict__.get("vent_gpio_pin", 5),
            dehum_pin=self.cfg.__dict__.get("dehum_gpio_pin", 22),
        )

        # State machine
        self._state_machine = VentDehumStateMachine(
            controller=controller,
            registry=registry,
            outdoor_sensor_id=OUTDOOR_SENSOR_ID,
            indoor_sensor_id=INDOOR_SENSOR_ID,
            cfg=self.cfg,
        )

        # Ensure there is an initial system-state row
        self._upsert_system_state({})

        # Scheduler
        self._scheduler = BackgroundScheduler(daemon=True)
        self._scheduler.add_job(
            self._run_cycle,
            trigger="interval",
            seconds=self.cfg.update_interval_s,
            id="automation_cycle",
            replace_existing=True,
            max_instances=1,
        )
        self._scheduler.start()
        logger.info(
            f"AutomationService: scheduler started "
            f"(interval={self.cfg.update_interval_s}s)"
        )

    def stop(self) -> None:
        """Stop the scheduler and clean up GPIO resources."""
        if self._scheduler and self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        if self._gpio:
            self._gpio.cleanup()
        logger.info("AutomationService: stopped")

    # ------------------------------------------------------------------
    # Override accessors (called by the API layer)
    # ------------------------------------------------------------------

    @property
    def state_machine(self) -> Optional[VentDehumStateMachine]:
        return self._state_machine

    def set_vent_override(self, value: Optional[bool]) -> None:
        if self._state_machine:
            self._state_machine.vent_override = value
            logger.info(f"Vent override set to {value!r}")

    def set_dehum_override(self, value: Optional[bool]) -> None:
        if self._state_machine:
            self._state_machine.dehum_override = value
            logger.info(f"Dehum override set to {value!r}")

    # ------------------------------------------------------------------
    # Scheduled job
    # ------------------------------------------------------------------

    def _run_cycle(self) -> None:
        if self._state_machine is None:
            return
        try:
            result = self._state_machine.update()
            if result is None:
                return
            self._persist(result)
        except Exception:  # noqa: BLE001
            logger.exception("AutomationService: unhandled error in cycle")

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------

    def _persist(self, result: dict) -> None:
        """Write sensor readings, cycle events, and system state to the DB."""
        db = SessionLocal()
        try:
            ts = datetime.now(tz=timezone.utc)
            registry = SensorRegistry.instance()

            # --- Sensor readings ----------------------------------------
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

            # --- Cycle events -------------------------------------------
            if result["vent_changed"]:
                event_type = "vent_on" if result["effective_vent"] else "vent_off"
                db.add(
                    CycleEvent(
                        timestamp=ts,
                        event_type=event_type,
                        reason=result["vent_reason"],
                        is_override=(result["vent_override"] is not None),
                    )
                )
            if result["dehum_changed"]:
                event_type = "dehum_on" if result["effective_dehum"] else "dehum_off"
                db.add(
                    CycleEvent(
                        timestamp=ts,
                        event_type=event_type,
                        reason=result["dehum_reason"],
                        is_override=(result["dehum_override"] is not None),
                    )
                )

            # --- System state -------------------------------------------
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
        """Insert or update the single SystemState row."""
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
