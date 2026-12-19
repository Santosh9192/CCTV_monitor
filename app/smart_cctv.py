import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import requests
from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for
)
from app_config import (
    CONFIG_PATH,
    environment_config_path,
    get_environment_name,
    load_config,
    load_env_file
)
from auth import (
    authenticate,
    clear_login_failures,
    ensure_credentials,
    get_csrf_token,
    is_admin,
    load_or_create_secret,
    login_rate_limited,
    login_required,
    record_login_failure,
    set_auth_enabled,
    validate_csrf_token
)
from logging_setup import configure_logging
from event_logger import (
    acknowledge_event,
    acknowledge_incident,
    clear_detection_history,
    get_alarms,
    get_audit_log,
    get_events,
    get_incidents,
    get_iot_events,
    get_label_stats,
    get_stats,
    initialize_database,
    label_event,
    log_audit,
    prune_events,
    resolve_event,
    resolve_incident,
    save_detection_event,
    update_event_clip,
    update_telegram_status
)
from alarm_system import AlarmSystem
from camera_manager import CameraManager
from iot_hub import IotHub
from rules_engine import (
    SEVERITY_ORDER,
    in_schedule
)


# ==========================================
# 1. PROJECT CONFIGURATION
# ==========================================

PROJECT_DIR = Path(__file__).resolve().parent.parent

load_env_file(PROJECT_DIR / ".env")

DATABASE_PATH = PROJECT_DIR / "recordings" / "events.db"

IMAGES_DIR = PROJECT_DIR / "recordings" / "detections"

CLIPS_DIR = PROJECT_DIR / "recordings" / "clips"

CONFIG = load_config()

# MQTT credentials can come from .env instead of config files.

if os.getenv("MQTT_USERNAME") is not None:

    CONFIG.setdefault("iot", {})["username"] = (
        os.getenv("MQTT_USERNAME") or None
    )

if os.getenv("MQTT_PASSWORD") is not None:

    CONFIG["iot"]["password"] = os.getenv("MQTT_PASSWORD") or None

app = Flask(__name__)

app.secret_key = load_or_create_secret(PROJECT_DIR)

app.permanent_session_lifetime = timedelta(
    hours=int(CONFIG.get("security", {}).get("session_hours", 12))
)

app.config["SESSION_COOKIE_HTTPONLY"] = True

app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

app.config["SESSION_COOKIE_SECURE"] = (
    os.getenv("SMARTCCTV_COOKIE_SECURE", "0") == "1"
)

app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024

app.jinja_env.globals["csrf_token"] = get_csrf_token

set_auth_enabled(CONFIG.get("security", {}).get("enabled", True))

IOT_HUB = IotHub(CONFIG)

ALARM = AlarmSystem(CONFIG, IOT_HUB)


# ==========================================
# 2. TELEGRAM CONFIGURATION
# ==========================================

# Credentials are loaded from environment variables.
# Never hardcode your Telegram bot token.

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")


# Background notification queue
ALERT_QUEUE = queue.Queue()

# Stop signal for background threads
camera_running = True


# ==========================================
# 3. MONITORING SCHEDULE
# ==========================================

def is_monitoring_active():

    return in_schedule(
        datetime.now().time(),
        CONFIG.get("schedule", {})
    )


# ==========================================
# 6. SEND TELEGRAM ALERT
# ==========================================

def send_telegram_alert(frame, caption=None):

    if not BOT_TOKEN or not CHAT_ID:

        print("ERROR: Telegram Credentials Missing!")

        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{BOT_TOKEN}/sendPhoto"
    )

    message = caption or (
        "SMART CCTV AI SECURITY ALERT\n\n"
        "RESTRICTED AREA INTRUSION DETECTED!"
    )

    try:

        success, encoded_image = cv2.imencode(
            ".jpg",
            frame,
            [cv2.IMWRITE_JPEG_QUALITY, 80]
        )

        if not success:

            print("Image Encoding Failed!")

            return False

        response = requests.post(
            url,
            data={
                "chat_id": CHAT_ID,
                "caption": message
            },
            files={
                "photo": (
                    "restricted_area_intrusion.jpg",
                    encoded_image.tobytes(),
                    "image/jpeg"
                )
            },
            timeout=20
        )

        response_data = response.json()

        if (
            response.status_code == 200
            and response_data.get("ok") is True
        ):

            print("SUCCESS: Telegram Alert Sent!")

            return True

        print("Telegram API Error:", response_data)

        return False

    except (requests.RequestException, ValueError) as error:

        print("Telegram Connection Error:", error)

        return False


