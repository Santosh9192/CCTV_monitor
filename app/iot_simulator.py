"""
IoT device simulator for Smart CCTV AI.

Publishes realistic MQTT traffic so the whole IoT pipeline can be
demonstrated and tested without any hardware:

    python app/iot_simulator.py --interval 15

Devices:
    pir1    - PIR motion sensor
    door1   - magnetic door contact
    siren1  - relay / siren actuator (listens for commands)

Requires a broker. The main app runs an embedded broker on
127.0.0.1:1883 by default, so start the app first.
"""

import argparse
import json
import random
import threading
import time

import paho.mqtt.client as mqtt


DEVICES = [
    {
        "id": "pir1",
        "type": "pir",
        "name": "Hallway PIR",
        "firmware": "sim-1.0"
    },
    {
        "id": "door1",
        "type": "door",
        "name": "Back Door Contact",
        "firmware": "sim-1.0"
    },
    {
        "id": "siren1",
        "type": "siren",
        "name": "Siren Relay",
        "firmware": "sim-1.0"
    }
]

SENSOR_EVENTS = [
    ("motion", "medium"),
    ("door_open", "high"),
    ("door_closed", "low")
]


def topic(base, device_id, kind):

    return f"{base}/devices/{device_id}/{kind}"


def main():

    parser = argparse.ArgumentParser(
        description="Simulate IoT sensors for Smart CCTV AI"
    )

    parser.add_argument("--host", default="127.0.0.1")

    parser.add_argument("--port", type=int, default=1883)

    parser.add_argument("--site", default="site1")

    parser.add_argument(
        "--interval",
        type=float,
        default=15,
        help="seconds between simulated sensor events"
    )

    args = parser.parse_args()

    base = f"smartcctv/{args.site}"

    connected = threading.Event()

    siren_off_at = [0.0]

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="smartcctv-simulator",
        protocol=mqtt.MQTTv311
    )

    def on_connect(client, userdata, flags, reason_code, properties=None):

        if reason_code != 0:

            print("Simulator connection refused:", reason_code)

            return

        connected.set()

        print(f"Simulator connected to {args.host}:{args.port}")

        client.subscribe(f"{base}/devices/+/cmd", qos=1)

        # Announce every device (retained so late subscribers see them).
        for device in DEVICES:

            client.publish(
                topic(base, device["id"], "status"),
                json.dumps({
                    "online": True,
                    "type": device["type"],
                    "name": device["name"],
                    "firmware": device["firmware"],
                    "rssi": random.randint(-75, -40)
                }),
                qos=1,
                retain=True
            )

    def on_message(client, userdata, message):

        parts = message.topic.split("/")

        if len(parts) < 5:

            return

        device_id = parts[3]

        try:
            payload = json.loads(message.payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return

        action = payload.get("action")

        duration = int(payload.get("duration", 10))

        if action in ("siren_on", "trigger"):

            siren_off_at[0] = time.time() + duration

            print(f"[{device_id}] SIREN ON for {duration}s")

        elif action == "siren_off":

            siren_off_at[0] = 0.0

            print(f"[{device_id}] SIREN OFF")

        else:

            print(f"[{device_id}] command: {action}")

    def on_disconnect(client, userdata, flags, reason_code, properties=None):

        connected.clear()

    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect

    client.connect_async(args.host, args.port, keepalive=30)
    client.loop_start()

    if not connected.wait(15):

        print(
            "Could not reach the MQTT broker. Start the app first "
            "(embedded broker) or run mosquitto."
        )

        client.loop_stop()

        return

    print(
        f"Simulating {len(DEVICES)} devices on site '{args.site}'. "
        "Press Ctrl+C to stop."
    )

    try:

        while True:

            time.sleep(max(1.0, args.interval))

            device = random.choice(DEVICES[:2])

            event_type, severity = random.choice(SENSOR_EVENTS)

            client.publish(
                topic(base, device["id"], "event"),
                json.dumps({
                    "type": event_type,
                    "value": 1,
                    "severity": severity
                }),
                qos=1
            )

            print(f"[{device['id']}] event: {event_type}")

            if siren_off_at[0] and time.time() >= siren_off_at[0]:

                siren_off_at[0] = 0.0

                print("[siren1] SIREN auto-off")

    except KeyboardInterrupt:

        print("\nStopping simulator...")

    finally:

        for device in DEVICES:

            client.publish(
                topic(base, device["id"], "status"),
                json.dumps({
                    "online": False,
                    "type": device["type"],
                    "name": device["name"]
                }),
                qos=1,
                retain=True
            )

        time.sleep(0.5)

        client.loop_stop()

        client.disconnect()


if __name__ == "__main__":

    main()
