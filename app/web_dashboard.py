
from flask import Flask, render_template, send_from_directory, Response
import sqlite3
import cv2
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATABASE_PATH = PROJECT_DIR / "recordings" / "events.db"
IMAGES_DIR = PROJECT_DIR / "recordings" / "detections"

app = Flask(__name__)

camera = None


def get_camera():
    global camera

    if camera is None or not camera.isOpened():
        camera = cv2.VideoCapture(0)

    return camera


def generate_frames():
    cam = get_camera()

    while True:
        success, frame = cam.read()

        if not success:
            break

        success, buffer = cv2.imencode(".jpg", frame)

        if not success:
            continue

        frame_bytes = buffer.tobytes()

        yield (
            b"--frame\r\n"
            b"Content-Type: image/jpeg\r\n\r\n"
            + frame_bytes +
            b"\r\n"
        )


def get_detection_history():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row

    cursor = connection.cursor()

    cursor.execute("""
        SELECT id, detection_time, image_path, telegram_status
        FROM detection_events
        ORDER BY id DESC
    """)

    events = cursor.fetchall()
    connection.close()

    return events


@app.route("/")
def dashboard():
    events = get_detection_history()

    total_detections = len(events)

    telegram_sent = sum(
        1 for event in events
        if event["telegram_status"] == "Sent"
    )

    return render_template(
        "index.html",
        events=events,
        total_detections=total_detections,
        telegram_sent=telegram_sent
    )


@app.route("/video_feed")
def video_feed():
    return Response(
        generate_frames(),
        mimetype="multipart/x-mixed-replace; boundary=frame"
    )


@app.route("/detections/<filename>")
def detection_image(filename):
    return send_from_directory(IMAGES_DIR, filename)


if __name__ == "__main__":
    if not DATABASE_PATH.exists():
        print("ERROR: Database not found!")
    else:
        print("Starting Smart CCTV AI Dashboard...")
        print("Open: http://127.0.0.1:5000")

        app.run(
            host="127.0.0.1",
            port=5000,
            debug=False,
            threaded=True
        )
