"""Measure inference speed and process memory for a YOLO backend.

Run one backend per process so the memory numbers are not polluted by
the other runtime still being resident:

    python tools/benchmark_inference.py yolov8n.pt
    python tools/benchmark_inference.py yolov8n.onnx
"""

import sys
import time

import numpy as np
import psutil
from ultralytics import YOLO


RUNS = 15


def main():

    if len(sys.argv) < 2:
        print("usage: python tools/benchmark_inference.py <model_path>")
        return 1

    model_path = sys.argv[1]

    process = psutil.Process()

    baseline_mb = process.memory_info().rss / 1e6

    model = YOLO(model_path)

    loaded_mb = process.memory_info().rss / 1e6

    # A synthetic frame keeps the measurement independent of the camera.
    frame = np.random.randint(0, 255, (480, 640, 3), dtype=np.uint8)

    for _ in range(2):
        model.predict(frame, imgsz=416, conf=0.4, device="cpu", verbose=False)

    timings = []

    for _ in range(RUNS):
        started = time.perf_counter()
        model.predict(frame, imgsz=416, conf=0.4, device="cpu", verbose=False)
        timings.append((time.perf_counter() - started) * 1000)

    timings.sort()

    median = timings[len(timings) // 2]
    p90 = timings[int(len(timings) * 0.9)]

    # Tracking must work on the chosen backend, not just predict().
    try:
        results = model.track(
            frame,
            persist=True,
            classes=[0],
            imgsz=416,
            conf=0.4,
            device="cpu",
            verbose=False
        )
        track_ok = results is not None and len(results) > 0
    except Exception as error:
        track_ok = f"FAILED: {type(error).__name__}: {error}"

    peak_mb = process.memory_info().rss / 1e6

    print(f"MODEL={model_path}")
    print(f"BASELINE_MB={baseline_mb:.0f}")
    print(f"LOADED_MB={loaded_mb:.0f}")
    print(f"PEAK_MB={peak_mb:.0f}")
    print(f"MEDIAN_MS={median:.1f}")
    print(f"P90_MS={p90:.1f}")
    print(f"FPS={1000.0 / median:.1f}")
    print(f"TRACK_OK={track_ok}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
