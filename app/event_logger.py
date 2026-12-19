import sqlite3
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import cv2


# ==================================
# PROJECT CONFIGURATION
# ==================================

PROJECT_DIR = Path(__file__).resolve().parent.parent

RECORDINGS_DIR = PROJECT_DIR / "recordings"

IMAGES_DIR = RECORDINGS_DIR / "detections"

CLIPS_DIR = RECORDINGS_DIR / "clips"

DATABASE_PATH = RECORDINGS_DIR / "events.db"


# ==================================
# DATABASE CONNECTION
# ==================================

def get_database_connection():

    connection = sqlite3.connect(
        DATABASE_PATH,
        timeout=10
    )

    connection.row_factory = sqlite3.Row

    # WAL keeps the camera thread and web thread from blocking each other.
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA busy_timeout=10000")

    return connection


# ==================================
# INITIALIZE / MIGRATE DATABASE
# ==================================

# Columns added after the original schema. Existing databases get them
# added in place, so old installs keep their history.
ADDED_COLUMNS = {
    "event_type": "TEXT DEFAULT 'zone_intrusion'",
    "severity": "TEXT DEFAULT 'medium'",
    "rule_name": "TEXT DEFAULT ''",
    "track_id": "INTEGER",
    "dwell_seconds": "REAL",
    "status": "TEXT DEFAULT 'open'",
    "sensor_confirmed": "INTEGER DEFAULT 0",
    "incident_id": "TEXT",
    "acknowledged_at": "TEXT",
    "resolved_at": "TEXT",
    "label": "TEXT",
    "notes": "TEXT",
    "clip_path": "TEXT",
    "clip_sha256": "TEXT",
    "camera_id": "TEXT DEFAULT 'cam1'",
    "class_name": "TEXT DEFAULT ''",
    "person_count": "INTEGER"
}