def send_telegram_text(text):

    if not BOT_TOKEN or not CHAT_ID:

        return False

    try:

        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": text},
            timeout=15
        )

        return response.status_code == 200

    except (requests.RequestException, ValueError) as error:

        print("Telegram Text Error:", error)

        return False


# Wire the alarm panel to the siren, sensors, MQTT and notifications.
ALARM.notifier = send_telegram_text

IOT_HUB.sensor_callback = ALARM.handle_sensor

IOT_HUB.alarm_callback = ALARM.handle_command


# ==========================================
# 7. TELEGRAM BACKGROUND WORKER
# ==========================================

def telegram_worker():

    print("Telegram Background Worker Started!")

    while True:

        task = ALERT_QUEUE.get()

        try:

            if task is None:

                break

            event_id, frame, caption = task

            print(f"Sending Telegram Alert for Event ID: {event_id}")

            alert_sent = send_telegram_alert(frame, caption)

            status = "Sent" if alert_sent else "Failed"

            update_telegram_status(event_id, status)

            print(f"Event {event_id} Telegram Status: {status}")

        except Exception as error:

            print("Telegram Worker Error:", error)

            if task is not None:

                try:

                    update_telegram_status(task[0], "Failed")

                except Exception as db_error:

                    print("Database Update Error:", db_error)

        finally:

            ALERT_QUEUE.task_done()


# ==========================================
# 8. RETENTION WORKER
# ==========================================

def retention_worker():

    storage = CONFIG.get("storage", {})

    interval = max(
        60,
        int(storage.get("prune_interval_seconds", 3600))
    )

    retention_days = int(storage.get("retention_days", 7))

    max_events = int(storage.get("max_events", 5000))

    print(
        f"Retention Worker Started! "
        f"Days: {retention_days} Max Events: {max_events}"
    )

    while camera_running:

        try:

            removed = prune_events(retention_days, max_events)

            if removed["rows"]:

                print(
                    f"Retention: removed {removed['rows']} events "
                    f"and {removed['images']} images"
                )

        except Exception as error:

            print("Retention Worker Error:", error)

        for _ in range(interval):

            if not camera_running:

                return

            time.sleep(1)


# ==========================================
# 9. EVENT RECORDING + ALERTING
# ==========================================

def handle_camera_event(worker, frame, event, track_id):
    """Bridge one camera worker event into the shared alert pipeline."""

    record_event(
        frame,
        event,
        track_id,
        camera_id=worker.id,
        camera_name=worker.name,
        clip_recorder=worker.clip_recorder
    )


