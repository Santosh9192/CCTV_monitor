"""Check the camera pipeline without changing the project data.

Usage:
    python tools/camera_check.py                  # webcam + simulation
    python tools/camera_check.py --source 0 --seconds 8
    python tools/camera_check.py --skip-webcam    # simulation only
    python tools/camera_check.py --skip-simulate  # webcam only

Checks:
  1. Webcam opens and captures frames (FPS and resolution).
  2. YOLO model loads, runs detection, and tracking works.
  3. CPU use during a short capture + detection soak.
  4. Reconnect: simulated camera drops, the worker reconnects.
  5. Missing camera: worker reports state "no_camera".
  6. Two cameras: both workers run at the same time.
  7. Legacy config: no "cameras" list falls back to cam1.

The simulation uses a fake capture and a fake model, so it checks the
worker state machine, not the real camera hardware.
"""

import argparse
import copy
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import numpy as np

PROJECT_DIR = Path(__file__).resolve().parent.parent
APP_DIR = PROJECT_DIR / "app"

sys.path.insert(0, str(APP_DIR))

import app_config  # noqa: E402
import camera_manager  # noqa: E402


ZONE_POINTS = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]


# ==================================
# FAKE CAMERA AND MODEL
# ==================================

class _FakeCapture:
    """Simulated capture. frames: 0 = will not open, -1 = always read.

    delay adds a small wait per read so states are easy to observe.
    """

    def __init__(self, frames, delay=0.0):
        self.frames_left = frames
        self.delay = delay
        self.opened = frames != 0
        self.released = False

    def isOpened(self):
        return self.opened and not self.released

    def read(self):
        if not self.isOpened() or self.frames_left == 0:
            return False, None
        if self.delay > 0:
            time.sleep(self.delay)
        if self.frames_left > 0:
            self.frames_left -= 1
        frame = np.zeros((240, 320, 3), dtype=np.uint8)
        return True, frame

    def release(self):
        self.released = True


class _FakeCaptureFactory:
    """Plans per source: list of frame counts per open (last repeats).

    An entry is an int frame count (-1 = forever) or a tuple
    (frame count, seconds between reads).
    """

    def __init__(self, plans):
        self.plans = plans
        self.counts = {}
        self._lock = threading.Lock()

    def __call__(self, source):
        with self._lock:
            index = self.counts.get(source, 0)
            self.counts[source] = index + 1
        plan = self.plans.get(source, [-1])
        entry = plan[min(index, len(plan) - 1)]
        if isinstance(entry, tuple):
            frames, delay = entry
        else:
            frames, delay = entry, 0.0
        return _FakeCapture(frames, delay)


class _FakeYOLO:
    """Model stand-in: returns results with no boxes."""

    def __init__(self, path=None):
        self.path = path

    def track(self, frame, **kwargs):
        return [types.SimpleNamespace(boxes=None)]


class _Patch:
    """Context to swap cv2.VideoCapture and YOLO in camera_manager."""

    def __init__(self, factory):
        self.factory = factory

    def __enter__(self):
        self.old_capture = camera_manager.cv2.VideoCapture
        self.old_yolo = camera_manager.YOLO
        camera_manager.cv2.VideoCapture = self.factory
        camera_manager.YOLO = _FakeYOLO
        return self

    def __exit__(self, *exc):
        camera_manager.cv2.VideoCapture = self.old_capture
        camera_manager.YOLO = self.old_yolo
        return False


