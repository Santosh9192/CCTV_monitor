# Smart CCTV AI

An on-premise AI security appliance: person detection with a rules engine,
MQTT-connected physical sensors, and a live dashboard. Designed to run on a
single modest machine (8 GB RAM, CPU only) with no cloud dependency.

```
  IP camera / webcam          ESP32 sensors / siren
          |                            |
          v                            v
   YOLOv8 + ByteTrack          MQTT (embedded broker)
          |                            |
          +----> Rule Engine <---- Sensor correlation
          |        (zone / dwell / line crossing)
          v
   SQLite events + evidence JPEGs + Telegram alerts
          |
          v
   Flask dashboard (live video, zones, devices, history)
```

## Quick start

```bash
python -m venv venv
venv/Scripts/pip install -r requirements.txt          # Windows
# source venv/bin/activate && pip install -r requirements.txt   # Linux/macOS

cp .env.example .env                                 # then edit .env

python app/smart_cctv.py
```

Open <http://127.0.0.1:5000>. The model and app run from the project root.

On first start the app generates an admin password and prints it once in the
console (the hash goes to `.env` as `SMARTCCTV_PASSWORD_HASH`). Sign in with
that password, or set `SMARTCCTV_PASSWORD` in `.env`.

To set your own password (minimum 12 characters):

```bash
python tools/set_password.py              # prompts for a password
python tools/set_password.py --generate   # random password, printed once
```

Restart the app after you change the password.

Optional read-only account: set `SMARTCCTV_VIEWER_PASSWORD` (username
`viewer`). Viewers can watch the stream and read APIs but cannot acknowledge
events, move the zone, or command the siren.

## No hardware? Run the simulator

The app starts an embedded MQTT broker on `127.0.0.1:1883` by default, so a
full IoT demo needs no extra installs and no devices:

```bash
python app/iot_simulator.py          # publishes pir1, door1, siren1
```

Simulated devices appear on the dashboard within a few seconds and respond to
the **Test Siren** / **Stop Siren** buttons. The **Test Siren** button also
plays a siren sound on the PC speaker for the siren duration.

## Configuration (`app/config.json`)

All runtime behaviour lives here; restart after editing.

| Section | Key | Meaning |
|---|---|---|
| `camera` | `source` | `0` for webcam, or an RTSP URL string (`rtsp://user:pass@ip:554/stream`) |
| | `target_fps` | Inference/stream rate. 8 is comfortable on CPU; lower it for 8 GB boxes under load. |
| | `reconnect_seconds` | Retry delay when the camera drops |
| `cameras` | list | Optional multi-camera list. Each item has `id`, `name`, `source`, `enabled`. When empty, the `camera` section is used as camera `cam1`. |
| `detection` | `backend`, `model`, `imgsz`, `conf` | `backend` is `auto` (OpenVINO → ONNX → PyTorch), or force `openvino`, `onnx`, `pt` |
| `security` | `enabled`, `username`, `password_hash`, `session_hours` | Dashboard/API sign-in. `password_hash` is written automatically on first run |
| `incidents` | `group_window_seconds` | How long one tracked person keeps the same incident ID |
| `alarm` | `enabled`, `mode` | Alarm panel on/off and starting mode |
| | `entry_delay_seconds`, `exit_delay_seconds` | Delays before an alarm or before sensors count |
| | `siren_seconds` | How long the siren sounds before auto-off |
| | `camera_min_severity` | Lowest camera severity that raises an alarm in away mode |
| | `away_sensor_types`, `stay_sensor_types` | Which device types count in each mode |
| `schedule` | `start`, `end` | Monitoring window. `start == end` means 24/7. Overnight windows (`22:30`–`06:00`) are supported. |
| `alerts` | `min_severity` | Lowest severity that still sends Telegram |
| `storage` | `retention_days`, `max_events` | Old events, JPEGs and clips are pruned automatically |
| | `clip_enabled`, `clip_pre_seconds`, `clip_post_seconds` | Evidence video around each event (default 5 s before, 10 s after) |
| | `clip_max_width`, `clip_quality` | Clip resolution and JPEG quality of buffered frames |
| `iot` | `enabled`, `embedded_broker`, `broker_host`, `broker_port`, `site_id` | Broker and site namespace |
| | `correlation_window_seconds` | How recent a sensor trigger must be to confirm a camera detection |
| | `offline_after_seconds` | Silence (no status/heartbeat) before a device is shown offline |
| | `confirm_severity` | Severity a detection is raised to when a sensor confirms it |
| | `siren_action`, `siren_duration_seconds`, `siren_device_types` | Actuator behaviour |
| | `home_assistant`, `detection_clear_seconds` | MQTT discovery for HA and how long the detection sensor stays on |
| | `tls` | `enabled`, `ca_cert`, `insecure` for an external TLS broker |
| | `username`, `password` | MQTT credentials for an external broker |
| `rules` | list | See below |

