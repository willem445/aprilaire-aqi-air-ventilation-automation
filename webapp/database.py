"""
SQLAlchemy database models, indexing, retention pruning, and session management.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Generator

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from webapp.config import DATABASE_URL

logger = logging.getLogger("vent_automation")


engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 15},
    echo=False,
)


@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA temp_store=MEMORY")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency that yields a DB session and closes it when done."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class Base(DeclarativeBase):
    pass


class SensorReadingRecord(Base):
    """One row per (sensor, field) per timestamp."""

    __tablename__ = "sensor_readings"
    __table_args__ = (
        Index("ix_sensor_readings_ts_field_sensor", "timestamp", "field_name", "sensor_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, nullable=False, index=True, default=datetime.utcnow)
    sensor_id = Column(String(64), nullable=False, index=True)
    sensor_name = Column(String(128), nullable=False)
    field_name = Column(String(64), nullable=False)
    value = Column(Float, nullable=False)


class CycleEvent(Base):
    """Records every vent / dehumidifier state-change event for timeline plotting."""

    __tablename__ = "cycle_events"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, nullable=False, index=True, default=datetime.utcnow)
    event_type = Column(String(32), nullable=False)
    reason = Column(Text, nullable=True)
    is_override = Column(Boolean, nullable=False, default=False)


class SystemState(Base):
    """Latest snapshot of the system state — one row updated in-place per run."""

    __tablename__ = "system_state"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, nullable=False, default=datetime.utcnow)
    vent_state = Column(Boolean, nullable=False, default=False)
    dehum_state = Column(Boolean, nullable=False, default=False)
    automation_mode = Column(String(32), nullable=False, default="auto")
    vent_override = Column(Boolean, nullable=True, default=None)
    dehum_override = Column(Boolean, nullable=True, default=None)
    avg_aqi = Column(Float, nullable=True)
    avg_outdoor_temp_f = Column(Float, nullable=True)
    avg_outdoor_humidity = Column(Float, nullable=True)
    indoor_temp_f = Column(Float, nullable=True)
    indoor_humidity = Column(Float, nullable=True)


class ManagedSwitchBot(Base):
    """Bluetooth SwitchBot thermometer/hygrometer sensors managed via Web UI."""

    __tablename__ = "managed_switchbots"

    sensor_id = Column(String(64), primary_key=True)
    name = Column(String(128), nullable=False)
    mac_address = Column(String(32), nullable=False, unique=True, index=True)
    model = Column(String(64), nullable=True)
    forward_to_ha = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


def init_db() -> None:
    """Create tables and ensure performance indexes exist."""
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_sensor_readings_ts_field_sensor "
                "ON sensor_readings (timestamp, field_name, sensor_id)"
            )
        )


def prune_old_records(sensor_days: int = 14, event_days: int = 30) -> dict:
    """Delete historical records older than the retention window."""
    db = SessionLocal()
    try:
        sr_cutoff = datetime.utcnow() - timedelta(days=sensor_days)
        ev_cutoff = datetime.utcnow() - timedelta(days=event_days)
        sr_del = (
            db.query(SensorReadingRecord)
            .filter(SensorReadingRecord.timestamp < sr_cutoff)
            .delete(synchronize_session=False)
        )
        ev_del = (
            db.query(CycleEvent)
            .filter(CycleEvent.timestamp < ev_cutoff)
            .delete(synchronize_session=False)
        )
        db.commit()
        if sr_del or ev_del:
            logger.info("DB prune: removed %d sensor rows and %d cycle events", sr_del, ev_del)
        return {"sensor_readings_deleted": sr_del, "cycle_events_deleted": ev_del}
    except Exception:  # noqa: BLE001
        logger.exception("DB prune failed")
        db.rollback()
        return {"sensor_readings_deleted": 0, "cycle_events_deleted": 0}
    finally:
        db.close()