def _wait_for(predicate, timeout=5, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _test_config():
    config = copy.deepcopy(app_config.DEFAULTS)
    config.setdefault("camera", {}).update({
        "target_fps": 20,
        "reconnect_seconds": 0.2
    })
    config.setdefault("storage", {})["clip_enabled"] = False
    config["schedule"] = {"start": "00:00", "end": "00:00"}
    return config


def _write_zone(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '{"points": ' + str(ZONE_POINTS).replace("'", '"') + "}",
        encoding="utf-8"
    )


# ==================================
# SIMULATION CHECKS
# ==================================

def check_reconnect():
    """Worker must go running -> reconnecting -> running on a new open."""

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        zone_file = tmp / "zone.json"
        _write_zone(zone_file)
        camera = {
            "id": "cam1",
            "name": "Test",
            "source": "fake://cam1",
            "enabled": True,
            "zone_file": zone_file
        }
        config = _test_config()
        stop_event = threading.Event()
        worker = camera_manager.CameraWorker(
            camera, config, tmp, tmp / "clips",
            on_event=lambda *args: None,
            stop_event=stop_event
        )
        # First open runs for about 0.6 s, then fails. The next open works.
        factory = _FakeCaptureFactory({
            "fake://cam1": [(8, 0.08), (-1, 0.0)]
        })
        states = set()
        first_frame = None
        ok = False
        with _Patch(factory):
            worker.start()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                states.add(worker.state)
                if worker.state == "running" and worker.last_frame_at:
                    if first_frame is None:
                        first_frame = worker.last_frame_at
                    elif (factory.counts.get("fake://cam1", 0) >= 2 and
                          worker.last_frame_at > first_frame):
                        ok = True
                        break
                time.sleep(0.01)
            stop_event.set()
            worker.stop()
        ok = ok and "reconnecting" in states and "running" in states
        detail = (
            f"opens={factory.counts.get('fake://cam1', 0)} "
            f"states={sorted(states)}"
        )
        return "reconnect", ok, detail


def check_no_camera():
    """A source that never opens must report state no_camera."""

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        camera = {
            "id": "cam1",
            "name": "Test",
            "source": "fake://missing",
            "enabled": True,
            "zone_file": tmp / "zone.json"
        }
        config = _test_config()
        stop_event = threading.Event()
        worker = camera_manager.CameraWorker(
            camera, config, tmp, tmp / "clips",
            on_event=lambda *args: None,
            stop_event=stop_event
        )
        factory = _FakeCaptureFactory({"fake://missing": [0]})
        with _Patch(factory):
            worker.start()
            ok = _wait_for(lambda: worker.state == "no_camera", timeout=5)
            stop_event.set()
            worker.stop()
        return "no_camera state", ok, f"state={worker.state}"


def check_two_cameras():
    """Both cameras in the list must run and return separate frames."""

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        _write_zone(tmp / "recordings" / "zones" / "cam1.json")
        _write_zone(tmp / "recordings" / "zones" / "cam2.json")
        config = _test_config()
        config["cameras"] = [
            {"id": "cam1", "name": "Front", "source": "fake://cam1", "enabled": True},
            {"id": "cam2", "name": "Back", "source": "fake://cam2", "enabled": True}
        ]
        factory = _FakeCaptureFactory({
            "fake://cam1": [-1],
            "fake://cam2": [-1]
        })
        with _Patch(factory):
            manager = camera_manager.CameraManager(
                config, tmp, tmp / "clips",
                on_event=lambda *args: None
            )
            manager.start()
            ok_running = _wait_for(
                lambda: all(
                    manager.workers[cid].state == "running"
                    and manager.workers[cid].last_frame_at is not None
                    for cid in ("cam1", "cam2")
                ),
                timeout=10
            )
            statuses = manager.status()
            ok_status = (
                [item["id"] for item in statuses] == ["cam1", "cam2"]
                and all(item["running"] for item in statuses)
                and all(item["zone_configured"] for item in statuses)
            )
            manager.stop()
        f1 = manager.workers["cam1"].get_frame()
        f2 = manager.workers["cam2"].get_frame()
        ok = ok_running and ok_status and f1 is not None and f2 is not None
        detail = (
            f"states={[item['state'] for item in statuses]} "
            f"opens={factory.counts}"
        )
        return "two cameras", ok, detail


def check_legacy_config():
    """No cameras list: old camera.source becomes cam1."""

    config = copy.deepcopy(app_config.DEFAULTS)
    config.pop("cameras", None)
    config["camera"]["source"] = "fake://legacy"
    with tempfile.TemporaryDirectory() as tmp:
        cameras = camera_manager.normalize_cameras(config, Path(tmp))
    ok = (
        len(cameras) == 1
        and cameras[0]["id"] == "cam1"
        and cameras[0]["source"] == "fake://legacy"
    )
    return "legacy config fallback", ok, f"cameras={[(c['id'], c['source']) for c in cameras]}"


# ==================================
# REAL WEBCAM CHECK
# ==================================

def check_webcam(source, seconds, config):
    """Open the real source, run the model, and measure CPU use."""

    results = []
    try:
        import cv2
        from ultralytics import YOLO
    except ImportError as error:
        return [
            ("webcam import", False,
             f"{error}; run: pip install -r requirements.txt")
        ]

    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        cap.release()
        return [("webcam", False, f"source {source} did not open")]

    frame = None
    for _ in range(10):
        ret, frame = cap.read()
        if not ret:
            break
    if frame is None:
        cap.release()
        return [("webcam", False, f"source {source} gave no frames")]

    height, width = frame.shape[:2]

    # Grab FPS over the requested window.
    count = 0
    started = time.perf_counter()
    while time.perf_counter() - started < max(1.0, seconds / 2):
        ret, grabbed = cap.read()
        if not ret:
            break
        frame = grabbed
        count += 1
    grab_seconds = time.perf_counter() - started
    grab_fps = count / grab_seconds if grab_seconds > 0 else 0
    results.append((
        "webcam",
        count > 0,
        f"source={source} size={width}x{height} grab_fps={grab_fps:.1f}"
    ))

    # Model load, detection, tracking.
    detection = config.get("detection", {}) or {}
    model_path = camera_manager.resolve_model_path(detection, PROJECT_DIR)
    load_started = time.perf_counter()
    model = YOLO(model_path)
    load_seconds = time.perf_counter() - load_started

    kwargs = {
        "imgsz": detection.get("imgsz", 416),
        "conf": detection.get("conf", 0.40),
        "device": "cpu",
        "verbose": False
    }
    for _ in range(2):
        model.predict(frame, **kwargs)

    timings = []
    detections = 0
    for _ in range(5):
        t0 = time.perf_counter()
        out = model.predict(frame, **kwargs)
        timings.append((time.perf_counter() - t0) * 1000)
        detections += len(out[0].boxes) if out and out[0].boxes is not None else 0
    timings.sort()
    median_ms = timings[len(timings) // 2]

    try:
        track = model.track(
            frame, persist=True, tracker="bytetrack.yaml",
            classes=detection.get("classes", [0]), **kwargs
        )
        track_ok = track is not None and len(track) > 0
        track_detail = "ok" if track_ok else "empty"
    except Exception as error:
        track_ok = False
        track_detail = f"FAILED {type(error).__name__}: {error}"

    results.append((
        "model",
        track_ok,
        f"path={model_path} load={load_seconds:.2f}s "
        f"median={median_ms:.1f}ms ({1000 / median_ms:.1f} fps) "
        f"frame_detections={detections} track={track_detail}"
    ))

    # Soak: capture and detect at the configured target FPS, measure CPU.
    target_fps = max(1.0, float((config.get("camera") or {}).get("target_fps", 8)))
    min_interval = 1.0 / target_fps
    soak_seconds = max(2.0, float(seconds))
    wall_started = time.perf_counter()
    cpu_started = time.process_time()
    processed = 0
    last_detect = 0.0
    while time.perf_counter() - wall_started < soak_seconds:
        ret, grabbed = cap.read()
        if not ret:
            break
        now = time.perf_counter()
        if now - last_detect < min_interval:
            continue
        last_detect = now
        model.predict(grabbed, **kwargs)
        processed += 1
    wall = time.perf_counter() - wall_started
    cpu = time.process_time() - cpu_started
    cpu_pct = (cpu / wall * 100.0) if wall > 0 else 0.0
    detect_fps = processed / wall if wall > 0 else 0.0

    cap.release()
    results.append((
        "cpu soak",
        processed > 0,
        f"{wall:.1f}s processed={processed} "
        f"detect_fps={detect_fps:.1f} cpu={cpu_pct:.0f}% of one core"
    ))
    return results


# ==================================
# MAIN
# ==================================

def main():
    parser = argparse.ArgumentParser(
        description="Check the Smart CCTV camera pipeline"
    )
    parser.add_argument("--source", default="0",
                        help="webcam index or stream URL (default: 0)")
    parser.add_argument("--seconds", type=float, default=8.0,
                        help="duration for the webcam and CPU soak (default: 8)")
    parser.add_argument("--skip-webcam", action="store_true")
    parser.add_argument("--skip-simulate", action="store_true")
    args = parser.parse_args()

    app_config.load_env_file(PROJECT_DIR / ".env")
    config = app_config.load_config()

    results = []

    if not args.skip_webcam:
        source = int(args.source) if str(args.source).isdigit() else args.source
        results.extend(check_webcam(source, args.seconds, config))

    if not args.skip_simulate:
        results.append(check_reconnect())
        results.append(check_no_camera())
        results.append(check_two_cameras())
        results.append(check_legacy_config())

    failed = 0
    for name, ok, detail in results:
        mark = "PASS" if ok else "FAIL"
        print(f"{mark} {name}: {detail}" if detail else f"{mark} {name}")
        if not ok:
            failed += 1

    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
