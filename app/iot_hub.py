import asyncio
import json
import threading
import time
from collections import deque
from datetime import datetime

import paho.mqtt.client as mqtt

from event_logger import (
    get_iot_devices,
    save_iot_event,
    set_iot_device_online,
    upsert_iot_device
)


# Sensor events that should not count as "someone is here".
NON_TRIGGER_EVENTS = {
    "heartbeat",
    "boot",
    "online",
    "offline",
    "telemetry"
}


class IotHub:
    """MQTT-based device layer for one site.

    Responsibilities:
      * optionally run an embedded MQTT broker (zero external installs)
      * register devices and track online/offline via LWT + heartbeats
      * persist sensor events
      * correlate recent sensor activity with camera detections
      * publish commands to actuators (siren / relay)
    """

    def __init__(self, config):

        self.config = config.get("iot", {}) or {}

        self.enabled = bool(self.config.get("enabled", False))

        self.site_id = str(self.config.get("site_id", "site1"))

        self.base_topic = f"smartcctv/{self.site_id}"

        self.broker_host = self.config.get("broker_host", "127.0.0.1")

        self.broker_port = int(self.config.get("broker_port", 1883))

        self.correlation_window = float(
            self.config.get("correlation_window_seconds", 30)
        )

        self.siren_action = self.config.get("siren_action", "siren_on")

        self.siren_off_action = self.config.get("siren_off_action", "siren_off")

        self.siren_duration = int(
            self.config.get("siren_duration_seconds", 30)
        )

        self.siren_types = set(
            self.config.get(
                "siren_device_types",
                ["siren", "alarm", "actuator"]
            )
        )

        self.confirm_severity = self.config.get(
            "confirm_severity",
            "high"
        )

        self.detection_clear_seconds = int(
            self.config.get("detection_clear_seconds", 60)
        )

        self._detection_timer = None

        self.home_assistant = self.config.get("home_assistant", {}) or {}

        # A device with no status/telemetry for this long is considered
        # offline, even if its last known state said online.
        self.offline_after = float(
            self.config.get("offline_after_seconds", 60)
        )

        self.devices = {}

        self.lock = threading.Lock()

        self.sensor_history = deque(maxlen=500)

        self.client = None

        self.connected = False

        self.sensor_callback = None

        self.alarm_callback = None

        self.broker_started = False

        self.broker_error = None

        self._last_siren = 0.0

        self._pc_siren_stop = threading.Event()
        self._pc_siren_thread = None

    # ==================================
    # LIFECYCLE
    # ==================================

    def start(self):

        if not self.enabled:

            print("IoT Layer Disabled (config: iot.enabled = false)")

            return

        if bool(self.config.get("embedded_broker", True)):

            self._start_embedded_broker()

        self._start_client()

    def stop(self):

        if self.client is not None:

            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass

    # ==================================
    # EMBEDDED BROKER
    # ==================================

    def _start_embedded_broker(self):

        broker_config = {
            "listeners": {
                "default": {
                    "type": "tcp",
                    "bind": f"{self.broker_host}:{self.broker_port}"
                }
            },
            "plugins": {
                "amqtt.plugins.authentication.AnonymousAuthPlugin": {
                    "allow_anonymous": True
                }
            }
        }

        def run_broker():

            async def serve():

                from amqtt.broker import Broker

                broker = Broker(broker_config)

                await broker.start()

                self.broker_started = True

                print(
                    f"Embedded MQTT Broker listening on "
                    f"{self.broker_host}:{self.broker_port}"
                )

                await asyncio.Event().wait()

            try:

                asyncio.run(serve())

            except Exception as error:

                self.broker_error = str(error)

                print(
                    "Embedded MQTT Broker not started "
                    f"(port busy or unavailable): {error}"
                )

        threading.Thread(
            target=run_broker,
            daemon=True,
            name="MqttBroker"
        ).start()

    # ==================================
    # MQTT CLIENT
    # ==================================

    def _start_client(self):

        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"smartcctv-hub-{int(time.time()) % 100000}",
            protocol=mqtt.MQTTv311
        )

        username = self.config.get("username")
        password = self.config.get("password")

        if username:

            self.client.username_pw_set(username, password)

        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

        tls = self.config.get("tls", {}) or {}

        if tls.get("enabled"):

            self.client.tls_set(
                ca_certs=tls.get("ca_cert") or None
            )

            self.client.tls_insecure_set(
                bool(tls.get("insecure", False))
            )

            print("MQTT TLS enabled")

        if (
            self.config.get("embedded_broker")
            and self.config.get("username")
        ):

            print(
                "WARNING: embedded broker allows anonymous access; "
                "use an external broker with credentials for production."
            )

        self.client.reconnect_delay_set(min_delay=1, max_delay=30)

        self.client.will_set(
            f"{self.base_topic}/status/hub",
            "offline",
            retain=True
        )

        self.client.connect_async(
            self.broker_host,
            self.broker_port,
            keepalive=30
        )

        self.client.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):

        if reason_code != 0:

            print("MQTT Connection Refused:", reason_code)

            return

        self.connected = True

        client.publish(
            f"{self.base_topic}/status/hub",
            "online",
            retain=True
        )

        client.subscribe(
            [
                (f"{self.base_topic}/devices/+/status", 1),
                (f"{self.base_topic}/devices/+/event", 1),
                (f"{self.base_topic}/devices/+/telemetry", 0),
                (f"{self.base_topic}/cmd/siren", 1),
                (f"{self.base_topic}/cmd/alarm", 1)
            ]
        )

        self._publish_discovery()

        print(f"MQTT Connected: {self.broker_host}:{self.broker_port}")

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):

        self.connected = False

        print("MQTT Disconnected:", reason_code)

    # ==================================
    # INBOUND MESSAGES
    # ==================================

    def _on_message(self, client, userdata, message):

        try:

            parts = message.topic.split("/")

            raw = message.payload.decode("utf-8").strip()

        except UnicodeDecodeError as error:

            print("MQTT Message Error:", error)

            return

        # Home Assistant commands.
        if len(parts) == 4 and parts[2] == "cmd":

            target = parts[3]

            if target == "alarm" and self.alarm_callback:

                self.alarm_callback(raw)

                return

            command = raw.upper()

            if command == "ON":

                self.trigger_siren()

            elif command == "OFF":

                self.stop_siren()

            return

        try:

            if len(parts) < 5 or parts[2] != "devices":

                return

            device_id = parts[3]

            kind = parts[4]

            payload = json.loads(raw)

        except ValueError as error:

            print("MQTT Message Error:", error)

            return

        if kind == "status":

            self._handle_status(device_id, payload)

        elif kind == "event":

            self._handle_event(device_id, payload)

        elif kind == "telemetry":

            self._handle_telemetry(device_id, payload)

    def _handle_status(self, device_id, payload):

        online = bool(payload.get("online", True))

        device = {
            "device_id": device_id,
            "device_type": payload.get("type", "sensor"),
            "name": payload.get("name", device_id),
            "firmware": payload.get("firmware"),
            "online": online,
            "rssi": payload.get("rssi"),
            "last_seen": time.time()
        }

        with self.lock:

            self.devices[device_id] = device

        if online:

            upsert_iot_device(
                device_id,
                device_type=device["device_type"],
                name=device["name"],
                firmware=device["firmware"],
                online=1,
                rssi=device["rssi"]
            )

            print(f"IoT Device Online: {device_id} ({device['device_type']})")

        else:

            set_iot_device_online(device_id, 0)

            print(f"IoT Device Offline: {device_id}")

    def _handle_event(self, device_id, payload):

        event_type = str(payload.get("type", "event"))

        severity = payload.get("severity", "medium")

        value = payload.get("value")

        with self.lock:

            device = self.devices.get(device_id, {})

            device_type = device.get("device_type", "sensor")

        # Refresh last-seen: an event is proof the device is alive.
        with self.lock:

            if device_id in self.devices:

                self.devices[device_id]["online"] = True

                self.devices[device_id]["last_seen"] = time.time()

        save_iot_event(device_id, event_type, value, severity)

        if event_type.lower() in NON_TRIGGER_EVENTS:

            return

        with self.lock:

            self.sensor_history.append({
                "device_id": device_id,
                "device_type": device_type,
                "event_type": event_type,
                "severity": severity,
                "time": time.time()
            })

        print(
            f"IoT Sensor Event: {device_id} {event_type} "
            f"({severity})"
        )

        if self.sensor_callback:

            try:

                self.sensor_callback(
                    device_id,
                    device_type,
                    event_type,
                    severity
                )

            except Exception as error:

                print("Sensor Callback Error:", error)

    def _handle_telemetry(self, device_id, payload):

        with self.lock:

            if device_id not in self.devices:

                return

            self.devices[device_id]["last_seen"] = time.time()

            if "rssi" in payload:

                self.devices[device_id]["rssi"] = payload.get("rssi")

            self.devices[device_id]["online"] = True

    # ==================================
    # CORRELATION
    # ==================================

    def sensor_confirmation(self, window_seconds=None):
        """Return (confirmed, sensor_types, device_ids) for recent activity."""

        window = (
            self.correlation_window
            if window_seconds is None
            else float(window_seconds)
        )

        cutoff = time.time() - window

        with self.lock:

            recent = [
                item
                for item in self.sensor_history
                if item["time"] >= cutoff
            ]

        if not recent:

            return False, [], []

        types = sorted({item["event_type"] for item in recent})

        devices = sorted({item["device_id"] for item in recent})

        return True, types, devices

    # ==================================
    # COMMANDS / ACTUATORS
    # ==================================

    def trigger_action(self, action, duration=None, device_ids=None):

        if not self.enabled or self.client is None or not self.connected:

            return []

        if device_ids is None:

            with self.lock:

                device_ids = [
                    device["device_id"]
                    for device in self.devices.values()
                    if device.get("online")
                    and device.get("device_type") in self.siren_types
                ]

        if not device_ids:

            print("No online actuator devices for action:", action)

            return []

        payload = {"action": action}

        if duration is not None:

            payload["duration"] = int(duration)

        for device_id in device_ids:

            self.client.publish(
                f"{self.base_topic}/devices/{device_id}/cmd",
                json.dumps(payload),
                qos=1
            )

        print(f"IoT Command Sent: {action} -> {device_ids}")

        return device_ids

    def trigger_siren(self, duration=None):

        duration = int(duration or self.siren_duration)

        now = time.monotonic()

        # Do not re-arm the siren while it is already sounding.
        if now - self._last_siren < duration:

            return []

        targets = self.trigger_action(
            self.siren_action,
            duration=duration
        )

        self._last_siren = now

        if targets:

            self._publish_state("siren", "ON")

            # Tell simple relays to stop even if they don't auto-off.
            timer = threading.Timer(
                duration,
                self._siren_timeout,
                args=(targets,)
            )

            timer.daemon = True

            timer.start()

        # Play a real siren sound on this PC (works with or without an
        # MQTT actuator). Stops after `duration` seconds.
        self._start_pc_siren(duration)

        cleanup = threading.Timer(
            duration,
            self._pc_siren_cleanup
        )

        cleanup.daemon = True

        cleanup.start()

        return targets

    def _siren_timeout(self, targets):

        self._pc_siren_stop.set()

        self.trigger_action(
            self.siren_off_action,
            None,
            targets
        )

        self._publish_state("siren", "OFF")

    def _start_pc_siren(self, duration):

        # Stop any previous PC siren first.
        self._pc_siren_stop.set()
        self._pc_siren_stop = threading.Event()
        stop = self._pc_siren_stop

        def run():

            try:
                import winsound
            except ImportError:
                return

            end = time.monotonic() + max(1.0, float(duration))

            while not stop.is_set() and time.monotonic() < end:

                try:
                    winsound.Beep(1200, 250)
                except (RuntimeError, Exception):
                    break

                if stop.is_set() or time.monotonic() >= end:
                    break

                try:
                    winsound.Beep(850, 250)
                except (RuntimeError, Exception):
                    break

        thread = threading.Thread(
            target=run,
            daemon=True,
            name="PcSiren"
        )

        thread.start()

        self._pc_siren_thread = thread

    def _pc_siren_cleanup(self):

        self._pc_siren_stop.set()

        self._publish_state("siren", "OFF")

    def stop_siren(self):

        self._last_siren = 0.0

        self._pc_siren_stop.set()

        self._publish_state("siren", "OFF")

        return self.trigger_action(self.siren_off_action)

    # ==================================
    # HOME ASSISTANT DISCOVERY + STATE
    # ==================================

    def _publish_state(self, key, value):

        if not self.connected:
            return

        try:

            self.client.publish(
                f"{self.base_topic}/state/{key}",
                value,
                retain=True
            )

        except (ValueError, OSError) as error:

            print("MQTT State Publish Error:", error)

    def _publish_discovery(self):

        if not self.home_assistant.get("enabled", True):
            return

        prefix = self.home_assistant.get(
            "discovery_prefix",
            "homeassistant"
        )

        availability = {
            "availability_topic": f"{self.base_topic}/status/hub",
            "payload_available": "online",
            "payload_not_available": "offline"
        }

        device = {
            "identifiers": [f"smartcctv_{self.site_id}"],
            "name": f"Smart CCTV {self.site_id}",
            "manufacturer": "Smart CCTV AI",
            "model": "Edge Appliance"
        }

        entities = [
            (
                "binary_sensor",
                "detection",
                {
                    "name": "Smart CCTV Detection",
                    "unique_id": f"smartcctv_{self.site_id}_detection",
                    "state_topic": f"{self.base_topic}/state/detection",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "device_class": "motion"
                }
            ),
            (
                "binary_sensor",
                "armed",
                {
                    "name": "Smart CCTV Monitoring Active",
                    "unique_id": f"smartcctv_{self.site_id}_armed",
                    "state_topic": f"{self.base_topic}/state/armed",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "device_class": "running"
                }
            ),
            (
                "switch",
                "siren",
                {
                    "name": "Smart CCTV Siren",
                    "unique_id": f"smartcctv_{self.site_id}_siren",
                    "state_topic": f"{self.base_topic}/state/siren",
                    "command_topic": f"{self.base_topic}/cmd/siren",
                    "payload_on": "ON",
                    "payload_off": "OFF"
                }
            ),
            (
                "alarm_control_panel",
                "panel",
                {
                    "name": "Smart CCTV Alarm",
                    "unique_id": f"smartcctv_{self.site_id}_panel",
                    "state_topic": f"{self.base_topic}/state/alarm_panel",
                    "command_topic": f"{self.base_topic}/cmd/alarm",
                    "payload_arm_away": "arm_away",
                    "payload_arm_home": "arm_stay",
                    "payload_disarm": "disarm"
                }
            )
        ]

        for component, key, payload in entities:

            payload.update(availability)

            payload["device"] = device

            self.client.publish(
                f"{prefix}/{component}/smartcctv_{self.site_id}_{key}/config",
                json.dumps(payload),
                retain=True
            )

        print(f"Home Assistant Discovery Published | {len(entities)} entities")

    def set_armed(self, active):

        self._publish_state("armed", "ON" if active else "OFF")

    def publish_alarm_state(self, mode, active):

        mapping = {
            "disarmed": "disarmed",
            "away": "armed_away",
            "stay": "armed_home"
        }

        value = (
            "triggered"
            if active
            else mapping.get(mode, "disarmed")
        )

        self._publish_state("alarm_panel", value)

        self._publish_state("alarm", "ON" if active else "OFF")

        self._publish_state("mode", mode)

    def set_detection(self, active=True):

        self._publish_state("detection", "ON" if active else "OFF")

        if self._detection_timer:

            self._detection_timer.cancel()

            self._detection_timer = None

        if active and self.detection_clear_seconds > 0:

            timer = threading.Timer(
                self.detection_clear_seconds,
                self.set_detection,
                args=(False,)
            )

            timer.daemon = True

            timer.start()

            self._detection_timer = timer

    # ==================================
    # STATUS / SNAPSHOTS
    # ==================================

    def devices_snapshot(self):

        now = time.time()

        with self.lock:

            devices = []

            for device in self.devices.values():

                item = dict(device)

                item["online"] = bool(item.get("online")) and (
                    now - float(item.get("last_seen") or 0)
                    <= self.offline_after
                )

                devices.append(item)

        # Merge anything known from the database that has not spoken
        # since this process started (e.g. after a restart).
        known = {device["device_id"] for device in devices}

        try:

            for row in get_iot_devices(limit=200):

                if row["device_id"] in known:

                    continue

                last_seen = row["last_seen"]

                try:
                    seen_at = datetime.strptime(
                        last_seen, "%Y-%m-%d %H:%M:%S"
                    ).timestamp()
                except (TypeError, ValueError):
                    seen_at = 0

                devices.append({
                    "device_id": row["device_id"],
                    "device_type": row["device_type"],
                    "name": row["name"],
                    "firmware": row["firmware"],
                    "online": bool(row["online"]) and (
                        now - seen_at <= self.offline_after
                    ),
                    "rssi": row["rssi"],
                    "last_seen": last_seen
                })

        except Exception as error:

            print("IoT Registry Read Error:", error)

        return devices

    def status(self):

        now = time.time()

        with self.lock:

            online = sum(
                1
                for device in self.devices.values()
                if device.get("online")
                and (
                    now - float(device.get("last_seen") or 0)
                    <= self.offline_after
                )
            )

            total = len(self.devices)

        return {
            "enabled": self.enabled,
            "broker": f"{self.broker_host}:{self.broker_port}",
            "embedded_broker": bool(
                self.config.get("embedded_broker", True)
            ),
            "broker_started": self.broker_started,
            "broker_error": self.broker_error,
            "connected": self.connected,
            "site_id": self.site_id,
            "devices_online": online,
            "devices_known": total,
            "correlation_window_seconds": self.correlation_window,
            "siren_active_since": self._last_siren or None
        }
