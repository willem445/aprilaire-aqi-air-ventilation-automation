"""
FastAPI application entry point.

Startup sequence:
  1. Initialise logging
  2. Create DB tables
  3. Start AutomationService (registers sensors, BLE scanner, MQTT bridge, APScheduler loop)
  4. Mount static files + API routers
"""
from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from webapp.api import controls, dashboard, sensors, switchbots
from webapp.automation.service import AutomationService
from webapp.config import (
    HOST,
    LOG_BACKUP_COUNT,
    LOG_FILE,
    LOG_MAX_BYTES,
    PORT,
    automation_config,
)

STATIC_DIR = Path(__file__).parent / "static"


def _setup_logging() -> logging.Logger:
    logger = logging.getLogger("vent_automation")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = RotatingFileHandler(LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT)
    fh.setFormatter(fmt)
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


logger = _setup_logging()


@asynccontextmanager
async def lifespan(app: FastAPI):
    service = AutomationService(cfg=automation_config)
    app.state.automation_service = service
    service.start()
    logger.info("Application startup complete")
    yield
    service.stop()
    logger.info("Application shutdown complete")


app = FastAPI(
    title="Vent Automation Dashboard",
    description="Aprilaire AQI air ventilation automation web interface",
    version="1.1.0",
    lifespan=lifespan,
)

app.include_router(sensors.router)
app.include_router(controls.router)
app.include_router(dashboard.router)
app.include_router(switchbots.router)

STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
async def serve_index():
    return FileResponse(str(STATIC_DIR / "index.html"))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("webapp.main:app", host=HOST, port=PORT, reload=False)