### Rules

Every rule has `name`, `type`, `severity`, `cooldown_seconds`, `enabled`, and an
optional `schedule` override.

- `zone_intrusion` — person inside the restricted zone for `confirm_frames`
  consecutive frames. Exits after `exit_seconds` outside.
- `dwell` — loitering: inside the zone continuously for `min_seconds`.
  Fires once per episode.
- `line_crossing` — crosses the segment `line: [[x1,y1],[x2,y2]]`
  (normalized 0–1). `direction: any | in | out`.

Draw the restricted zone in the dashboard; save it and the red overlay updates
live. Each camera has its own zone file under `recordings/zones/<camera_id>.json`.

## Environments (development / production)

`SMARTCCTV_ENV` selects the environment. Default is `development`.

| Environment | Files loaded (in order) | Camera source |
|---|---|---|
| `development` | `DEFAULTS`, `app/config.json` | Webcam (`0`) |
| `production` | `DEFAULTS`, `app/config.json`, `app/config.production.json` | RTSP URLs |

The production overlay merges on top of `app/config.json`, so it only needs
the keys that differ. `app/config.production.json` is in `.gitignore`; copy
`app/config.production.example.json` and replace `USER`, `PASSWORD` and
`CAMERA_IP` with your real camera details.

Production also sets `iot.embedded_broker` to `false` so the app connects to
your own MQTT broker. Put the broker user and password in `.env` as
`MQTT_USERNAME` and `MQTT_PASSWORD`.

For HTTPS, set `SMARTCCTV_COOKIE_SECURE=1` in `.env` after you put Caddy or
Nginx in front of the app.

## Multiple cameras

Add cameras in `app/config.json`:

```json
"cameras": [
  {"id": "cam1", "name": "Main Entrance", "source": 0, "enabled": true},
  {"id": "cam2", "name": "Back Yard", "source": "rtsp://user:pass@ip:554/stream", "enabled": true}
]
```

Each camera runs its own worker thread, model, rule engine, clip recorder, live
frame buffer and restricted zone (`recordings/zones/<camera_id>.json`). A camera
that drops or fails retries on its own and does not stop the other cameras.
The dashboard shows a camera selector above the live feed; switching cameras
switches the live stream, the zone editor and the camera tag on history items.
On upgrade, the first camera copies the legacy `recordings/restricted_zone.json`.

Use `?camera=<id>` on `/api/zone`, `/video_feed` and `/api/detections` to target
one camera. `GET /api/cameras` returns each camera's state, error, FPS and zone
status. Each extra camera adds RAM and CPU load: expect about 400 MB and one
CPU core per camera on the 416 px CPU model, so test the load on an 8 GB machine.

## Alarm system

A real control panel sits above the camera rules.

| Mode | What can raise an alarm |
|---|---|
| `disarmed` | Nothing. Events are still recorded. |
| `away` | Door, window, PIR sensors and camera rules |
| `stay` | Perimeter sensors only (door, window) |

Timings:

