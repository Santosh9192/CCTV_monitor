import hashlib
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np


class ClipRecorder:
    """Records a short video around each detection.

    Frames are held as JPEG bytes in a rolling buffer (cheap in RAM).
    When an event starts, the pre-roll is snapshotted and frames keep
    accumulating until the post-roll deadline, then one MP4 is written.

    Must be driven from the same thread as the camera loop: call
    `update(frame, now)` once per processed frame.
    """

    def __init__(
        self,
        directory,
        enabled=True,
        pre_seconds=5,
        post_seconds=10,
        fps=8,
        max_width=640,
        quality=70
    ):

        self.directory = Path(directory)

        self.enabled = bool(enabled)

        self.pre_seconds = max(0.0, float(pre_seconds))

        self.post_seconds = max(1.0, float(post_seconds))

        self.fps = max(1.0, float(fps))

        self.max_width = int(max_width)

        self.quality = int(quality)

        if self.enabled:

            self.directory.mkdir(parents=True, exist_ok=True)

        self.buffer = deque()

        self.active = {}

        self.lock = threading.Lock()

    # ==================================
    # BUFFERING
    # ==================================

    def _prepare(self, frame):

        height, width = frame.shape[:2]

        if self.max_width and width > self.max_width:

            scale = self.max_width / width

            frame = cv2.resize(
                frame,
                (self.max_width, int(height * scale)),
                interpolation=cv2.INTER_AREA
            )

        success, encoded = cv2.imencode(
            ".jpg",
            frame,
            [cv2.IMWRITE_JPEG_QUALITY, self.quality]
        )

        if not success:
            return None

        return encoded.tobytes()

    def update(self, frame, now=None):
        """Add a frame to the buffer and to any active recordings."""

        if not self.enabled:
            return []

        now = time.monotonic() if now is None else now

        data = self._prepare(frame)

        if data is None:
            return []

        to_finalize = []

        with self.lock:

            self.buffer.append((now, data))

            cutoff = now - self.pre_seconds

            while self.buffer and self.buffer[0][0] < cutoff:
                self.buffer.popleft()

            for event_id, recording in list(self.active.items()):

                recording["frames"].append(data)

                if now >= recording["deadline"]:

                    to_finalize.append(
                        (event_id, list(recording["frames"]))
                    )

                    del self.active[event_id]

        return [
            result
            for result in (
                self._write(event_id, frames)
                for event_id, frames in to_finalize
            )
            if result
        ]

    # ==================================
    # RECORDING LIFECYCLE
    # ==================================

    def start(self, event_id, now=None):

        if not self.enabled or event_id is None:
            return False

        now = time.monotonic() if now is None else now

        with self.lock:

            pre_roll = [
                data
                for timestamp, data in self.buffer
                if timestamp >= now - self.pre_seconds
            ]

            self.active[event_id] = {
                "frames": pre_roll,
                "deadline": now + self.post_seconds
            }

        print(
            f"Clip Recording Started | Event: {event_id} | "
            f"Pre-roll frames: {len(pre_roll)}"
        )

        return True

    def _write(self, event_id, frames):

        if len(frames) < 2:
            return None

        first = cv2.imdecode(
            np.frombuffer(frames[0], dtype="uint8"),
            cv2.IMREAD_COLOR
        )

        if first is None:
            return None

        height, width = first.shape[:2]

        filename = (
            f"clip_{event_id}_"
            f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.mp4"
        )

        path = self.directory / filename

        writer = cv2.VideoWriter(
            str(path),
            cv2.VideoWriter_fourcc(*"mp4v"),
            self.fps,
            (width, height)
        )

        if not writer.isOpened():

            print("Clip Writer Error: codec unavailable")

            return None

        try:

            for data in frames:

                image = cv2.imdecode(
                    np.frombuffer(data, dtype="uint8"),
                    cv2.IMREAD_COLOR
                )

                if image is None:
                    continue

                if image.shape[1] != width or image.shape[0] != height:

                    image = cv2.resize(image, (width, height))

                writer.write(image)

        finally:

            writer.release()

        digest = hashlib.sha256()

        with open(path, "rb") as file:

            for chunk in iter(lambda: file.read(65536), b""):

                digest.update(chunk)

        sha256 = digest.hexdigest()

        print(
            f"Clip Saved | Event: {event_id} | {filename} | "
            f"sha256: {sha256[:16]}..."
        )

        return {
            "event_id": event_id,
            "filename": filename,
            "path": str(path),
            "sha256": sha256
        }
