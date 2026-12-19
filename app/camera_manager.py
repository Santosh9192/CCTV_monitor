"""Multi-camera detection manager for Smart CCTV AI.

Each configured camera runs in its own worker thread with:
  * its own video source and YOLO model instance
  * its own restricted zone file (recordings/zones/<camera_id>.json)
  * its own rule engine, clip recorder and live frame buffer

The first camera inherits the legacy recordings/restricted_zone.json zone
when the new zone file does not exist yet.
"""

import json
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from ultralytics import YOLO

from clip_recorder import ClipRecorder
from event_logger import update_event_clip
from rules_engine import RuleEngine, in_schedule


# ==================================
# HELPERS
# ==================================

def _safe_camera_id(value, fallback):

    cleaned = re.sub(
        r"[^a-zA-Z0-9_-]+",
        "_",
        str(value or "").strip()
    ).strip("_")

    return cleaned[:40] or fallback


def _coerce_source(source):

    if isinstance(source, str) and source.isdigit():
        return int(source)

    return source


def describe_source(source):

    if isinstance(source, int):
        return "webcam"

    if not source:
        return "none"

    return "network stream"


def normalize_cameras(config, project_dir):
    """Return the camera list, falling back to the legacy single camera.

    `cameras` is optional. When it is empty or missing, the old
    `camera.source` setting is used and exposed as camera `cam1`.
    """

    project_dir = Path(project_dir)

    zones_dir = project_dir / "recordings" / "zones"

    legacy_zone = project_dir / "recordings" / "restricted_zone.json"

    raw = config.get("cameras")

    cameras = []

    if isinstance(raw, list):

        for index, item in enumerate(raw):

            if not isinstance(item, dict):
                continue

            camera_id = _safe_camera_id(item.get("id"), f"cam{index + 1}")

            existing = {camera["id"] for camera in cameras}

            base = camera_id

            suffix = 2

            while camera_id in existing:

                camera_id = f"{base}_{suffix}"

                suffix += 1

            cameras.append({
                "id": camera_id,
                "name": str(item.get("name") or f"Camera {len(cameras) + 1}"),
                "source": _coerce_source(item.get("source", 0)),
                "enabled": bool(item.get("enabled", True)),
                "zone_file": zones_dir / f"{camera_id}.json"
            })

    if not cameras:

        legacy = config.get("camera", {}) or {}

        cameras.append({
            "id": "cam1",
            "name": "Camera 1",
            "source": _coerce_source(legacy.get("source", 0)),
            "enabled": True,
            "zone_file": zones_dir / "cam1.json"
        })

    # Keep existing single-camera zones after the upgrade.
    if cameras and legacy_zone.exists():

        first = cameras[0]

        if not first["zone_file"].exists():

            try:

                first["zone_file"].parent.mkdir(
                    parents=True,
                    exist_ok=True
                )

                first["zone_file"].write_text(
                    legacy_zone.read_text(encoding="utf-8"),
                    encoding="utf-8"
                )

                print(
                    "Legacy restricted zone copied to "
                    f"{first['zone_file']}"
                )

            except OSError as error:

                print("Zone Migration Error:", error)

    return cameras


def draw_zone_overlay(frame, points):
    """Draw the restricted zone polygon on a frame."""

    if len(points) < 3:

        cv2.putText(
            frame,
            "SET RESTRICTED ZONE FROM DASHBOARD",
            (15, 35),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (0, 165, 255),
            2
        )

        return frame

    height, width = frame.shape[:2]

    polygon_array = np.array(
        [
            [int(point[0] * width), int(point[1] * height)]
            for point in points
        ],
        dtype=np.int32
    )

    overlay = frame.copy()

    cv2.fillPoly(overlay, [polygon_array], (0, 0, 255))

    frame = cv2.addWeighted(overlay, 0.15, frame, 0.85, 0)

    cv2.polylines(frame, [polygon_array], True, (0, 0, 255), 2)

    cv2.putText(
        frame,
        "RESTRICTED AREA",
        (15, 35),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.7,
        (0, 0, 255),
        2
    )

    return frame


def resolve_model_path(detection, project_dir):
    """Pick the fastest available model backend.

    Order: explicit backend, OpenVINO, ONNX, then the original .pt.
    """

    requested = Path(detection.get("model", "yolov8n.pt"))

    backend = str(detection.get("backend", "auto")).lower()

    stem = requested.stem

    candidates = {
        "openvino": Path(project_dir) / f"{stem}_openvino_model",
        "onnx": Path(project_dir) / f"{stem}.onnx",
        "pt": Path(project_dir) / requested.name
    }

    order = (
        [backend]
        if backend in candidates
        else ["openvino", "onnx", "pt"]
    )

    for name in order:

        candidate = candidates[name]

        if candidate.exists():

            print(f"Model Backend: {name} -> {candidate}")

            return str(candidate)

    return str(candidates["pt"])


