"""
Application configuration — edit these values to match your hardware setup.
All thresholds and pin assignments live here so they are easy to find and change.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


BASE_DIR = Path(__file__).parent.parent

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
DATABASE_URL: str = os.environ.get(
    "DATABASE_URL",
    f"sqlite:///{BASE_DIR / 'vent_automation.db'}",
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_FILE: str = os.environ.get("LOG_FILE", str(BASE_DIR / "vent_automation.log"))
LOG_MAX_BYTES: int = 10 * 1024 * 1024  # 10 MB
LOG_BACKUP_COUNT: int = 5

# ---------------------------------------------------------------------------
# GPIO pin assignments
# ---------------------------------------------------------------------------
VENT_GPIO_PIN: int = int(os.environ.get("VENT_PIN", "5"))
DEHUM_GPIO_PIN: int = int(os.environ.get("DEHUM_PIN", "22"))
DHT11_GPIO_PIN: int = int(os.environ.get("DHT11_PIN", "4"))

# ---------------------------------------------------------------------------
# Sensor endpoints
# ---------------------------------------------------------------------------
PURPLEAIR_BASE_URL: str = os.environ.get("PURPLEAIR_URL", "http://192.168.4.4")
# PurpleAir Flex internal BME680 reads ~7-8F warm due to self-heating
PURPLEAIR_TEMP_OFFSET_F: float = float(os.environ.get("PURPLEAIR_TEMP_OFFSET_F", "-7.0"))

# ---------------------------------------------------------------------------
# Home Assistant MQTT bridge
# ---------------------------------------------------------------------------
MQTT_HOST: str = os.environ.get("MQTT_HOST", "")
MQTT_PORT: int = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER: str = os.environ.get("MQTT_USER", "")
MQTT_PASSWORD: str = os.environ.get("MQTT_PASSWORD", "")
MQTT_TOPIC_PREFIX: str = os.environ.get("MQTT_TOPIC_PREFIX", "ventpi")
MQTT_DISCOVERY_PREFIX: str = os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant")

# ---------------------------------------------------------------------------
# Bluetooth SwitchBot BLE scanner
# ---------------------------------------------------------------------------
SWITCHBOT_STALE_SECONDS: int = int(os.environ.get("SWITCHBOT_STALE_SECONDS", "600"))
SWITCHBOT_SCAN_ON_S: float = float(os.environ.get("SWITCHBOT_SCAN_ON_S", "10"))
SWITCHBOT_SCAN_OFF_S: float = float(os.environ.get("SWITCHBOT_SCAN_OFF_S", "20"))

# ---------------------------------------------------------------------------
# Automation thresholds  (all editable at runtime via the API)
# ---------------------------------------------------------------------------


@dataclass
class AutomationConfig:
    aqi_threshold: int = 50
    ideal_humidity: float = 35.0
    ideal_temperature_f: float = 72.0
    max_outdoor_humidity: float = 85.0
    vent_with_dehum_humidity_threshold: float = 60.0
    min_outdoor_temp_f: float = 0.0
    max_outdoor_temp_f: float = 90.0
    smoothing_samples: int = 5
    min_change_interval_s: int = 60
    limited_on_s: int = 10 * 60   # 10 minutes on
    limited_off_s: int = 50 * 60  # 50 minutes off
    quick_vent_s: int = 5 * 60    # 5 minutes on for hot/cold cycle
    update_interval_s: int = 30   # How often the automation loop runs


# Singleton config instance — imported by other modules
automation_config = AutomationConfig()

# ---------------------------------------------------------------------------
# Web server
# ---------------------------------------------------------------------------
HOST: str = os.environ.get("HOST", "0.0.0.0")
PORT: int = int(os.environ.get("PORT", "8080"))

# Maximum history rows returned by the dashboard API
DASHBOARD_HISTORY_LIMIT: int = 2000