def record_event(
    frame,
    event,
    track_id,
    camera_id="cam1",
    camera_name="Camera 1",
    clip_recorder=None
):

    storage = CONFIG.get("storage", {})

    iot_config = CONFIG.get("iot", {})

    # Correlate with physical sensors: a PIR/door trigger within the
    # configured window means the camera detection is confirmed.
    confirmed, sensor_types, sensor_devices = (
        IOT_HUB.sensor_confirmation()
        if IOT_HUB.enabled
        else (False, [], [])
    )

    severity = event.get("severity", "medium")

    if confirmed:

        confirm_severity = iot_config.get("confirm_severity", "high")

        if (
            SEVERITY_ORDER.get(severity, 0)
            < SEVERITY_ORDER.get(confirm_severity, 0)
        ):

            severity = confirm_severity

    event_id = save_detection_event(
        frame,
        event_type=event.get("type", "zone_intrusion"),
        severity=severity,
        rule_name=event.get("rule", ""),
        track_id=track_id,
        dwell_seconds=event.get("dwell_seconds"),
        sensor_confirmed=1 if confirmed else 0,
        quality=int(storage.get("jpeg_quality", 80)),
        max_width=int(storage.get("evidence_max_width", 960)),
        incident_window_seconds=int(
            CONFIG.get("incidents", {}).get("group_window_seconds", 60)
        ),
        camera_id=camera_id,
        class_name=event.get("class_name", ""),
        person_count=event.get("person_count")
    )

    if event_id is None:

        return

    # Start the evidence clip (pre-roll is already buffered).
    if clip_recorder is not None:
        clip_recorder.start(event_id)

    # Mirror the detection into Home Assistant / MQTT consumers.
    IOT_HUB.set_detection(True)

    if confirmed:

        print(
            f"Sensor Confirmed Detection | Event: {event_id} | "
            f"Sensors: {sensor_types} | Devices: {sensor_devices}"
        )

    # Physical response: only an armed panel raises an alarm.
    if event.get("type") in (
        "zone_intrusion", "line_crossing", "multi_person"
    ):

        ALARM.handle_detection(
            severity,
            event_id=event_id,
            rule=(
                f"{camera_name}: {event.get('rule', '')}"
                if camera_name
                else event.get("rule", "")
            ),
            sensor_confirmed=confirmed
        )

    minimum = CONFIG.get("alerts", {}).get("min_severity", "low")

    if SEVERITY_ORDER.get(severity, 0) < SEVERITY_ORDER.get(minimum, 0):

        update_telegram_status(event_id, "Suppressed")

        return

    caption = (
        "SMART CCTV AI SECURITY ALERT\n\n"
        f"Camera: {camera_name} ({camera_id})\n"
        f"Rule: {event.get('rule', 'Unknown')}\n"
        f"Severity: {severity.upper()}\n"
        f"Event Type: {event.get('type', 'zone_intrusion')}"
    )

    if event.get("class_name"):

        caption += f"\nObject: {event['class_name'].upper()}"

    if event.get("person_count") is not None:

        caption += f"\nPersons in frame: {event['person_count']}"

    if event.get("dwell_seconds") is not None:

        caption += f"\nDwell: {event['dwell_seconds']}s"

    if confirmed:

        caption += (
            f"\nSensor Confirmed: {', '.join(sensor_types)}"
            f"\nDevices: {', '.join(sensor_devices)}"
        )

    ALERT_QUEUE.put((event_id, frame.copy(), caption))

    print(
        f"Telegram Alert Queued | Event: {event_id} | "
        f"Camera: {camera_id} | "
        f"Rule: {event.get('rule')} | Person: {track_id}"
    )


# ==========================================
# 12. LIVE VIDEO STREAM
# ==========================================

def generate_frames(worker):

    while True:

        frame = worker.get_frame()

        if frame is None:

            time.sleep(0.1)

            continue

        success, buffer = cv2.imencode(
            ".jpg",
            frame,
            [cv2.IMWRITE_JPEG_QUALITY, 70]
        )

        if not success:

            continue

        yield (
            b"--frame\r\n"
            b"Content-Type: image/jpeg\r\n\r\n"
            + buffer.tobytes()
            + b"\r\n"
        )


# ==========================================
# CSRF PROTECTION
# ==========================================

@app.before_request
def enforce_csrf():

    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None

    if validate_csrf_token():
        return None

    if request.path.startswith("/api/"):

        return jsonify({

            "success": False,

            "message": "Invalid or missing CSRF token."

        }), 403

    return "Invalid or missing CSRF token.", 403


@app.route("/health")
def health():
    """Unauthenticated health check for monitoring tools."""

    try:

        cameras = CAMERA_MANAGER.status()

    except Exception:

        logging.getLogger(__name__).exception("Health check failed")

        return jsonify({"status": "error"}), 503

    return jsonify({

        "status": "ok",

        "time": datetime.now().isoformat(timespec="seconds"),

        "cameras": [
            {
                "id": entry.get("id"),
                "state": entry.get("state"),
                "fps": entry.get("fps")
            }
            for entry in cameras
        ]

    })


# ==========================================
# 13. AUTHENTICATION ROUTES
# ==========================================