# ==================================
# PER-CAMERA ZONE STORE
# ==================================

class ZoneStore:
    """Thread-safe restricted zone for one camera."""

    def __init__(self, file_path):

        self.file_path = Path(file_path)

        self.lock = threading.Lock()

        self.points = []

        self.load()

    def load(self):

        if not self.file_path.exists():
            return

        try:

            data = json.loads(
                self.file_path.read_text(encoding="utf-8")
            )

            points = data.get("points", [])

            if isinstance(points, list) and len(points) >= 3:

                with self.lock:
                    self.points = points

                print(f"Restricted Zone Loaded: {self.file_path}")

        except (OSError, ValueError) as error:

            print("Zone Loading Error:", error)

    def get(self):

        with self.lock:

            return [list(point) for point in self.points]

    def save(self, points):

        self.file_path.parent.mkdir(parents=True, exist_ok=True)

        data = {
            "points": points,
            "updated_at": datetime.now().isoformat()
        }

        self.file_path.write_text(
            json.dumps(data, indent=4),
            encoding="utf-8"
        )

        with self.lock:
            self.points = [list(point) for point in points]

    def clear(self):

        if self.file_path.exists():
            self.file_path.unlink()

        with self.lock:
            self.points = []

    def configured(self):

        with self.lock:
            return len(self.points) >= 3

    @staticmethod
    def inside(points, x, y, frame_width, frame_height):

        if len(points) < 3:
            return False

        polygon = [
            [
                int(point[0] * frame_width),
                int(point[1] * frame_height)
            ]
            for point in points
        ]

        contour = np.array(
            polygon,
            dtype=np.int32
        ).reshape((-1, 1, 2))

        result = cv2.pointPolygonTest(
            contour,
            (float(x), float(y)),
            False
        )

        return result >= 0


# ==================================
# CAMERA WORKER
# ==================================

