import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"

sys.path.insert(0, str(APP_DIR))

import requests

from app_config import load_env_file

load_env_file(Path(__file__).resolve().parent.parent / ".env")

# Telegram Bot Configuration (read from .env or environment)
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")


def send_telegram_message(message):

    if not BOT_TOKEN or not CHAT_ID:
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first.")
        return False

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

    payload = {
        "chat_id": CHAT_ID,
        "text": message
    }

    try:
        response = requests.post(
            url,
            json=payload,
            timeout=15
        )

        if response.status_code == 200:
            print("SUCCESS: Telegram message sent!")
            return True
        else:
            print("ERROR:", response.text)
            return False

    except requests.RequestException as error:
        print("Connection Error:", error)
        return False


if __name__ == "__main__":

    if not send_telegram_message(
        "SMART CCTV AI\n\n"
        "System Test Successful!\n"
        "Telegram Alert System is Connected."
    ):
        sys.exit(1)