@app.route("/login", methods=["GET", "POST"])
def login_page():

    error = None

    client_ip = request.remote_addr or "unknown"

    if request.method == "POST":

        if login_rate_limited(client_ip):

            log_audit(
                "anonymous",
                "login",
                "",
                "rate_limited",
                client_ip
            )

            return render_template(
                "login.html",
                error="Too many failed attempts. Try again later."
            ), 429

        username = (request.form.get("username") or "").strip()

        password = request.form.get("password") or ""

        role = authenticate(CONFIG, username, password)

        if role:

            clear_login_failures(client_ip)

            session.clear()

            session.permanent = True

            session["user"] = username

            session["role"] = role

            get_csrf_token()

            log_audit(
                username, "login", "", "success", request.remote_addr
            )

            target = request.args.get("next") or "/"

            if not target.startswith("/") or target.startswith("//"):

                target = "/"

            return redirect(target)

        record_login_failure(client_ip)

        log_audit(
            username or "anonymous",
            "login",
            "",
            "failed",
            request.remote_addr
        )

        error = "Invalid username or password."

    return render_template("login.html", error=error)


@app.route("/logout", methods=["POST"])
@login_required()
def logout_page():

    log_audit(
        session.get("user"), "logout", "", "", request.remote_addr
    )

    session.clear()

    return redirect(url_for("login_page"))


@app.route("/api/audit")
@login_required("admin")
def api_audit():

    limit = request.args.get("limit", default=100, type=int) or 100

    return jsonify({

        "entries": [
            dict(entry) for entry in get_audit_log(limit=limit)
        ]

    })


# ==========================================
# 14. DASHBOARD ROUTE
# ==========================================

@app.route("/")
@login_required()
def dashboard():

    stats = get_stats()

    return render_template(
        "index.html",
        events=get_events(limit=50),
        total_detections=stats["total"],
        telegram_sent=stats["sent"],
        open_events=stats["open"],
        high_severity=stats["high_severity"],
        current_user=session.get("user"),
        current_role=session.get("role")
    )


# ==========================================
# 14. DETECTION API (BOUNDED)
# ==========================================

@app.route("/api/detections", methods=["GET", "DELETE"])
@login_required()
def api_detections():

    if request.method == "DELETE":

        if not is_admin():

            return jsonify({
                "success": False,
                "message": "Admin role required."
            }), 403

        try:

            removed = clear_detection_history()

        except Exception as error:

            logging.getLogger(__name__).exception(
                "Clear history failed"
            )

            return jsonify({
                "success": False,
                "message": str(error)
            }), 500

        log_audit(
            session.get("user"),
            "history_clear",
            "detection_events",
            (
                f"rows={removed['rows']} images={removed['images']} "
                f"clips={removed['clips']} skipped={removed['skipped']}"
            ),
            request.remote_addr
        )

        return jsonify({
            "success": True,
            "removed": removed
        })

    limit = request.args.get("limit", default=50, type=int) or 50

    offset = request.args.get("offset", default=0, type=int) or 0

    since_id = request.args.get("since_id", type=int)

    camera_filter = (
        request.args.get("camera_id")
        or request.args.get("camera")
        or None
    )

    severity_filter = request.args.get("severity") or None

    status_filter = request.args.get("status") or None

    label_filter = request.args.get("label") or None

    search_filter = request.args.get("search") or None

    class_filter = request.args.get("class_name") or None

    start_date = request.args.get("start_date") or None

    end_date = request.args.get("end_date") or None

    events = get_events(
        limit=limit,
        offset=offset,
        since_id=since_id,
        camera_id=camera_filter,
        severity=severity_filter,
        status=status_filter,
        label=label_filter,
        search=search_filter,
        class_name=class_filter,
        start_date=start_date,
        end_date=end_date
    )

    stats = get_stats()

    monitoring_active = is_monitoring_active()

    return jsonify({

        "total_detections": stats["total"],

        "telegram_sent": stats["sent"],

        "open_events": stats["open"],

        "high_severity": stats["high_severity"],

        "monitoring_active": monitoring_active,

        "monitoring_status": (
            "ACTIVE"
            if monitoring_active
            else "INACTIVE"
        ),

        "schedule": CONFIG.get("schedule", {}),

        "rules": [
            {
                "name": rule.get("name"),
                "type": rule.get("type"),
                "severity": rule.get("severity"),
                "enabled": rule.get("enabled", True)
            }
            for rule in CONFIG.get("rules", [])
        ],

        "label_stats": get_label_stats(),

        "incidents": get_incidents(limit=10),

        "alarm": ALARM.status(),

        "cameras": CAMERA_MANAGER.status(),

        "events": [

            {
                "id": event["id"],

                "detection_time": event["detection_time"],

                "image": Path(event["image_path"]).name,

                "telegram_status": event["telegram_status"],

                "event_type": event["event_type"],

                "severity": event["severity"],

                "rule_name": event["rule_name"],

                "dwell_seconds": event["dwell_seconds"],

                "status": event["status"],

                "sensor_confirmed": event["sensor_confirmed"],

                "incident_id": event["incident_id"],

                "acknowledged_at": event["acknowledged_at"],

                "resolved_at": event["resolved_at"],

                "label": event["label"],

                "notes": event["notes"],

                "clip": (
                    Path(event["clip_path"]).name
                    if event["clip_path"]
                    else None
                ),

                "clip_sha256": event["clip_sha256"],

                "camera_id": event["camera_id"],

                "class_name": event["class_name"],

                "person_count": event["person_count"]
            }

            for event in events

        ]

    })