class CameraWorker:
    """One camera pipeline: capture, detection, rules, clips, frame feed."""

    def __init__(
        self,
        camera,
        config,
        project_dir,
        clip_dir,
        on_event,
        stop_event,
        on_schedule=None
    ):

        self.id = camera["id"]

        self.name = camera["name"]

        self.source = camera["source"]

        self.enabled = bool(camera.get("enabled", True))

        self.config = config

        self.project_dir = Path(project_dir)

        self.zone = ZoneStore(camera["zone_file"])

        self.on_event = on_event

        self.on_schedule = on_schedule

        self.stop_event = stop_event

        storage = config.get("storage", {}) or {}

        camera_cfg = config.get("camera", {}) or {}

        self.clip_recorder = ClipRecorder(
            clip_dir,
            enabled=bool(storage.get("clip_enabled", True)),
            pre_seconds=float(storage.get("clip_pre_seconds", 5)),
            post_seconds=float(storage.get("clip_post_seconds", 10)),
            fps=float(camera_cfg.get("target_fps", 8)),
            max_width=int(storage.get("clip_max_width", 640)),
            quality=int(storage.get("clip_quality", 70))
        )

        self.latest_frame = None

        self.frame_lock = threading.Lock()

        self.state = "starting"

        self.error = None

        self.last_frame_at = None

        self._fps_times = deque(maxlen=60)

        self._thread = None

    # ==================================
    # LIFECYCLE
    # ==================================

    def start(self):

        if not self.enabled:

            self.state = "disabled"

            print(f"Camera {self.id} is disabled")

            return

        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name=f"Camera-{self.id}"
        )

        self._thread.start()

    def stop(self):

        self.stop_event.set()

        if self._thread is not None:
            self._thread.join(timeout=5)

    def _open_capture(self):

        source = self.source

        if isinstance(source, str) and source.isdigit():
            source = int(source)

        return cv2.VideoCapture(source)

    def _set_state(self, state, error=None):

        if self.state != state or error != self.error:

            if state in ("error", "no_camera", "reconnecting"):

                print(
                    f"Camera {self.id} state: {state}"
                    + (f" ({error})" if error else "")
                )

        self.state = state

        self.error = error

    def _publish_frame(self, frame):

        with self.frame_lock:
            self.latest_frame = frame.copy()

    def get_frame(self):

        with self.frame_lock:

            if self.latest_frame is None:
                return None

            return self.latest_frame.copy()

    # ==================================
    # DETECTION LOOP
    # ==================================

    def _run(self):

        detection = self.config.get("detection", {}) or {}

        camera_cfg = self.config.get("camera", {}) or {}

        schedule = self.config.get("schedule", {}) or {}

        try:

            print(f"Camera {self.id}: loading YOLO model...")

            model = YOLO(
                resolve_model_path(detection, self.project_dir)
            )

            print(f"Camera {self.id}: model loaded")

        except Exception as error:

            self._set_state("error", str(error))

            print(f"Camera {self.id} model load error:", error)

            return

        engine = RuleEngine(
            self.config,
            zone_provider=self.zone.get,
            schedule=schedule
        )

        alerts_cfg = self.config.get("alerts", {}) or {}

        alert_classes = {
            str(name).strip().lower()
            for name in (alerts_cfg.get("classes") or [])
            if str(name).strip()
        }

        if not alert_classes:

            alert_classes = {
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
            }

        model_names = getattr(model, "names", None) or {}

        target_fps = max(1.0, float(camera_cfg.get("target_fps", 8)))

        min_interval = 1.0 / target_fps

        reconnect_delay = max(
            1.0,
            float(camera_cfg.get("reconnect_seconds", 5))
        )

        cap = None

        last_detection_time = 0.0

        previous_monitoring_status = None

        try:

            while not self.stop_event.is_set():

                if cap is None or not cap.isOpened():

                    if cap is not None:
                        cap.release()

                    self._set_state(
                        "no_camera",
                        "Camera not found or stream unavailable"
                    )

                    cap = self._open_capture()

                    if not cap.isOpened():

                        cap.release()

                        cap = None

                        self.stop_event.wait(reconnect_delay)

                        continue

                    self._set_state("starting")

                    engine.reset()

                ret, frame = cap.read()

                if not ret:

                    print(
                        f"Camera {self.id}: frame error, reconnecting..."
                    )

                    self._set_state("reconnecting")

                    cap.release()

                    cap = None

                    self.stop_event.wait(reconnect_delay)

                    continue

                now = time.monotonic()

                if now - last_detection_time < min_interval:
                    continue

                last_detection_time = now

                self.last_frame_at = time.time()

                self._fps_times.append(self.last_frame_at)

                height, width = frame.shape[:2]

                monitoring_active = in_schedule(
                    datetime.now().time(),
                    schedule
                )

                if monitoring_active != previous_monitoring_status:

                    print(
                        f"Camera {self.id}: monitoring "
                        + ("ACTIVE" if monitoring_active else "INACTIVE")
                    )

                    previous_monitoring_status = monitoring_active

                    engine.reset()

                    if self.on_schedule:

                        try:
                            self.on_schedule(monitoring_active)
                        except Exception as error:
                            print("Schedule Callback Error:", error)

                zone_points = self.zone.get()

                frame = draw_zone_overlay(frame, zone_points)

                if not monitoring_active:

                    cv2.putText(
                        frame,
                        "MONITORING INACTIVE",
                        (15, height - 20),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.7,
                        (0, 0, 255),
                        2
                    )

                    self._publish_frame(frame)

                    self._set_state("running")

                    continue

                if len(zone_points) < 3:

                    engine.reset()

                    cv2.putText(
                        frame,
                        "RESTRICTED ZONE NOT CONFIGURED",
                        (15, height - 20),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.6,
                        (0, 165, 255),
                        2
                    )

                    self._publish_frame(frame)

                    self._set_state("running")

                    continue

                results = model.track(
                    frame,
                    persist=True,
                    tracker="bytetrack.yaml",
                    classes=detection.get("classes", [0]),
                    imgsz=detection.get("imgsz", 416),
                    conf=detection.get("conf", 0.40),
                    device="cpu",
                    verbose=False
                )

                visible_tracks = set()

                visible_persons = set()

                active_alerts = 0

                for result in results:

                    if result.boxes is None or result.boxes.id is None:
                        continue

                    for box in result.boxes:

                        if box.id is None:
                            continue

                        track_id = int(box.id.item())

                        visible_tracks.add(track_id)

                        class_id = 0

                        if box.cls is not None:

                            class_id = int(box.cls[0])

                        class_name = str(
                            model_names.get(class_id, class_id)
                        ).strip().lower()

                        if class_name == "person":

                            visible_persons.add(track_id)

                        is_alert_class = class_name in alert_classes

                        x1, y1, x2, y2 = map(
                            int,
                            box.xyxy[0].cpu().tolist()
                        )

                        center_x = (x1 + x2) // 2

                        foot_y = min(max(y2, 0), height - 1)

                        inside_zone = ZoneStore.inside(
                            zone_points,
                            center_x,
                            foot_y,
                            width,
                            height
                        )

                        point = (
                            center_x / width,
                            foot_y / height
                        )

                        events = []

                        if is_alert_class:

                            events = engine.update(
                                track_id,
                                point,
                                inside_zone,
                                now,
                                class_name=class_name
                            )

                        for event in events:

                            active_alerts += 1

                            self.on_event(self, frame, event, track_id)

                        if not is_alert_class:

                            box_color = (255, 200, 0)

                            label = (
                                f"{class_name.upper()} | ID: {track_id}"
                            )

                        elif inside_zone:

                            box_color = (0, 0, 255)

                            label = (
                                f"INTRUSION: {class_name.upper()} | "
                                f"ID: {track_id}"
                            )

                        else:

                            box_color = (0, 255, 0)

                            label = (
                                f"{class_name.upper()} | ID: {track_id}"
                            )

                        cv2.rectangle(
                            frame,
                            (x1, y1),
                            (x2, y2),
                            box_color,
                            2
                        )

                        cv2.circle(
                            frame,
                            (center_x, foot_y),
                            5,
                            box_color,
                            -1
                        )

                        cv2.putText(
                            frame,
                            label,
                            (x1, max(y1 - 10, 20)),
                            cv2.FONT_HERSHEY_SIMPLEX,
                            0.55,
                            box_color,
                            2
                        )

                for event in engine.update_multi_person(
                    len(visible_persons), now
                ):

                    active_alerts += 1

                    self.on_event(self, frame, event, None)

                engine.prune(now)

                for clip in self.clip_recorder.update(frame, now):

                    update_event_clip(
                        clip["event_id"],
                        clip["path"],
                        clip["sha256"]
                    )

                cv2.putText(
                    frame,
                    f"{self.name} | OBJECTS: {len(visible_tracks)} "
                    f"| PERSONS: {len(visible_persons)}",
                    (15, 65),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.6,
                    (255, 255, 255),
                    2
                )

                cv2.putText(
                    frame,
                    f"ACTIVE ALERTS: {active_alerts}",
                    (15, 95),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.6,
                    (0, 0, 255),
                    2
                )

                self._publish_frame(frame)

                self._set_state("running")

        except Exception as error:

            self._set_state("error", str(error))

            print(f"Camera {self.id} Detection Error:", error)

        finally:

            if cap is not None:
                cap.release()

            self.state = "stopped"

            print(f"Camera {self.id}: detection stopped")

    # ==================================
    # STATUS
    # ==================================

    def status(self):

        now = time.time()

        recent = [
            stamp for stamp in self._fps_times
            if now - stamp <= 5.0
        ]

        return {
            "id": self.id,
            "name": self.name,
            "enabled": self.enabled,
            "state": self.state,
            "error": self.error,
            "source": describe_source(self.source),
            "running": (
                self._thread is not None and self._thread.is_alive()
            ),
            "fps": round(len(recent) / 5.0, 1),
            "last_frame_age": (
                round(now - self.last_frame_at, 1)
                if self.last_frame_at
                else None
            ),
            "zone_configured": self.zone.configured()
        }