def initialize_database():

    RECORDINGS_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    IMAGES_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    connection = get_database_connection()

    try:

        connection.execute("""
            CREATE TABLE IF NOT EXISTS detection_events (

                id INTEGER PRIMARY KEY AUTOINCREMENT,

                detection_time TEXT NOT NULL,

                image_path TEXT NOT NULL,

                telegram_status TEXT DEFAULT 'Pending'

            )
        """)

        existing = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(detection_events)"
            ).fetchall()
        }

        for column, definition in ADDED_COLUMNS.items():

            if column not in existing:

                connection.execute(
                    f"ALTER TABLE detection_events "
                    f"ADD COLUMN {column} {definition}"
                )

                print(f"Database Migrated: added column '{column}'")

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_events_time
            ON detection_events (detection_time DESC)
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_events_severity
            ON detection_events (severity)
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_events_incident
            ON detection_events (incident_id)
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS iot_devices (

                device_id TEXT PRIMARY KEY,

                device_type TEXT,

                name TEXT,

                firmware TEXT,

                online INTEGER DEFAULT 0,

                rssi INTEGER,

                last_seen TEXT
            )
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS iot_events (

                id INTEGER PRIMARY KEY AUTOINCREMENT,

                device_id TEXT NOT NULL,

                event_type TEXT NOT NULL,

                value TEXT,

                severity TEXT DEFAULT 'medium',

                created_at TEXT NOT NULL
            )
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_iot_events_time
            ON iot_events (created_at DESC)
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (

                id INTEGER PRIMARY KEY AUTOINCREMENT,

                timestamp TEXT NOT NULL,

                actor TEXT,

                action TEXT NOT NULL,

                target TEXT,

                detail TEXT,

                ip TEXT
            )
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_audit_time
            ON audit_log (timestamp DESC)
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS alarms (

                id INTEGER PRIMARY KEY AUTOINCREMENT,

                created_at TEXT NOT NULL,

                source TEXT,

                reason TEXT,

                severity TEXT,

                status TEXT NOT NULL DEFAULT 'active',

                siren_on INTEGER DEFAULT 1,

                cleared_at TEXT,

                cleared_by TEXT
            )
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_alarms_status
            ON alarms (status)
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS system_state (

                key TEXT PRIMARY KEY,

                value TEXT
            )
        """)

        connection.commit()

        print("Detection Database Initialized Successfully!")

    finally:

        connection.close()


# ==================================
# INCIDENT GROUPING
# ==================================

def _resolve_incident_id(
    connection,
    track_id,
    rule_name,
    window_seconds,
    camera_id="cam1"
):
    """Reuse the open incident for this track/rule if it is recent.

    A single person crossing a zone can emit several events (zone,
    dwell, line crossing). They belong to one incident.
    """

    window_seconds = int(window_seconds or 0)

    if window_seconds > 0:

        cutoff = (
            datetime.now() - timedelta(seconds=window_seconds)
        ).strftime("%Y-%m-%d %H:%M:%S")

        row = None

        if track_id is not None:

            # A tracked person keeps their incident; a new track is a new
            # incident, never merged into someone else's by rule name.
            row = connection.execute("""
                SELECT incident_id
                FROM detection_events
                WHERE track_id = ?
                  AND COALESCE(camera_id, 'cam1') = ?
                  AND detection_time >= ?
                  AND incident_id IS NOT NULL
                ORDER BY id DESC
                LIMIT 1
            """, (track_id, camera_id or "cam1", cutoff)).fetchone()

        elif rule_name:

            # No tracking information: group consecutive same-rule events.
            row = connection.execute("""
                SELECT incident_id
                FROM detection_events
                WHERE rule_name = ?
                  AND COALESCE(camera_id, 'cam1') = ?
                  AND detection_time >= ?
                  AND incident_id IS NOT NULL
                ORDER BY id DESC
                LIMIT 1
            """, (rule_name, camera_id or "cam1", cutoff)).fetchone()

        if row is not None and row["incident_id"]:

            return row["incident_id"]

    return (
        f"INC-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        f"-{uuid.uuid4().hex[:4]}"
    )


# ==================================
# SAVE DETECTION EVENT
# ==================================

def save_detection_event(
    frame,
    event_type="zone_intrusion",
    severity="medium",
    rule_name="",
    track_id=None,
    dwell_seconds=None,
    sensor_confirmed=0,
    quality=80,
    max_width=960,
    incident_window_seconds=60,
    camera_id="cam1",
    class_name="",
    person_count=None
):

    timestamp = datetime.now().strftime(
        "%Y-%m-%d_%H-%M-%S-%f"
    )

    image_name = f"person_{timestamp}.jpg"

    image_path = IMAGES_DIR / image_name

    evidence = frame

    # Keep evidence small: full-resolution frames are the fastest way to
    # fill a small disk.
    if max_width and frame.shape[1] > max_width:

        scale = max_width / frame.shape[1]

        evidence = cv2.resize(
            frame,
            (max_width, int(frame.shape[0] * scale)),
            interpolation=cv2.INTER_AREA
        )

    success = cv2.imwrite(
        str(image_path),
        evidence,
        [cv2.IMWRITE_JPEG_QUALITY, int(quality)]
    )

    if not success:

        print("ERROR: Could Not Save Detection Image!")

        return None

    connection = get_database_connection()

    try:

        cursor = connection.cursor()

        incident_id = _resolve_incident_id(
            connection,
            track_id,
            rule_name,
            incident_window_seconds,
            camera_id=camera_id
        )

        cursor.execute("""
            INSERT INTO detection_events
            (
                detection_time,
                image_path,
                telegram_status,
                event_type,
                severity,
                rule_name,
                track_id,
                dwell_seconds,
                status,
                sensor_confirmed,
                incident_id,
                camera_id,
                class_name,
                person_count
            )

            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)

        """, (
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            str(image_path),
            "Pending",
            event_type,
            severity,
            rule_name,
            track_id,
            dwell_seconds,
            "open",
            1 if sensor_confirmed else 0,
            incident_id,
            camera_id or "cam1",
            class_name or "",
            person_count
        ))

        event_id = cursor.lastrowid

        connection.commit()

        print(
            f"Detection Event Saved! ID: {event_id} "
            f"Rule: {rule_name} Severity: {severity}"
        )

        return event_id

    except sqlite3.Error as error:

        print("Database Save Error:", error)

        # Avoid leaving an orphan image
        try:
            image_path.unlink(missing_ok=True)
        except OSError:
            pass

        return None

    finally:

        connection.close()


# ==================================
# UPDATE TELEGRAM STATUS
# ==================================

def update_telegram_status(event_id, status):

    connection = get_database_connection()

    try:

        cursor = connection.cursor()

        cursor.execute("""
            UPDATE detection_events

            SET telegram_status = ?

            WHERE id = ?

        """, (
            status,
            event_id
        ))

        connection.commit()

        if cursor.rowcount == 0:

            print(
                f"WARNING: Event ID {event_id} Not Found!"
            )

    except sqlite3.Error as error:

        print("Telegram Status Update Error:", error)

    finally:

        connection.close()


# ==================================
# EVIDENCE CLIP
# ==================================

def update_event_clip(event_id, clip_path, clip_sha256):

    connection = get_database_connection()

    try:

        connection.execute("""
            UPDATE detection_events
            SET clip_path = ?, clip_sha256 = ?
            WHERE id = ?
        """, (str(clip_path), clip_sha256, int(event_id)))

        connection.commit()

        return True

    except sqlite3.Error as error:

        print("Clip Save Error:", error)

        return False

    finally:

        connection.close()


# ==================================
# READ EVENTS (BOUNDED)
# ==================================

def _valid_date(value):
    """Return value when it is a YYYY-MM-DD date, else None."""

    if not value:
        return None

    try:

        datetime.strptime(str(value).strip(), "%Y-%m-%d")

        return str(value).strip()

    except ValueError:

        return None


def _reset_event_id_sequence(connection):
    """Start event IDs at 1 again after the table becomes empty."""

    remaining = connection.execute(
        "SELECT COUNT(*) FROM detection_events"
    ).fetchone()[0]

    if remaining:
        return

    try:

        connection.execute(
            "DELETE FROM sqlite_sequence WHERE name = 'detection_events'"
        )

        connection.commit()

    except sqlite3.OperationalError:

        pass


def get_events(
    limit=50,
    offset=0,
    since_id=None,
    camera_id=None,
    severity=None,
    status=None,
    label=None,
    search=None,
    class_name=None,
    start_date=None,
    end_date=None
):
    """Return at most `limit` rows, newest first.

    Never load the whole table: the dashboard polls this endpoint.
    Optional filters: camera, severity, status, label, free text search
    and an inclusive detection date range (YYYY-MM-DD).
    """

    limit = max(1, min(int(limit), 200))

    offset = max(0, int(offset))

    camera_id = str(camera_id).strip() if camera_id else None

    severity = str(severity).strip().lower() if severity else None

    status = str(status).strip().lower() if status else None

    label = str(label).strip().lower() if label else None

    search = str(search).strip() if search else None

    class_name = str(class_name).strip().lower() if class_name else None

    start_date = _valid_date(start_date)

    end_date = _valid_date(end_date)

    query = """
        SELECT
            id,
            detection_time,
            image_path,
            telegram_status,
            event_type,
            severity,
            rule_name,
            track_id,
            dwell_seconds,
            status,
            sensor_confirmed,
            incident_id,
            acknowledged_at,
            resolved_at,
            label,
            notes,
            clip_path,
            clip_sha256,
            camera_id,
            class_name,
            person_count

        FROM detection_events
    """

    conditions = []
    params = []

    if camera_id:

        conditions.append("COALESCE(camera_id, 'cam1') = ?")
        params.append(camera_id)

    if severity:

        conditions.append("LOWER(COALESCE(severity, 'medium')) = ?")
        params.append(severity)

    if status:

        conditions.append("LOWER(COALESCE(status, 'open')) = ?")
        params.append(status)

    if label:

        conditions.append("LOWER(COALESCE(label, '')) = ?")
        params.append(label)

    if class_name:

        conditions.append("LOWER(COALESCE(class_name, '')) = ?")
        params.append(class_name)

    if search:

        like = "%" + search.replace("%", "\\%").replace("_", "\\_") + "%"

        conditions.append("""(
            COALESCE(rule_name, '') LIKE ? ESCAPE '\\'
            OR COALESCE(event_type, '') LIKE ? ESCAPE '\\'
            OR COALESCE(incident_id, '') LIKE ? ESCAPE '\\'
            OR COALESCE(camera_id, '') LIKE ? ESCAPE '\\'
            OR CAST(id AS TEXT) LIKE ? ESCAPE '\\'
        )""")

        params.extend([like, like, like, like, like])

    if start_date:

        conditions.append("detection_time >= ?")
        params.append(start_date + " 00:00:00")

    if end_date:

        conditions.append("detection_time <= ?")
        params.append(end_date + " 23:59:59")

    if since_id is not None:

        conditions.append("id > ?")
        params.append(int(since_id))

    if conditions:

        query += " WHERE " + " AND ".join(conditions)

    if since_id is not None:

        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)

    else:

        query += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

    connection = get_database_connection()

    try:

        rows = connection.execute(query, params).fetchall()

        return rows

    finally:

        connection.close()


# ==================================
# AGGREGATE STATS (SQL, NOT PYTHON)
# ==================================

def get_stats():

    connection = get_database_connection()

    try:

        row = connection.execute("""
            SELECT
                COUNT(*)                                              AS total,
                COALESCE(SUM(telegram_status = 'Sent'), 0)            AS sent,
                COALESCE(SUM(status = 'open'), 0)                     AS open_events,
                COALESCE(SUM(severity IN ('high', 'critical')), 0)    AS high_severity
            FROM detection_events
        """).fetchone()

        return {
            "total": row["total"],
            "sent": row["sent"],
            "open": row["open_events"],
            "high_severity": row["high_severity"]
        }

    finally:

        connection.close()


# ==================================
# RETENTION
# ==================================

def prune_events(retention_days=7, max_events=5000):
    """Delete old events and their evidence images.

    Two policies, whichever removes more:
      * rows older than `retention_days`
      * oldest rows beyond `max_events`
    """

    targets = {}

    removed_images = 0

    connection = get_database_connection()

    try:

        cursor = connection.cursor()

        if retention_days and retention_days > 0:

            cutoff = (
                datetime.now() - timedelta(days=int(retention_days))
            ).strftime("%Y-%m-%d %H:%M:%S")

            for row in cursor.execute("""
                SELECT id, image_path, clip_path
                FROM detection_events
                WHERE detection_time < ?
            """, (cutoff,)).fetchall():

                targets[row["id"]] = row

        if max_events and max_events > 0:

            total = cursor.execute(
                "SELECT COUNT(*) FROM detection_events"
            ).fetchone()[0]

            if total > int(max_events):

                for row in cursor.execute("""
                    SELECT id, image_path, clip_path
                    FROM detection_events
                    ORDER BY id ASC
                    LIMIT ?
                """, (total - int(max_events),)).fetchall():

                    targets[row["id"]] = row

        # Rows whose clip file could not be removed stay in the database so
        # the next prune retries them (e.g. a clip being downloaded on
        # Windows holds a file lock).
        protected = set()

        for row in targets.values():

            # Clip first: if it is locked, keep the row (and its image) for
            # the next prune instead of leaving a broken record.
            if row["clip_path"]:

                clip_file = CLIPS_DIR / Path(row["clip_path"]).name

                try:

                    if clip_file.exists():
                        clip_file.unlink()

                except OSError as error:

                    print("Clip Delete Error:", error)

                    protected.add(row["id"])

                    continue

            image_file = IMAGES_DIR / Path(row["image_path"]).name

            try:

                if image_file.exists():

                    image_file.unlink()

                    removed_images += 1

            except OSError as error:

                print("Image Delete Error:", error)

        deletable = [
            event_id
            for event_id in targets
            if event_id not in protected
        ]

        if deletable:

            cursor.executemany(
                "DELETE FROM detection_events WHERE id = ?",
                [(event_id,) for event_id in deletable]
            )

            connection.commit()

        removed_rows = len(deletable)

        _reset_event_id_sequence(connection)

    finally:

        connection.close()

    # VACUUM needs its own connection outside a transaction.
    if removed_rows:

        vacuum = sqlite3.connect(DATABASE_PATH)

        try:

            vacuum.execute("VACUUM")

        finally:

            vacuum.close()


    orphan_clips = _sweep_orphan_clips()

    return {
        "rows": removed_rows,
        "images": removed_images,
        "orphan_clips": orphan_clips
    }


def clear_detection_history():
    """Delete every detection event and its evidence images and clips.

    A row whose clip is locked (for example mid-download on Windows) is kept
    so the next clear can retry it, the same way prune_events handles locks.
    """

    removed_rows = 0
    removed_images = 0
    removed_clips = 0
    skipped = 0

    connection = get_database_connection()

    try:

        cursor = connection.cursor()

        rows = cursor.execute("""
            SELECT id, image_path, clip_path
            FROM detection_events
        """).fetchall()

        protected = set()

        for row in rows:

            if row["clip_path"]:

                clip_file = CLIPS_DIR / Path(row["clip_path"]).name

                try:

                    if clip_file.exists():

                        clip_file.unlink()

                        removed_clips += 1

                except OSError as error:

                    print("Clip Delete Error:", error)

                    protected.add(row["id"])

                    continue

            image_file = IMAGES_DIR / Path(row["image_path"]).name

            try:

                if image_file.exists():

                    image_file.unlink()

                    removed_images += 1

            except OSError as error:

                print("Image Delete Error:", error)

        deletable = [
            row["id"] for row in rows if row["id"] not in protected
        ]

        skipped = len(rows) - len(deletable)

        if deletable:

            cursor.executemany(
                "DELETE FROM detection_events WHERE id = ?",
                [(event_id,) for event_id in deletable]
            )

            connection.commit()

        removed_rows = len(deletable)

        _reset_event_id_sequence(connection)

    finally:

        connection.close()

    if removed_rows:

        vacuum = sqlite3.connect(DATABASE_PATH)

        try:

            vacuum.execute("VACUUM")

        finally:

            vacuum.close()

    orphan_clips = _sweep_orphan_clips(min_age_seconds=0)

    return {
        "rows": removed_rows,
        "images": removed_images,
        "clips": removed_clips,
        "skipped": skipped,
        "orphan_clips": orphan_clips
    }


def _sweep_orphan_clips(min_age_seconds=3600):
    """Delete clip files that no database row references.

    Covers clips left behind by a crash or by an earlier failed delete.
    Fresh files are skipped so a clip still being written is never lost.
    """

    if not CLIPS_DIR.exists():
        return 0

    connection = get_database_connection()

    try:

        referenced = {
            Path(row["clip_path"]).name
            for row in connection.execute(
                "SELECT clip_path FROM detection_events "
                "WHERE clip_path IS NOT NULL"
            )
        }

    finally:

        connection.close()

    removed = 0

    now = time.time()

    for file in CLIPS_DIR.glob("*.mp4"):

        if file.name in referenced:
            continue

        try:

            if now - file.stat().st_mtime < min_age_seconds:
                continue

            file.unlink()

            removed += 1

        except OSError:
            pass

    return removed


# ==================================
# ALARM RECORDS
# ==================================

def create_alarm(source, reason, severity):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        cursor = connection.execute("""
            INSERT INTO alarms
                (created_at, source, reason, severity, status, siren_on)

            VALUES (?, ?, ?, ?, 'active', 1)
        """, (now, str(source), str(reason), str(severity)))

        connection.commit()

        return cursor.lastrowid

    finally:

        connection.close()


def get_active_alarm():

    connection = get_database_connection()

    try:

        row = connection.execute("""
            SELECT
                id,
                created_at,
                source,
                reason,
                severity,
                status,
                siren_on,
                cleared_at,
                cleared_by

            FROM alarms

            WHERE status IN ('active', 'silenced')

            ORDER BY id DESC

            LIMIT 1
        """).fetchone()

        return dict(row) if row else None

    finally:

        connection.close()


def set_alarm_status(alarm_id, status, actor=None):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        connection.execute("""
            UPDATE alarms
            SET status = ?,
                siren_on = 0,
                cleared_at = ?,
                cleared_by = ?
            WHERE id = ?
        """, (status, now, actor, int(alarm_id)))

        connection.commit()

        return True

    finally:

        connection.close()


def get_alarms(limit=50):

    connection = get_database_connection()

    try:

        return connection.execute("""
            SELECT
                id,
                created_at,
                source,
                reason,
                severity,
                status,
                siren_on,
                cleared_at,
                cleared_by

            FROM alarms

            ORDER BY id DESC

            LIMIT ?
        """, (max(1, min(int(limit), 200)),)).fetchall()

    finally:

        connection.close()


# ==================================
# PERSISTED SYSTEM STATE
# ==================================

def set_state(key, value):

    connection = get_database_connection()

    try:

        connection.execute("""
            INSERT INTO system_state (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (str(key), str(value)))

        connection.commit()

        return True

    finally:

        connection.close()