# ==========================================
# 15. RESTRICTED ZONE API
# ==========================================

@app.route(
    "/api/zone",
    methods=["GET", "POST", "DELETE"]
)
@login_required()
def zone_api():

    if request.method in ("POST", "DELETE") and not is_admin():

        return jsonify({

            "success": False,

            "message": "Admin role required."

        }), 403

    worker = CAMERA_MANAGER.get(request.args.get("camera"))

    if worker is None:

        return jsonify({

            "success": False,

            "message": "Camera not found."

        }), 404

    if request.method == "GET":

        points = worker.zone.get()

        return jsonify({

            "camera_id": worker.id,

            "camera_name": worker.name,

            "points": points,

            "configured": len(points) >= 3

        })

    if request.method == "POST":

        data = request.get_json(silent=True) or {}

        points = data.get("points")

        if (
            not isinstance(points, list)
            or not (3 <= len(points) <= 20)
        ):

            return jsonify({

                "success": False,

                "message": "Select between 3 and 20 points."

            }), 400

        validated_points = []

        try:

            for point in points:

                if (
                    not isinstance(point, (list, tuple))
                    or len(point) != 2
                ):

                    raise ValueError("Invalid point")

                x = float(point[0])

                y = float(point[1])

                if not (0 <= x <= 1 and 0 <= y <= 1):

                    raise ValueError("Point outside image")

                validated_points.append([x, y])

        except (TypeError, ValueError):

            return jsonify({

                "success": False,

                "message": "Invalid polygon coordinates."

            }), 400

        try:

            worker.zone.save(validated_points)

            log_audit(
                session.get("user"),
                "zone_save",
                f"{worker.id}:zone",
                f"{len(validated_points)} points",
                request.remote_addr
            )

            print(
                f"Restricted Zone Saved | Camera: {worker.id} | "
                f"{len(validated_points)} points"
            )

            return jsonify({

                "success": True,

                "message": "Restricted Zone Saved Successfully!",

                "camera_id": worker.id,

                "points": validated_points

            })

        except OSError as error:

            return jsonify({

                "success": False,

                "message": str(error)

            }), 500

    if request.method == "DELETE":

        try:

            worker.zone.clear()

            log_audit(
                session.get("user"),
                "zone_clear",
                f"{worker.id}:zone",
                "",
                request.remote_addr
            )

            print(f"Restricted Zone Cleared | Camera: {worker.id}")

            return jsonify({

                "success": True,

                "camera_id": worker.id,

                "message": "Restricted Zone Cleared."

            })

        except OSError as error:

            return jsonify({

                "success": False,

                "message": str(error)

            }), 500


# ==========================================
# 16. VIDEO FEED
# ==========================================

@app.route("/video_feed")
@login_required()
def video_feed():

    worker = CAMERA_MANAGER.get(request.args.get("camera"))

    if worker is None:

        return jsonify({

            "success": False,

            "message": "Camera not found."

        }), 404

    return Response(
        generate_frames(worker),
        mimetype="multipart/x-mixed-replace; boundary=frame"
    )