# ==================================
# CAMERA MANAGER
# ==================================

class CameraManager:
    """Owns all camera workers and their zones."""

    def __init__(
        self,
        config,
        project_dir,
        clip_dir,
        on_event,
        on_schedule=None
    ):

        self.stop_event = threading.Event()

        self.workers = {}

        self.order = []

        self.config = config

        cameras = normalize_cameras(config, project_dir)

        for camera in cameras:

            worker = CameraWorker(
                camera,
                config,
                project_dir,
                clip_dir,
                on_event,
                self.stop_event,
                on_schedule=on_schedule
            )

            self.workers[camera["id"]] = worker

            self.order.append(camera["id"])

        self.default_id = self.order[0] if self.order else None

        print(
            "Configured Cameras: "
            + ", ".join(
                f"{cid} ({cameras[i]['name']})"
                for i, cid in enumerate(self.order)
            )
        )

    def start(self):

        for camera_id in self.order:
            self.workers[camera_id].start()

    def stop(self):

        self.stop_event.set()

        for camera_id in self.order:
            self.workers[camera_id].stop()

    def get(self, camera_id=None):

        if camera_id:
            return self.workers.get(str(camera_id))

        if self.default_id:
            return self.workers.get(self.default_id)

        return None

    def default(self):

        return self.get(self.default_id)

    def status(self):

        return [
            self.workers[camera_id].status()
            for camera_id in self.order
        ]