- **Exit delay** (`exit_delay_seconds`, 30) - time to leave after arming. Sensors are ignored.
- **Entry delay** (`entry_delay_seconds`, 30) - time to disarm after a door opens. Motion during this time raises the alarm immediately.
- **Siren** (`siren_seconds`, 120) - the siren stops by itself, but the alarm stays active until an operator clears it. On a PC, the siren also plays a sound on the PC speaker.

An alarm is one record with `active`, `silenced`, or `cleared` status. Repeat triggers join the same alarm. Silence stops the siren; Clear closes the alarm. Each action goes to the audit log. The mode is saved, so a restart keeps `away` or `stay`.

In away mode, a camera event raises an alarm only when its severity is at least
`alarm.camera_min_severity` (default high) and its rule type is zone intrusion,
line crossing, or multiple persons. Loitering never raises an alarm. Telegram
alerts are separate: they are sent for every event with severity `alerts.min_severity`
(default low) or higher.

The panel is on the dashboard. It is also a Home Assistant alarm panel on MQTT (`cmd/alarm` accepts `arm_away`, `arm_stay`, `disarm`, `silence`, `clear`).

## Inference backends

The app exports and benchmarks three backends. `backend: "auto"` picks the
fastest available file, so no config change is needed after exporting.

```bash
python tools/benchmark_inference.py yolov8n.pt
python tools/benchmark_inference.py yolov8n.onnx
python tools/benchmark_inference.py yolov8n_openvino_model
```

Measured on the 8 GB target (i5-1145G7, 416 px, CPU):

| Backend | Median | FPS | Peak RSS |
|---|---|---|---|
| PyTorch `.pt` | 108 ms | 9.2 | 373 MB |
| ONNX Runtime | 93 ms | 10.7 | 382 MB |
| OpenVINO | 77 ms | 12.9 | 435 MB |

To recreate the exports:

```bash
python -c "from ultralytics import YOLO; YOLO('yolov8n.pt').export(format='onnx', imgsz=416)"
python -c "from ultralytics import YOLO; YOLO('yolov8n.pt').export(format='openvino', imgsz=416)"
```

## Hardware (ESP32)

Firmware: [`firmware/esp32_sensor/esp32_sensor.ino`](firmware/esp32_sensor/esp32_sensor.ino)

| Signal | ESP32 pin |
|---|---|
| PIR output | GPIO 27 |
| Reed/door contact | GPIO 25 (to GND) |
| Relay (siren) | GPIO 26 |
| Status LED | GPIO 2 |

Install **PubSubClient** in the Arduino IDE, set the WiFi credentials, the PC's
LAN IP as `MQTT_HOST`, a unique `DEVICE_ID`, and flash. The device publishes a
retained online status, a Last Will so it shows offline when it dies, heartbeats
every 15 s, motion/door events, and listens for siren commands.

Run the app with `broker_host` set to `0.0.0.0` if sensors are on the LAN (the
embedded broker binds the configured address).

## MQTT contract

Base: `smartcctv/<site_id>`

| Topic | Direction | Payload |
|---|---|---|
| `devices/<id>/status` | device → server | `{"online":true,"type":"pir","name":"Hallway","firmware":"1.0","rssi":-55}` (retained) |
| `devices/<id>/event` | device → server | `{"type":"motion","value":1,"severity":"medium"}` |
| `devices/<id>/telemetry` | device → server | `{"rssi":-60}` |
| `devices/<id>/cmd` | server → device | `{"action":"siren_on","duration":30}` |
| `status/hub` | server → broker | `online` / `offline` (retained, Last Will) |
| `state/detection`, `state/armed`, `state/siren` | server → broker | `ON` / `OFF` (retained) |
| `cmd/siren` | broker → server | `ON` / `OFF` (Home Assistant switch) |

Supported actions: `siren_on`, `siren_off`, `trigger`, or any custom action
published to a specific device.

### Home Assistant