@app.route("/api/cameras")
@login_required()
def api_cameras():

    return jsonify({

        "cameras": CAMERA_MANAGER.status(),

        "default": CAMERA_MANAGER.default_id

    })


# ==========================================
# 17. DETECTION IMAGE
# ==========================================

@app.route("/detections/<filename>")
@login_required()
def detection_image(filename):

    return send_from_directory(
        IMAGES_DIR,
        filename
    )


@app.route("/clips/<filename>")
@login_required()
def evidence_clip(filename):

    return send_from_directory(
        CLIPS_DIR,
        filename
    )


# ==========================================
# 18. INCIDENT + EVENT API
# ==========================================

@app.route("/api/incidents")
@login_required()
def api_incidents():

    limit = request.args.get("limit", default=50, type=int) or 50

    return jsonify({

        "incidents": get_incidents(limit=limit),

        "stats": get_label_stats()

    })


@app.route("/api/incidents/<incident_id>/<action>", methods=["POST"])
@login_required("admin")
def api_incident_action(incident_id, action):

    if action == "acknowledge":

        changed = acknowledge_incident(incident_id)

    elif action == "resolve":

        changed = resolve_incident(incident_id)

    else:

        return jsonify({

            "success": False,

            "message": "Unsupported incident action."

        }), 400

    log_audit(
        session.get("user"),
        f"incident_{action}",
        incident_id,
        f"{changed} events",
        request.remote_addr
    )

    return jsonify({

        "success": changed > 0,

        "changed": changed,

        "incident_id": incident_id

    })


@app.route("/api/events/<int:event_id>/<action>", methods=["POST"])
@login_required("admin")
def api_event_action(event_id, action):

    if action == "acknowledge":

        success = acknowledge_event(event_id)

    elif action == "resolve":

        success = resolve_event(event_id)

    elif action == "label":

        data = request.get_json(silent=True) or {}

        try:

            success = label_event(event_id, data.get("label"))

        except ValueError:

            return jsonify({

                "success": False,

                "message": "Label must be true_positive or false_alarm."

            }), 400

    else:

        return jsonify({

            "success": False,

            "message": "Unsupported event action."

        }), 400

    log_audit(
        session.get("user"),
        f"event_{action}",
        str(event_id),
        (request.get_json(silent=True) or {}).get("label") or "",
        request.remote_addr
    )

    return jsonify({

        "success": bool(success),

        "event_id": event_id

    })


# ==========================================
# 19. ALARM API
# ==========================================

@app.route("/api/alarm")
@login_required()
def api_alarm_status():

    return jsonify(ALARM.status())


@app.route("/api/alarm/mode", methods=["POST"])
@login_required("admin")
def api_alarm_mode():

    data = request.get_json(silent=True) or {}

    mode = str(data.get("mode", "")).strip().lower()

    if not ALARM.valid_mode(mode):

        return jsonify({

            "success": False,

            "message": "Mode must be disarmed, away or stay."

        }), 400

    try:

        status = ALARM.set_mode(mode, session.get("user"))

    except RuntimeError as error:

        return jsonify({

            "success": False,

            "message": str(error)

        }), 400

    return jsonify({"success": True, "alarm": status})


@app.route("/api/alarm/silence", methods=["POST"])
@login_required("admin")
def api_alarm_silence():

    return jsonify({

        "success": True,

        "alarm": ALARM.silence(session.get("user"))

    })


@app.route("/api/alarm/clear", methods=["POST"])
@login_required("admin")
def api_alarm_clear():

    return jsonify({

        "success": True,

        "alarm": ALARM.clear(session.get("user"))

    })


@app.route("/api/alarms")
@login_required()
def api_alarms():

    limit = request.args.get("limit", default=50, type=int) or 50

    return jsonify({

        "alarms": [
            dict(alarm) for alarm in get_alarms(limit=limit)
        ]

    })


# ==========================================
# 20. IOT API
# ==========================================

@app.route("/api/iot/status")
@login_required()
def api_iot_status():

    return jsonify(IOT_HUB.status())


@app.route("/api/iot/devices")
@login_required()
def api_iot_devices():

    devices = IOT_HUB.devices_snapshot()

    return jsonify({

        "devices": devices,

        "count": len(devices)

    })


