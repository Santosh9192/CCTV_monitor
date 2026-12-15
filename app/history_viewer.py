
import sqlite3
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATABASE_PATH = PROJECT_DIR / "recordings" / "events.db"


def show_detection_history():

    connection = sqlite3.connect(DATABASE_PATH)

    cursor = connection.cursor()

    cursor.execute("""
        SELECT id, detection_time, image_path, telegram_status
        FROM detection_events
        ORDER BY id DESC
    """)

    events = cursor.fetchall()

    connection.close()

    print("\n========== SMART CCTV AI ==========")
    print("          DETECTION HISTORY")
    print("===================================\n")

    if not events:
        print("No detection events found.")
        return

    for event in events:

        event_id, event_time, image_path, status = event

        print(f"Event ID       : {event_id}")
        print(f"Detection Time : {event_time}")
        print(f"Image Path     : {image_path}")
        print(f"Telegram Status: {status}")
        print("-----------------------------------")


if __name__ == "__main__":
    show_detection_history()