With `iot.home_assistant.enabled`, the hub publishes retained discovery
configs for three entities: detection (motion), monitoring active (running),
and a siren switch that publishes to `cmd/siren`. Start Home Assistant with the
MQTT integration pointed at the same broker and they appear automatically.

## HTTP API

| Endpoint | Description |
|---|---|
| `GET /api/detections?limit=&offset=&since_id=&camera=&start_date=&end_date=` | Bounded event feed plus stats, schedule and camera states. `start_date` and `end_date` are `YYYY-MM-DD` and filter by detection time (inclusive). |
| `GET /api/cameras` | Camera list with state, FPS, error and zone status |
| `GET/POST/DELETE /api/zone?camera=` | Restricted zone for one camera (default: first camera) |
| `GET /video_feed?camera=` | Live MJPEG stream for one camera (login required) |
| `GET /api/iot/status` | Broker/connection status |
| `GET /api/iot/devices` | Device registry with online state |
| `GET /api/iot/events?limit=` | Recent sensor events |
| `POST /api/iot/command` | `{"action":"siren_on","duration":30}` |
| `GET /api/incidents?limit=` | Grouped incidents plus precision / false-alarm stats |
| `POST /api/incidents/<id>/acknowledge\|resolve` | Bulk incident lifecycle |
| `POST /api/events/<id>/acknowledge\|resolve` | Single event lifecycle |
| `POST /api/events/<id>/label` | `{"label":"true_positive"}` or `{"label":"false_alarm"}` |
| `GET /api/alarm` | Alarm mode, active alarm, entry countdown |
| `POST /api/alarm/mode` | `{"mode":"away"}` (also `stay`, `disarmed`) |
| `POST /api/alarm/silence` | Stop the siren, keep the alarm |
| `POST /api/alarm/clear` | Close the active alarm |
| `GET /api/alarms?limit=` | Alarm history |
| `GET /api/audit?limit=` | Audit trail (admin only) |
| `GET /health` | Health check (no login): app status and camera states |
| `GET /clips/<file>` | Evidence video (login required) |

## Data

SQLite (`recordings/events.db`, WAL mode) holds detection events and the IoT
registry. Evidence JPEGs are downscaled and quality-compressed. A background
worker deletes anything older than `retention_days` or beyond `max_events`,
along with its image and clip, then vacuums the database. A row whose clip is
currently locked (for example mid-download on Windows) is kept so the next
prune retries it; orphan clips are swept after an hour.

When all detection history is deleted (clear history or prune to empty), the
event ID counter resets to 1. If locked-clip rows remain, IDs continue after
the highest remaining ID to avoid duplicates.

Events carry an `incident_id` so one person's zone/dwell/line events group into
a single incident, plus lifecycle fields (`status`, `acknowledged_at`,
`resolved_at`, `label`). Evidence clips are MP4 files under
`recordings/clips/` with a SHA-256 hash stored next to the event.

The Detection History page supports filters: camera, severity, status, search
text, and a date range (from/to, inclusive). Invalid date values are ignored.

## Security notes

- The dashboard, live stream, evidence images/clips and all APIs require a
  session login. Admin can change the zone, acknowledge events, and command
  the siren; the optional viewer account is read-only.
- Actions (login, zone changes, event/incident lifecycle, alarm arm/disarm/
silence/clear, siren commands) are written to the `audit_log` table and
exposed at `GET /api/audit`.
- Credentials: set `SMARTCCTV_USER` / `SMARTCCTV_PASSWORD` in `.env`, or let
  the first run generate a password. Only a hash is kept (`SMARTCCTV_PASSWORD_HASH`
  in `.env`). The Flask session secret is kept in `recordings/.session_secret`.
- `.env`, `app/config.json`, `recordings/` and model files are in `.gitignore`.
- All POST/PUT/PATCH/DELETE requests (pages and API) need a CSRF token.
  Pages send it in a hidden `csrf_token` field or `X-CSRF-Token` header.
