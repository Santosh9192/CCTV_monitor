import os
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"

sys.path.insert(0, str(APP_DIR))

import cv2
import requests
from event_logger import (
    initialize_database,
    save_detection_event,
    update_telegram_status
)
from ultralytics import YOLO

from app_config import load_env_file

# ==================================
# TELEGRAM CONFIGURATION
# ==================================

load_env_file(Path(__file__).resolve().parent.parent / ".env")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

if not BOT_TOKEN or not CHAT_ID:
    print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first.")
    sys.exit(1)

# Alert cooldown: 60 seconds
ALERT_COOLDOWN = 5
last_alert_time = 0
person_was_detected = False


# ==================================
# SEND TELEGRAM ALERT
# ==================================

def send_telegram_alert(frame):

    global last_alert_time

    current_time = time.time()

    if current_time - last_alert_time < ALERT_COOLDOWN:
        return False

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"

    message = "SMART CCTV AI ALERT\n\nPerson Detected!"

    try:
        success, encoded_image = cv2.imencode(".jpg", frame)

        if not success:
            print("Image Encoding Failed!")
            return False

        files = {
            "photo": (
                "person_detection.jpg",
                encoded_image.tobytes(),
                "image/jpeg"
            )
        }

        data = {
            "chat_id": CHAT_ID,
            "caption": message
        }

        response = requests.post(
            url,
            data=data,
            files=files,
            timeout=20
        )

        if response.status_code == 200:

            print("SUCCESS: Telegram Photo Alert Sent!")

            last_alert_time = current_time

            return True

        else:

            print("Telegram Error:", response.text)

            return False

    except requests.RequestException as error:

        print("Connection Error:", error)

        return False

# ==================================
# LOAD YOLO MODEL
# ==================================
initialize_database()

print("Loading YOLO Model...")

model = YOLO("yolov8n.pt")

print("YOLO Model Loaded Successfully!")


# ==================================
# START WEBCAM
# ==================================

cap = cv2.VideoCapture(0)

if not cap.isOpened():
    print("ERROR: Webcam not found!")
    exit()

print("Smart CCTV AI Started!")
print("Press Q to Exit")


# ==================================
# PERSON DETECTION
# ==================================

while True:

    ret, frame = cap.read()

    if not ret:
        print("Camera Frame Error!")
        break

    results = model.predict(
        frame,
        imgsz=416,
        conf=0.40,
        device="cpu",
        verbose=False
    )

    person_detected = False

    for result in results:

        for box in result.boxes:

            class_id = int(box.cls[0])

            # YOLO class 0 = Person
            if class_id == 0:

                person_detected = True

                x1, y1, x2, y2 = map(
                    int,
                    box.xyxy[0]
                )

                cv2.rectangle(
                    frame,
                    (x1, y1),
                    (x2, y2),
                    (0, 255, 0),
                    2
                )

                cv2.putText(
                    frame,
                    "PERSON DETECTED",
                    (x1, y1 - 10),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.7,
                    (0, 255, 0),
                    2
                )

      
    # ==================================
    # SMART DETECTION + DATABASE
    # ==================================

    if person_detected and not person_was_detected:

        print("NEW PERSON DETECTED!")

        event_id = save_detection_event(frame)

        if event_id is not None:

            alert_sent = send_telegram_alert(frame)

            status = "Sent" if alert_sent else "Failed"

            update_telegram_status(event_id, status)

            print("Event ID:", event_id)
            print("Telegram Status:", status)

    elif not person_detected and person_was_detected:

        print("Person Left Camera View")

    person_was_detected = person_detected

# ==================================
# CLOSE CAMERA
# ==================================

cap.release()
cv2.destroyAllWindows()

print("Smart CCTV AI Stopped!")