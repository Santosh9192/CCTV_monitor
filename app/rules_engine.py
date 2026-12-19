import time
from datetime import datetime, time as dt_time


SEVERITY_ORDER = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4
}


def _parse_hhmm(value, fallback):
    """Parse "HH:MM" into a datetime.time, falling back on bad input."""

    try:
        hour, minute = str(value).split(":")
        return dt_time(int(hour), int(minute))
    except (TypeError, ValueError):
        return fallback


def in_schedule(now_time, schedule):
    """Return True when now_time falls inside a monitoring window.

    start == end means "always on". Windows that cross midnight are
    supported (e.g. 22:30 -> 06:00).
    """

    schedule = schedule or {}

    start = _parse_hhmm(schedule.get("start", "00:00"), dt_time(0, 0))
    end = _parse_hhmm(schedule.get("end", "00:00"), dt_time(0, 0))

    if start == end:
        return True

    if start < end:
        return start <= now_time < end

    return now_time >= start or now_time < end


def _side(point, a, b):
    """Signed side of point relative to the directed line a -> b."""

    return (
        (b[0] - a[0]) * (point[1] - a[1])
        - (b[1] - a[1]) * (point[0] - a[0])
    )


def _orientation(a, b, c):
    """Orientation of the triplet (a, b, c): 1, -1, or 0 (collinear)."""

    value = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    if value > 1e-12:
        return 1

    if value < -1e-12:
        return -1

    return 0


def _segments_intersect(p1, p2, p3, p4):
    """True when the movement segment p1->p2 crosses the line segment p3->p4."""

    o1 = _orientation(p1, p2, p3)
    o2 = _orientation(p1, p2, p4)
    o3 = _orientation(p3, p4, p1)
    o4 = _orientation(p3, p4, p2)

    return o1 != o2 and o3 != o4


