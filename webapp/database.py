"""
SQLAlchemy database models and session management.
"""
from __future__ import annotations

from datetime import datetime
from typing import Generator

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from webapp.config import DATABASE_URL


# ---------------------------------------------------------------------------
# Engine + session factory
# ---------------------------------------------------------------------------

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},  # needed for SQLite
    echo=False,
)

# Enable WAL mode for SQLite so reads don't block writes
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency that yields a DB session and closes it when done."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ---------------------------------------------------------------------------
# ORM base
# ---------------------------------------------------------------------------


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class SensorReadingRecord(Base):
    """
    One row per (sensor, field) per timestamp.
    Storing values in a narrow (EAV) format keeps the schema stable
    regardless of how many or which fields a sensor exposes.
    """

    __tablename__ = "sensor_readings"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, nullable=False, index=True, default=datetime.utcnow)
    sensor_id = Column(String(64), nullable=False, index=True)
    sensor_name = Column(String(128), nullable=False)
    field_name = Column(String(64), nullable=False)
    value = Column(Float, nullable=False)


class CycleEvent(Base):
    """
    Records every vent / dehumidifier state-change event for timeline plotting.
    """

    __tablename__ = "cycle_events"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, nullable=False, index=True, default=datetime.utcnow)
    # "vent_on" | "vent_off" | "dehum_on" | "dehum_off"
    event_type = Column(String(32), nullable=False)
    # Human-readable explanation from the state machine
    reason = Column(Text, nullable=True)
    # Whether triggered by user override (True) or automation (False)
    is_override = Column(Boolean, nullable=False, default=False)


class SystemState(Base):
    """Latest snapshot of the system state — one row updated in-place per run."""

    __tablename__ = "system_state"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, nullable=False, default=datetime.utcnow)
    vent_state = Column(Boolean, nullable=False, default=False)
    dehum_state = Column(Boolean, nullable=False, default=False)
    # "auto" | "limited" | "quick" | "aqi_block" | "temp_block" | "humidity_block"
    automation_mode = Column(String(32), nullable=False, default="auto")
    # None = follow automation; True = force on; False = force off
    vent_override = Column(Boolean, nullable=True, default=None)
    dehum_override = Column(Boolean, nullable=True, default=None)
    avg_aqi = Column(Float, nullable=True)
    avg_outdoor_temp_f = Column(Float, nullable=True)
    avg_outdoor_humidity = Column(Float, nullable=True)
    indoor_temp_f = Column(Float, nullable=True)
    indoor_humidity = Column(Float, nullable=True)


# ---------------------------------------------------------------------------
# Schema initialisation
# ---------------------------------------------------------------------------


def init_db() -> None:
    """Create all tables if they don't already exist."""
    Base.metadata.create_all(bind=engine)