- Login is rate-limited: 5 failures per IP in 15 minutes, then HTTP 429.
- Session cookies are `HttpOnly` and `SameSite=Lax`. Set
  `SMARTCCTV_COOKIE_SECURE=1` when you serve the dashboard over HTTPS.
- Telegram credentials are read from `.env` or environment variables only.
  This includes `tools/person_test.py` and `tools/telegram_test.py`.
- The embedded broker allows anonymous connections; it is intended for a
  trusted local network. Use an external broker with TLS
  (`iot.tls.enabled`) and per-device credentials for production.

## Camera test checklist (webcam)

Run the automated checks in the project environment:

```bash
python tools/camera_check.py                    # webcam + simulation
python tools/camera_check.py --skip-webcam      # simulation only
```

It prints PASS/FAIL for:

- **webcam:** the source opens, frame size, and capture FPS.
- **model:** model path, load time, median inference time, tracking works.
- **cpu soak:** detection FPS and CPU use (percent of one core) for the soak
  period (`--seconds`, default 8).
- **reconnect:** a simulated camera drops and the worker opens it again
  (states: `running`, `reconnecting`, then `running`).
- **no_camera state:** a missing source reports `no_camera`.
- **two cameras:** two simulated cameras run at the same time.
- **legacy config fallback:** no `cameras` list uses `camera.source` as `cam1`.

The simulation uses a fake camera and a fake model. It checks the worker
logic, not camera hardware.

Manual steps:

1. Start `python app/smart_cctv.py` and open `http://127.0.0.1:5000`.
2. Walk in front of the webcam. A green `PERSON | ID` box must follow you.
3. Set a restricted zone. Walk inside it. A red `INTRUSION` box and an
   event in History must appear.
4. Unplug the webcam. `/health` must show `reconnecting` or `no_camera`.
5. Plug the webcam back in. Within `camera.reconnect_seconds` (default 5 s)
   the state must return to `running` and video must return.
6. Watch Task Manager CPU while one camera runs.
7. For a second simulated camera, add a camera with a video file path as
   `source` in `app/config.json` (two webcam users often cannot open
   webcam `0` twice on Windows).

## Backup

```bash
python tools/backup.py                  # save to backups/backup-<date>/
python tools/backup.py --dest D:/backup # save under another folder
python tools/backup.py --keep 5         # keep only 5 latest backups
```

The backup holds `events.db` (copied with the SQLite backup API, safe while
the app runs), `recordings/restricted_zone.json`, `app/config.json`,
`app/config.production.json`, and `recordings/zones/`. `backups/` is in
`.gitignore`. `.env` is not copied because it holds secrets.

Restore: stop the app, copy the files back to the same paths, start the app.

## Production setup

- **Server:** `python app/smart_cctv.py` uses Waitress (`requirements.txt`).
  Flask's dev server is only a fallback when Waitress is not installed.
  Set `SMARTCCTV_HOST`, `SMARTCCTV_PORT`, `SMARTCCTV_THREADS` in `.env`
  (defaults: `127.0.0.1`, `5000`, `8`).
- **HTTPS:** keep the app on `127.0.0.1` and put Caddy or Nginx in front for
  TLS. Then set `SMARTCCTV_COOKIE_SECURE=1`.
- **Logs:** rotating file `recordings/logs/smart_cctv.log` (5 MB x 5) plus
  console. Set `SMARTCCTV_LOG_LEVEL` to change verbosity.
- **Health:** point your uptime monitor at `GET /health`.
- **Start on boot:** run the start command from Windows Task Scheduler or
  NSSM. The app has no built-in service wrapper.

## Resource notes (8 GB class machine)

Measured on the target machine: OpenVINO backend ≈ 435 MB peak and ~77 ms per
416 px inference (≈13 FPS); PyTorch ≈ 373 MB and ~108 ms (≈9 FPS). ONNX sits in
between. The pipeline is intentionally single-process and single-camera.
Retention, bounded API reads, evidence downscaling, and the JPEG-based pre-roll
buffer keep disk and memory flat over time.