class RuleEngine:
    """Evaluates configured detection rules per tracked person.

    All coordinates are normalized (0..1) so rules are resolution
    independent. State is kept per (track_id, rule name) and pruned when
    a track disappears.
    """

    def __init__(self, config, zone_provider=None, schedule=None):

        self.rules = [
            rule
            for rule in config.get("rules", [])
            if isinstance(rule, dict)
        ]

        self.default_cooldown = float(
            config.get("alerts", {}).get("cooldown_seconds", 60)
        )

        self.schedule = schedule or config.get("schedule", {})

        self.zone_provider = zone_provider

        # track_id -> {rule_name: state}
        self.state = {}

        # (track_id, rule_name) -> monotonic time of last emitted event
        self.last_emit = {}

        # track_id -> monotonic time last seen
        self.last_seen = {}

        # rule name -> state for frame-level rules (multi_person)
        self.group_state = {}

    # ==================================
    # PUBLIC API
    # ==================================

    def update(self, track_id, point, inside_zone, now=None, class_name=None):
        """Evaluate every rule for one tracked object.

        `point` is the normalized foot position (x, y).
        `inside_zone` is whether the point is inside the main restricted zone.
        `class_name` is the YOLO class name (person, car, ...).
        Returns a list of event dicts (possibly empty).
        """

        now = time.monotonic() if now is None else now

        self.last_seen[track_id] = now

        rule_state = self.state.setdefault(track_id, {})

        events = []

        for rule in self.rules:

            if not rule.get("enabled", True):
                continue

            rule_schedule = rule.get("schedule") or self.schedule

            if not in_schedule(datetime.now().time(), rule_schedule):
                continue

            rule_type = rule.get("type")

            name = rule.get("name", rule_type)

            state = rule_state.setdefault(name, {})

            if rule_type == "zone_intrusion":

                events.extend(
                    self._evaluate_zone_intrusion(
                        rule, name, state, track_id, inside_zone, now
                    )
                )

            elif rule_type == "dwell":

                events.extend(
                    self._evaluate_dwell(
                        rule, name, state, track_id, inside_zone, now
                    )
                )

            elif rule_type == "line_crossing":

                events.extend(
                    self._evaluate_line_crossing(
                        rule, name, state, track_id, point, now
                    )
                )

        for event in events:

            event.setdefault("class_name", class_name or "")

        return events

    def update_multi_person(self, person_count, now=None):
        """Raise an event when more than one person is visible at once."""

        now = time.monotonic() if now is None else now

        person_count = int(person_count or 0)

        events = []

        for rule in self.rules:

            if rule.get("type") != "multi_person":
                continue

            if not rule.get("enabled", True):
                continue

            rule_schedule = rule.get("schedule") or self.schedule

            if not in_schedule(datetime.now().time(), rule_schedule):
                continue

            name = rule.get("name", "Multiple Persons Detected")

            state = self.group_state.setdefault(
                name, {"frames": 0, "active": False}
            )

            min_count = max(2, int(rule.get("min_count", 2)))

            confirm_frames = max(1, int(rule.get("confirm_frames", 2)))

            if person_count >= min_count:

                state["frames"] = state.get("frames", 0) + 1

                if (
                    not state.get("active")
                    and state["frames"] >= confirm_frames
                ):

                    state["active"] = True

                    emitted = self._emit(
                        rule,
                        None,
                        now,
                        "multi_person",
                        person_count=person_count
                    )

                    for event in emitted:

                        event.setdefault("class_name", "person")

                    events.extend(emitted)

            else:

                state["frames"] = 0

                state["active"] = False

        return events

    def prune(self, now=None, timeout_seconds=8.0):
        """Drop state for tracks that have not been seen recently."""

        now = time.monotonic() if now is None else now

        stale = [
            track_id
            for track_id, seen in self.last_seen.items()
            if now - seen >= timeout_seconds
        ]

        for track_id in stale:

            self.last_seen.pop(track_id, None)
            self.state.pop(track_id, None)

            for key in list(self.last_emit.keys()):

                if key[0] == track_id:
                    self.last_emit.pop(key, None)

    def reset(self):
        """Clear all tracking state (used on schedule changes / reconnects)."""

        self.state.clear()
        self.last_emit.clear()
        self.last_seen.clear()
        self.group_state.clear()

    # ==================================
    # RULE IMPLEMENTATIONS
    # ==================================

    def _evaluate_zone_intrusion(
        self, rule, name, state, track_id, inside, now
    ):

        confirm_frames = int(rule.get("confirm_frames", 3))

        exit_seconds = float(rule.get("exit_seconds", 3))

        if inside:

            state["frames"] = state.get("frames", 0) + 1

            state["outside_since"] = None

            if (
                not state.get("active")
                and state["frames"] >= confirm_frames
            ):
                state["active"] = True

                return self._emit(
                    rule, track_id, now, "zone_intrusion"
                )

            return []

        state["frames"] = 0

        if state.get("active"):

            if state.get("outside_since") is None:
                state["outside_since"] = now

            if now - state["outside_since"] >= exit_seconds:
                state["active"] = False
                state["outside_since"] = None

        return []

    def _evaluate_dwell(
        self, rule, name, state, track_id, inside, now
    ):

        min_seconds = float(rule.get("min_seconds", 15))

        exit_seconds = float(rule.get("exit_seconds", 3))

        if inside:

            state["outside_since"] = None

            if "inside_since" not in state:
                state["inside_since"] = now
                state["notified"] = False

            dwell_seconds = now - state["inside_since"]

            if (
                not state.get("notified")
                and dwell_seconds >= min_seconds
            ):
                state["notified"] = True

                return self._emit(
                    rule,
                    track_id,
                    now,
                    "dwell",
                    dwell_seconds=round(dwell_seconds, 1)
                )

            return []

        if "inside_since" in state:

            if state.get("outside_since") is None:
                state["outside_since"] = now

            if now - state["outside_since"] >= exit_seconds:
                state.pop("inside_since", None)
                state.pop("notified", None)
                state.pop("outside_since", None)

        return []

    def _evaluate_line_crossing(
        self, rule, name, state, track_id, point, now
    ):

        line = rule.get("line")

        if (
            not isinstance(line, (list, tuple))
            or len(line) != 2
        ):
            return []

        a, b = line

        side = _side(point, a, b)

        if abs(side) < 1e-9:
            # Exactly on the line: keep the previous side.
            return []

        current_side = 1 if side > 0 else -1

        previous_side = state.get("side")

        previous_point = state.get("last_point")

        state["side"] = current_side

        state["last_point"] = point

        if previous_side is None or previous_side == current_side:
            return []

        # Sides flipped, but only count it if the movement actually crossed
        # the drawn line segment (not some far-away extension of it).
        if (
            previous_point is None
            or not _segments_intersect(previous_point, point, a, b)
        ):
            return []

        direction = rule.get("direction", "any")

        crossed = (
            "positive_to_negative"
            if previous_side > 0
            else "negative_to_positive"
        )

        if direction in ("in", "positive_to_negative"):
            if crossed != "positive_to_negative":
                return []

        elif direction in ("out", "negative_to_positive"):
            if crossed != "negative_to_positive":
                return []

        return self._emit(
            rule,
            track_id,
            now,
            "line_crossing",
            direction=crossed
        )

    # ==================================
    # EVENT EMISSION
    # ==================================

    def _emit(self, rule, track_id, now, event_type, **extra):

        name = rule.get("name", event_type)

        key = (track_id, name)

        cooldown = float(
            rule.get("cooldown_seconds", self.default_cooldown)
        )

        if now - self.last_emit.get(key, -1e9) < cooldown:
            return []

        self.last_emit[key] = now

        event = {
            "type": event_type,
            "rule": name,
            "severity": rule.get("severity", "medium"),
            "track_id": track_id,
        }

        event.update(extra)

        return [event]