@app.route("/api/iot/events")
@login_required()
def api_iot_events():

    limit = request.args.get("limit", default=50, type=int) or 50

    return jsonify({

        "events": [
            dict(event) for event in get_iot_events(limit=limit)
        ]

    })


@app.route("/api/iot/command", methods=["POST"])
@login_required("admin")
def api_iot_command():

    data = request.get_json(silent=True) or {}

    action = str(data.get("action", "")).strip()

    if action == "siren_off":

        targets = IOT_HUB.stop_siren()

    elif action in ("siren_on", "trigger"):

        targets = IOT_HUB.trigger_siren(
            duration=data.get("duration")
        )

    elif action:

        targets = IOT_HUB.trigger_action(
            action,
            duration=data.get("duration"),
            device_ids=data.get("device_ids")
        )

    else:

        return jsonify({

            "success": False,

            "message": "An action is required."

        }), 400

    log_audit(
        session.get("user"),
        "iot_command",
        action,
        str(targets),
        request.remote_addr
    )

    return jsonify({

        "success": bool(targets),

        "targets": targets,

        "message": (
            "Command sent."
            if targets
            else "No online devices matched this action."
        )

    })


# ==========================================
# 21. CAMERA MANAGER + START APPLICATION
# ==========================================

CAMERA_MANAGER = CameraManager(
    CONFIG,
    PROJECT_DIR,
    CLIPS_DIR,
    on_event=handle_camera_event,
    on_schedule=lambda active: IOT_HUB.set_armed(active)
)

if __name__ == "__main__":

    logger = configure_logging(PROJECT_DIR)

    environment_name = get_environment_name()

    logger.info(
        "Starting Smart CCTV AI System (environment: %s)...",
        environment_name
    )

    if (
        environment_name != "development"
        and environment_config_path(CONFIG_PATH) is not None
        and not environment_config_path(CONFIG_PATH).exists()
    ):
        logger.warning(
            "Environment config file not found: %s",
            environment_config_path(CONFIG_PATH)
        )

    initialize_database()

    print("Starting Smart CCTV AI System...")

    generated_password = ensure_credentials(CONFIG, PROJECT_DIR / ".env")

    if generated_password:

        logger.warning("FIRST RUN: admin credentials generated")

        print("=" * 60)

        print("FIRST RUN: admin credentials generated")

        print(f"  username: {CONFIG['security'].get('username')}")

        print(f"  password: {generated_password}")

        print("  Hash saved to .env. Change the password with:")

        print("    python tools/set_password.py")

        print("=" * 60)

    IOT_HUB.start()

    ALARM.start()

    telegram_thread = threading.Thread(
        target=telegram_worker,
        daemon=True,
        name="TelegramWorker"
    )

    telegram_thread.start()

    retention_thread = threading.Thread(
        target=retention_worker,
        daemon=True,
        name="RetentionWorker"
    )

    retention_thread.start()

    CAMERA_MANAGER.start()

    server = CONFIG.get("server", {})

    host = os.getenv("SMARTCCTV_HOST", server.get("host", "127.0.0.1"))

    port = int(os.getenv("SMARTCCTV_PORT", server.get("port", 5000)))

    threads = int(os.getenv("SMARTCCTV_THREADS", server.get("threads", 8)))

    try:

        try:

            from waitress import serve

        except ImportError:

            logger.warning(
                "waitress is not installed; using Flask dev server"
            )

            app.run(
                host=host,
                port=port,
                debug=False,
                threaded=True,
                use_reloader=False
            )

        else:

            logger.info("Serving dashboard on http://%s:%s", host, port)

            serve(app, host=host, port=port, threads=threads)

    except KeyboardInterrupt:

        logger.info("Stopping Smart CCTV AI...")

        print("Stopping Smart CCTV AI...")

    finally:

        logger.info("Shutting down workers")

        camera_running = False

        CAMERA_MANAGER.stop()

        print("Waiting for Telegram Queue...")

        ALERT_QUEUE.join()

        ALERT_QUEUE.put(None)

        telegram_thread.join(timeout=5)

        ALARM.stop()

        IOT_HUB.stop()

        print("Smart CCTV AI System Stopped!")
