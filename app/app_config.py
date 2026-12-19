import copy
import json
import os
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent

CONFIG_PATH = APP_DIR / "config.json"


def load_env_file(path=None):
    """Load KEY=VALUE lines from .env into os.environ.

    Real environment variables already set are not overridden.
    """

    env_path = Path(path) if path else APP_DIR.parent / ".env"

    if not env_path.exists():
        return

    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        print("Env Load Error (ignored):", error)
        return

    for raw in lines:

        line = raw.strip()

        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)

        key = key.strip()
        value = value.strip().strip('"').strip("'")

        if key and key not in os.environ:
            os.environ[key] = value


DEFAULTS = {

    "server": {
        "host": "127.0.0.1",
        "port": 5000,
        "threads": 8
    },

    "camera": {
        "source": 0,
        "target_fps": 8,
        "reconnect_seconds": 5
    },

    # Optional multi-camera list. When empty, the single "camera" section
    # above is used as camera "cam1". Each entry has id, name, source,
    # enabled and its own zone file under recordings/zones/<id>.json.
    "cameras": [],

    "detection": {
        "backend": "auto",
        "model": "yolov8n.pt",
        "imgsz": 416,
        "conf": 0.40,
        # COCO class IDs to detect: person, bicycle, car, motorcycle, bus,
        # truck, bird, cat, dog, horse, sheep, cow, elephant, bear, zebra,
        # giraffe. Use null for all 80 classes.
        "classes": [
            0, 1, 2, 3, 5, 7, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23
        ]
    },

    # start == end means monitoring runs 24/7.
    "schedule": {
        "start": "00:00",
        "end": "00:00"
    },

    "security": {
        "enabled": True,
        "username": "admin",
        "password_hash": "",
        "session_hours": 12
    },

    "incidents": {
        "group_window_seconds": 60
    },
    "alarm": {
        "enabled": True,
        "mode": "disarmed",
        "entry_delay_seconds": 30,
        "exit_delay_seconds": 30,
        "siren_seconds": 120,
        "camera_min_severity": "high",
        "away_sensor_types": [
            "door",
            "window",
            "pir",
            "motion",
            "sensor"
        ],
        "stay_sensor_types": [
            "door",
            "window"
        ]
    },

    "alerts": {
        "cooldown_seconds": 60,
        "min_severity": "low",
        # Only these object classes create events, alarms and Telegram
        # alerts. Other detected classes are drawn on the video only.
        "classes": [
            "person",
            "car",
            "motorcycle",
            "bus",
            "truck",
            "horse",
            "sheep",
            "cow",
            "elephant",
            "bear",
            "zebra",
            "giraffe"
        ]
    },

    "storage": {
        "retention_days": 7,
        "max_events": 5000,
        "jpeg_quality": 80,
        "evidence_max_width": 960,
        "prune_interval_seconds": 3600,
        "clip_enabled": True,
        "clip_pre_seconds": 5,
        "clip_post_seconds": 10,
        "clip_max_width": 640,
        "clip_quality": 70
    },

    "iot": {
        "enabled": True,
        "embedded_broker": True,
        "broker_host": "127.0.0.1",
        "broker_port": 1883,
        "site_id": "site1",
        "username": None,
        "password": None,
        "correlation_window_seconds": 30,
        "offline_after_seconds": 60,
        "confirm_severity": "high",
        "detection_clear_seconds": 60,
        "home_assistant": {
            "enabled": True,
            "discovery_prefix": "homeassistant"
        },
        "tls": {
            "enabled": False,
            "ca_cert": None,
            "insecure": False
        },
        "siren_action": "siren_on",
        "siren_off_action": "siren_off",
        "siren_duration_seconds": 30,
        "siren_device_types": ["siren", "alarm", "actuator"]
    },

    "rules": [
        {
            "name": "Restricted Area Intrusion",
            "type": "zone_intrusion",
            "severity": "high",
            "confirm_frames": 3,
            "exit_seconds": 3,
            "cooldown_seconds": 60,
            "enabled": True
        },
        {
            "name": "Loitering",
            "type": "dwell",
            "severity": "medium",
            "min_seconds": 15,
            "exit_seconds": 3,
            "cooldown_seconds": 120,
            "enabled": True
        },
        {
            "name": "Multiple Persons Detected",
            "type": "multi_person",
            "severity": "high",
            "min_count": 2,
            "confirm_frames": 2,
            "cooldown_seconds": 60,
            "enabled": True
        }
    ]
}


def _deep_merge(base, override):
    """Merge override into base, recursing into nested dicts."""

    for key, value in override.items():

        if (
            key in base
            and isinstance(base[key], dict)
            and isinstance(value, dict)
        ):
            _deep_merge(base[key], value)
        else:
            base[key] = value

    return base


def get_environment_name():
    """Return the active environment name from SMARTCCTV_ENV."""

    return (os.getenv("SMARTCCTV_ENV") or "development").strip().lower()


def environment_config_path(base_path=None, env_name=None):
    """Overlay file for an environment, e.g. app/config.production.json."""

    base = Path(base_path) if base_path else CONFIG_PATH

    name = env_name or get_environment_name()

    if not name or name == "development":
        return None

    return base.parent / f"config.{name}.json"


def _read_config_file(path):
    """Read one JSON object from path; return None on any problem."""

    if not path or not Path(path).exists():
        return None

    try:
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError) as error:
        print(f"Config Load Error ({path}, ignored):", error)
        return None

    if not isinstance(data, dict):
        print(f"Config Load Error ({path}, ignored): root must be an object")
        return None

    return data


def load_config(path=None):
    """Load config.json, then the active environment overlay.

    Order: DEFAULTS, then app/config.json, then app/config.<env>.json when
    SMARTCCTV_ENV is set to something other than "development".
    """

    config = copy.deepcopy(DEFAULTS)

    config_path = Path(path) if path else CONFIG_PATH

    user_config = _read_config_file(config_path)

    if user_config:
        _deep_merge(config, user_config)

    overlay_path = environment_config_path(config_path)

    overlay = _read_config_file(overlay_path)

    if overlay:
        _deep_merge(config, overlay)

    return config