def get_state(key, default=None):

    connection = get_database_connection()

    try:

        row = connection.execute("""
            SELECT value FROM system_state WHERE key = ?
        """, (str(key),)).fetchone()

        return row["value"] if row else default

    except sqlite3.Error:

        return default

    finally:

        connection.close()


# ==================================
# AUDIT LOG
# ==================================

def log_audit(actor, action, target="", detail="", ip=None):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        connection.execute("""
            INSERT INTO audit_log
                (timestamp, actor, action, target, detail, ip)

            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            now,
            str(actor or "anonymous"),
            str(action),
            str(target or ""),
            str(detail or ""),
            ip
        ))

        connection.commit()

        return True

    except sqlite3.Error as error:

        print("Audit Log Error:", error)

        return False

    finally:

        connection.close()


def get_audit_log(limit=100):

    connection = get_database_connection()

    try:

        return connection.execute("""
            SELECT
                id,
                timestamp,
                actor,
                action,
                target,
                detail,
                ip

            FROM audit_log

            ORDER BY id DESC

            LIMIT ?
        """, (max(1, min(int(limit), 500)),)).fetchall()

    except sqlite3.Error as error:

        print("Audit Read Error:", error)

        return []

    finally:

        connection.close()


# ==================================
# IOT DEVICE REGISTRY
# ==================================

def upsert_iot_device(
    device_id,
    device_type=None,
    name=None,
    firmware=None,
    online=1,
    rssi=None
):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        connection.execute("""
            INSERT INTO iot_devices
                (device_id, device_type, name, firmware, online, rssi, last_seen)

            VALUES (?, ?, ?, ?, ?, ?, ?)

            ON CONFLICT(device_id) DO UPDATE SET
                device_type = COALESCE(excluded.device_type, iot_devices.device_type),
                name        = COALESCE(excluded.name, iot_devices.name),
                firmware    = COALESCE(excluded.firmware, iot_devices.firmware),
                online      = excluded.online,
                rssi        = COALESCE(excluded.rssi, iot_devices.rssi),
                last_seen   = excluded.last_seen
        """, (
            str(device_id),
            device_type,
            name,
            firmware,
            1 if online else 0,
            rssi,
            now
        ))

        connection.commit()

    except sqlite3.Error as error:

        print("IoT Device Save Error:", error)

    finally:

        connection.close()


def set_iot_device_online(device_id, online):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        connection.execute("""
            UPDATE iot_devices

            SET online = ?, last_seen = ?

            WHERE device_id = ?
        """, (1 if online else 0, now, str(device_id)))

        connection.commit()

    except sqlite3.Error as error:

        print("IoT Device Status Error:", error)

    finally:

        connection.close()


# ==================================
# IOT SENSOR EVENTS
# ==================================

def save_iot_event(device_id, event_type, value=None, severity="medium"):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        cursor = connection.cursor()

        cursor.execute("""
            INSERT INTO iot_events
                (device_id, event_type, value, severity, created_at)

            VALUES (?, ?, ?, ?, ?)
        """, (
            str(device_id),
            str(event_type),
            None if value is None else str(value),
            severity,
            now
        ))

        connection.commit()

        return cursor.lastrowid

    except sqlite3.Error as error:

        print("IoT Event Save Error:", error)

        return None

    finally:

        connection.close()


def get_iot_devices(limit=100):

    connection = get_database_connection()

    try:

        return connection.execute("""
            SELECT
                device_id,
                device_type,
                name,
                firmware,
                online,
                rssi,
                last_seen

            FROM iot_devices

            ORDER BY online DESC, last_seen DESC

            LIMIT ?
        """, (max(1, min(int(limit), 500)),)).fetchall()

    finally:

        connection.close()


def get_iot_events(limit=50):

    connection = get_database_connection()

    try:

        return connection.execute("""
            SELECT
                id,
                device_id,
                event_type,
                value,
                severity,
                created_at

            FROM iot_events

            ORDER BY id DESC

            LIMIT ?
        """, (max(1, min(int(limit), 200)),)).fetchall()

    finally:

        connection.close()


# ==================================
# INCIDENT LIFECYCLE
# ==================================

def acknowledge_event(event_id):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        cursor = connection.execute("""
            UPDATE detection_events
            SET status = 'acknowledged', acknowledged_at = ?
            WHERE id = ? AND status = 'open'
        """, (now, int(event_id)))

        connection.commit()

        return cursor.rowcount > 0

    finally:

        connection.close()


def resolve_event(event_id):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        cursor = connection.execute("""
            UPDATE detection_events
            SET status = 'resolved', resolved_at = ?,
                acknowledged_at = COALESCE(acknowledged_at, ?)
            WHERE id = ?
        """, (now, now, int(event_id)))

        connection.commit()

        return cursor.rowcount > 0

    finally:

        connection.close()


def label_event(event_id, label):
    """Mark an event as a true detection or a false alarm."""

    if label not in ("true_positive", "false_alarm"):

        raise ValueError("Invalid label")

    connection = get_database_connection()

    try:

        cursor = connection.execute("""
            UPDATE detection_events
            SET label = ?
            WHERE id = ?
        """, (label, int(event_id)))

        connection.commit()

        return cursor.rowcount > 0

    finally:

        connection.close()


def acknowledge_incident(incident_id):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        cursor = connection.execute("""
            UPDATE detection_events
            SET status = 'acknowledged', acknowledged_at = ?
            WHERE incident_id = ? AND status = 'open'
        """, (now, str(incident_id)))

        connection.commit()

        return cursor.rowcount

    finally:

        connection.close()


def resolve_incident(incident_id):

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    connection = get_database_connection()

    try:

        cursor = connection.execute("""
            UPDATE detection_events
            SET status = 'resolved', resolved_at = ?,
                acknowledged_at = COALESCE(acknowledged_at, ?)
            WHERE incident_id = ? AND status != 'resolved'
        """, (now, now, str(incident_id)))

        connection.commit()

        return cursor.rowcount

    finally:

        connection.close()


# ==================================
# INCIDENT + ACCURACY STATS
# ==================================

def get_incidents(limit=50):

    severity_rank = {
        4: "critical",
        3: "high",
        2: "medium",
        1: "low"
    }

    connection = get_database_connection()

    try:

        rows = connection.execute("""
            SELECT
                incident_id,
                COUNT(*)                AS events,
                MIN(detection_time)     AS first_seen,
                MAX(detection_time)     AS last_seen,
                SUM(status = 'open')    AS open_events,
                SUM(label = 'false_alarm') AS false_alarms,
                MAX(CASE severity
                        WHEN 'critical' THEN 4
                        WHEN 'high'     THEN 3
                        WHEN 'medium'   THEN 2
                        ELSE 1
                    END)            AS severity_rank,
                MAX(camera_id)          AS camera_id
            FROM detection_events
            WHERE incident_id IS NOT NULL
            GROUP BY incident_id
            ORDER BY MAX(id) DESC
            LIMIT ?
        """, (max(1, min(int(limit), 200)),)).fetchall()

        incidents = []

        for row in rows:

            incident = dict(row)

            incident["severity"] = severity_rank.get(
                incident.pop("severity_rank"), "low"
            )

            incidents.append(incident)

        return incidents

    finally:

        connection.close()


def get_label_stats():

    connection = get_database_connection()

    try:

        row = connection.execute("""
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(label = 'true_positive'), 0) AS true_positives,
                COALESCE(SUM(label = 'false_alarm'), 0)  AS false_alarms,
                COALESCE(SUM(status = 'open'), 0)        AS open_events,
                COALESCE(SUM(status = 'acknowledged'), 0) AS acknowledged,
                COALESCE(SUM(status = 'resolved'), 0)    AS resolved,
                COUNT(DISTINCT incident_id)              AS incidents
            FROM detection_events
        """).fetchone()

        stats = dict(row)

        labelled = (
            stats["true_positives"] + stats["false_alarms"]
        )

        if labelled > 0:

            stats["precision"] = round(
                stats["true_positives"] / labelled * 100, 1
            )

            stats["false_alarm_rate"] = round(
                stats["false_alarms"] / labelled * 100, 1
            )

        else:

            stats["precision"] = None

            stats["false_alarm_rate"] = None

        return stats

    finally:

        connection.close()
