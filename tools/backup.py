"""Back up the database, config files, and zones.

Usage:
    python tools/backup.py                  # save to backups/backup-<date>/
    python tools/backup.py --dest D:/backup # save under another folder
    python tools/backup.py --keep 5         # remove old backups, keep 5

The events database is copied with the SQLite backup API, so the copy is
safe while the app is running. The .env file is not copied because it holds
secrets. Note: the Telegram bot token that was hardcoded in old test scripts
was exposed; revoke it in Telegram (BotFather) if the code was shared.
"""

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent

DB_FILE = PROJECT_DIR / "recordings" / "events.db"

ZONES_DIR = PROJECT_DIR / "recordings" / "zones"

CONFIG_FILES = [
    PROJECT_DIR / "recordings" / "restricted_zone.json",
    PROJECT_DIR / "app" / "config.json",
    PROJECT_DIR / "app" / "config.production.json"
]


def backup_database(source, target):
    """Copy the SQLite database safely, even while the app is running."""

    if not source.exists():
        return False

    source_conn = sqlite3.connect(str(source))
    target.parent.mkdir(parents=True, exist_ok=True)
    target_conn = sqlite3.connect(str(target))

    try:
        source_conn.backup(target_conn)
    finally:
        target_conn.close()
        source_conn.close()

    return True


def copy_file(source, target_root):
    if not source.exists():
        return False
    target = target_root / source.relative_to(PROJECT_DIR)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return True


def prune_old_backups(dest, keep):
    if keep is None or keep < 1:
        return []
    backups = sorted(
        path for path in dest.iterdir()
        if path.is_dir() and path.name.startswith("backup-")
    )
    removed = []
    for old in backups[:-keep]:
        shutil.rmtree(old)
        removed.append(old)
    return removed


def main():
    parser = argparse.ArgumentParser(
        description="Back up Smart CCTV AI data"
    )
    parser.add_argument(
        "--dest",
        default=str(PROJECT_DIR / "backups"),
        help="parent folder for the backup (default: project backups/)"
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=10,
        help="keep only this many latest backups (default: 10, 0 = keep all)"
    )
    args = parser.parse_args()

    dest = Path(args.dest)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = dest / f"backup-{stamp}"
    target.mkdir(parents=True, exist_ok=True)

    saved = []

    if backup_database(DB_FILE, target / "events.db"):
        saved.append("events.db")
    else:
        print("Skip: missing recordings/events.db")

    for path in CONFIG_FILES:
        if copy_file(path, target):
            saved.append(str(path.relative_to(PROJECT_DIR)))
        else:
            print(f"Skip: missing {path.relative_to(PROJECT_DIR)}")

    if ZONES_DIR.exists():
        zones_target = target / ZONES_DIR.relative_to(PROJECT_DIR)
        shutil.copytree(ZONES_DIR, zones_target, dirs_exist_ok=True)
        saved.append(str(ZONES_DIR.relative_to(PROJECT_DIR)) + "/")

    for removed in prune_old_backups(dest, args.keep):
        print(f"Removed old backup: {removed.name}")

    if not saved:
        print("Nothing to back up.")
        return 1

    print(f"Backup saved to {target}")
    for item in saved:
        print(f"  {item}")
    print("Restore: stop the app, copy the files back, start the app.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
