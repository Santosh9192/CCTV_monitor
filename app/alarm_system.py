import threading
import time
from datetime import datetime

from event_logger import (
    create_alarm,
    get_active_alarm,
    get_alarms,
    get_state,
    log_audit,
    set_alarm_status,
    set_state
)

SEVERITY_ORDER = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4
}

MODES = ("disarmed", "away", "stay")

MODE_LABELS = {
    "disarmed": "Disarmed",
    "away": "Armed Away",
    "stay": "Armed Stay"
}


class AlarmSystem:
    """A small alarm control panel.

    Modes:
      * away     - all sensors plus camera rules can raise an alarm
      * stay     - only perimeter sensors (door/window) raise an alarm
      * disarmed - nothing raises an alarm

    Delays:
      * exit delay  - time to leave after arming
      * entry delay - time to disarm after opening a door

    The siren runs for `siren_seconds`, then stops by itself. The alarm
    record stays active until an operator clears it.
    """

    def __init__(self, config, hub, notifier=None):

        self.config = config.get("alarm", {}) or {}

        self.hub = hub

        self.notifier = notifier

        self.enabled = bool(self.config.get("enabled", True))

        self.entry_delay = max(
            0.0,
            float(self.config.get("entry_delay_seconds", 30))
        )

        self.exit_delay = max(
            0.0,
            float(self.config.get("exit_delay_seconds", 30))
        )

        self.siren_seconds = max(
            1.0,
            float(self.config.get("siren_seconds", 120))
        )

        self.camera_min_severity = self.config.get(
            "camera_min_severity",
            "high"
        )

        self.away_types = {
            str(item).lower()
            for item in self.config.get(
                "away_sensor_types",
                ["door", "window", "pir", "motion", "sensor"]
            )
        }

        self.stay_types = {
            str(item).lower()
            for item in self.config.get(
                "stay_sensor_types",
                ["door", "window"]
            )
        }

        self.lock = threading.RLock()

        self.mode = get_state(
            "alarm_mode",
            self.config.get("mode", "disarmed")
        )

        if self.mode not in MODES:
            self.mode = "disarmed"

        self.armed_since = time.monotonic()

        self.entry_deadline = None

        self.siren_until = None

        try:

            self.active = get_active_alarm()

        except Exception:

            self.active = None

        self._stop = threading.Event()

        self._thread = None

    # ==================================
    # LIFECYCLE
    # ==================================

    def start(self):

        if not self.enabled:
            return

        self._publish()

        self._thread = threading.Thread(
            target=self._run,
            daemon=True
        )

        self._thread.start()

        suffix = f" | ACTIVE alarm #{self.active['id']}" if self.active else ""

        print(f"Alarm System: {MODE_LABELS[self.mode]}{suffix}")

    def stop(self):

        self._stop.set()

        if self._thread:

            self._thread.join(timeout=2)

    def _run(self):

        while not self._stop.wait(1.0):

            try:

                self.tick()

            except Exception as error:

                print("Alarm Tick Error:", error)

    # ==================================
    # STATUS
    # ==================================

    def valid_mode(self, mode):

        return mode in MODES

    def status(self):

        with self.lock:

            active = dict(self.active) if self.active else None

            remaining = 0

            if self.entry_deadline is not None:

                remaining = max(
                    0,
                    int(round(self.entry_deadline - time.monotonic()))
                )

            return {
                "enabled": self.enabled,
                "mode": self.mode,
                "mode_label": MODE_LABELS[self.mode],
                "active": active is not None,
                "alarm": active,
                "entry_pending": self.entry_deadline is not None,
                "entry_seconds_left": remaining,
                "entry_delay_seconds": self.entry_delay,
                "exit_delay_seconds": self.exit_delay,
                "siren_seconds": self.siren_seconds
            }

    # ==================================
    # ARM / DISARM
    # ==================================

    def set_mode(self, mode, actor="operator"):

        if mode not in MODES:

            raise ValueError("Invalid alarm mode")

        if not self.enabled:

            raise RuntimeError("Alarm system is disabled")

        with self.lock:

            if mode == "disarmed":

                self.entry_deadline = None

                self._clear_locked(actor)

            self.mode = mode

            self.armed_since = time.monotonic()

            set_state("alarm_mode", mode)

        log_audit(actor, "alarm_mode", mode, "", None)

        self._publish()

        print(f"Alarm Mode: {MODE_LABELS[mode]}")

        return self.status()

    # ==================================
    # TRIGGERS
    # ==================================

    def handle_sensor(self, device_id, device_type, event_type, severity="medium"):
        """Called by the MQTT hub for every sensor event."""

        if not self.enabled:
            return

        now = time.monotonic()

        with self.lock:

            if self.mode == "disarmed":
                return

            if now - self.armed_since < self.exit_delay:
                return

            allowed = (
                self.stay_types
                if self.mode == "stay"
                else self.away_types
            )

            keywords = {
                str(device_type).lower(),
                str(event_type).lower()
            }

            if not (keywords & allowed):
                return

            if self.active:
                return

            is_entry = bool(keywords & self.stay_types)

            if self.entry_deadline is not None:

                # A second door during the countdown is ignored; motion
                # during the countdown means someone is already inside.
                if is_entry:
                    return

            elif is_entry and self.entry_delay > 0:

                self.entry_deadline = now + self.entry_delay

                self._publish()

                print(f"Entry Delay Started: {self.entry_delay}s")

                return

        self.trigger(
            "sensor",
            f"{device_type}/{event_type} from {device_id}",
            severity or "critical"
        )

    def handle_detection(self, severity, event_id=None, rule="", sensor_confirmed=False):
        """Called after the camera saves an event."""

        if not self.enabled:
            return

        if (
            SEVERITY_ORDER.get(severity, 0)
            < SEVERITY_ORDER.get(self.camera_min_severity, 3)
        ):
            return

        with self.lock:

            if self.mode != "away" or self.active:
                return

            if time.monotonic() - self.armed_since < self.exit_delay:
                return

        reason = f"{rule or 'Camera detection'} (event {event_id})"

        self.trigger("camera", reason, severity)

    def trigger(self, source, reason, severity="critical", actor=None):
        """Open one alarm. Repeat triggers join the active alarm."""

        with self.lock:

            if self.active:

                return self.active["id"]

            alarm_id = create_alarm(source, reason, severity)

            self.active = {
                "id": alarm_id,
                "created_at": datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "source": source,
                "reason": reason,
                "severity": severity,
                "status": "active",
                "siren_on": 1,
                "cleared_at": None,
                "cleared_by": None
            }

            self.entry_deadline = None

            self.siren_until = time.monotonic() + self.siren_seconds

            self.hub.trigger_siren(self.siren_seconds)

            self._publish()

        log_audit(actor or source, "alarm_trigger", str(alarm_id), reason, None)

        if self.notifier:

            try:

                self.notifier(f"ALARM: {reason} ({source})")

            except Exception as error:

                print("Alarm Notify Error:", error)

        print(f"ALARM TRIGGERED | #{alarm_id} | {source} | {reason}")

        return alarm_id

    # ==================================
    # OPERATOR ACTIONS
    # ==================================

    def silence(self, actor="operator"):

        with self.lock:

            if not self.active:

                return self.status()

            alarm_id = self.active["id"]

            self.siren_until = None

            self.hub.stop_siren()

            set_alarm_status(alarm_id, "silenced", actor)

            self.active["status"] = "silenced"

            self.active["siren_on"] = 0

            self._publish()

        log_audit(actor, "alarm_silence", str(alarm_id), "", None)

        return self.status()

    def clear(self, actor="operator"):

        with self.lock:

            self._clear_locked(actor)

            self._publish()

        return self.status()

    def _clear_locked(self, actor):

        if not self.active:

            return

        alarm_id = self.active["id"]

        self.siren_until = None

        self.hub.stop_siren()

        set_alarm_status(alarm_id, "cleared", actor)

        log_audit(actor, "alarm_clear", str(alarm_id), "", None)

        self.active = None

    def handle_command(self, command):

        command = str(command).strip().lower()

        try:

            if command in ("arm_away", "away"):

                return self.set_mode("away", "mqtt")

            if command in ("arm_home", "arm_stay", "stay"):

                return self.set_mode("stay", "mqtt")

            if command == "disarm":

                return self.set_mode("disarmed", "mqtt")

            if command == "silence":

                return self.silence("mqtt")

            if command == "clear":

                return self.clear("mqtt")

        except (ValueError, RuntimeError) as error:

            print("Alarm Command Error:", error)

        return self.status()

    # ==================================
    # TIMERS
    # ==================================

    def tick(self):

        now = time.monotonic()

        expired_entry = False

        with self.lock:

            if (
                self.entry_deadline is not None
                and now >= self.entry_deadline
            ):

                self.entry_deadline = None

                expired_entry = True

            if (
                self.siren_until is not None
                and now >= self.siren_until
            ):

                self.siren_until = None

                self.hub.stop_siren()

                if self.active:

                    self.active["siren_on"] = 0

                self._publish()

        if expired_entry:

            self.trigger(
                "sensor",
                "Entry delay expired without disarm",
                "critical"
            )

    def _publish(self):

        try:

            self.hub.publish_alarm_state(
                self.mode,
                bool(self.active)
            )

        except Exception as error:

            print("Alarm Publish Error:", error)
