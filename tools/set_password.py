"""Set the dashboard admin password hash in .env.

Usage:
    python tools/set_password.py              # prompt for a password
    python tools/set_password.py --generate   # create a strong random password
    python tools/set_password.py --env path   # use another .env file
"""

import argparse
import getpass
import secrets
import sys
from pathlib import Path

from werkzeug.security import generate_password_hash

PROJECT_DIR = Path(__file__).resolve().parent.parent

MIN_LENGTH = 12


def write_hash(env_path, password_hash):
    path = Path(env_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    output = []
    replaced = False
    for line in lines:
        if line.strip().startswith("SMARTCCTV_PASSWORD_HASH="):
            output.append("SMARTCCTV_PASSWORD_HASH=" + password_hash)
            replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append("SMARTCCTV_PASSWORD_HASH=" + password_hash)
    path.write_text("\n".join(output) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(
        description="Set the Smart CCTV AI admin password in .env"
    )
    parser.add_argument(
        "--generate",
        action="store_true",
        help="generate a random password and print it once"
    )
    parser.add_argument(
        "--env",
        default=str(PROJECT_DIR / ".env"),
        help="path to the .env file (default: project .env)"
    )
    args = parser.parse_args()

    if args.generate:
        password = secrets.token_urlsafe(18)
        print("Generated password (save it now, it is shown once):")
        print(password)
    else:
        password = getpass.getpass("New admin password: ")
        confirm = getpass.getpass("Repeat password: ")
        if password != confirm:
            print("Passwords do not match.")
            return 1
        if len(password) < MIN_LENGTH:
            print(f"Password must be at least {MIN_LENGTH} characters.")
            return 1

    password_hash = generate_password_hash(password)

    try:
        write_hash(args.env, password_hash)
    except OSError as error:
        print("Could not write .env:", error)
        return 1

    print(f"Password hash saved to {args.env}")
    print("Remove SMARTCCTV_PASSWORD from .env if it is set there.")

    if args.env:
        env_text = Path(args.env).read_text(encoding="utf-8")
        if "SMARTCCTV_PASSWORD=" in env_text and any(
            line.strip().startswith("SMARTCCTV_PASSWORD=")
            and line.strip().split("=", 1)[1].strip()
            for line in env_text.splitlines()
        ):
            print("WARNING: SMARTCCTV_PASSWORD is set in .env and takes priority.")
            print("Clear it so the stored hash is used.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
