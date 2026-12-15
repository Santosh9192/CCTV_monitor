import os
import secrets
import threading
import time
from collections import deque
from functools import wraps
from pathlib import Path

from flask import jsonify, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash


def load_or_create_secret(project_dir):
    """Persistent Flask session secret, kept out of source control."""

    path = Path(project_dir) / "recordings" / ".session_secret"

    path.parent.mkdir(parents=True, exist_ok=True)

    if path.exists():

        value = path.read_text(encoding="utf-8").strip()

        if value:
            return value

    value = secrets.token_hex(32)

    path.write_text(value, encoding="utf-8")

    return value


def write_password_hash(env_path, password_hash):
    """Set SMARTCCTV_PASSWORD_HASH in the .env file."""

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


def ensure_credentials(config, env_path):
    """Create an admin password on first run and persist only its hash.

    Returns the generated plaintext password once, or None when a
    credential already exists (or is supplied by environment).
    """

    security = config.setdefault("security", {})

    if os.getenv("SMARTCCTV_PASSWORD") or os.getenv("SMARTCCTV_PASSWORD_HASH"):
        return None

    if security.get("password_hash"):
        return None

    password = secrets.token_urlsafe(9)

    security.setdefault("username", "admin")

    password_hash = generate_password_hash(password)

    security["password_hash"] = password_hash

    # Keep the secret out of config.json: store the hash in .env.
    try:

        write_password_hash(env_path, password_hash)

        os.environ["SMARTCCTV_PASSWORD_HASH"] = password_hash

    except OSError as error:

        print("Could not persist credentials:", error)

        os.environ["SMARTCCTV_PASSWORD_HASH"] = password_hash

    return password


def authenticate(config, username, password):
    """Return the role for valid credentials, else None.

    Precedence: environment credentials, then the stored hash, then the
    optional read-only viewer account.
    """

    security = config.get("security", {})

    if not security.get("enabled", True):
        return "admin"

    env_user = os.getenv(
        "SMARTCCTV_USER",
        security.get("username", "admin")
    )

    env_password = os.getenv("SMARTCCTV_PASSWORD")

    if env_password and username == env_user and password == env_password:
        return "admin"

    env_hash = os.getenv("SMARTCCTV_PASSWORD_HASH")

    if (
        env_hash
        and username == env_user
        and check_password_hash(env_hash, password)
    ):
        return "admin"

    stored_user = security.get("username", "admin")

    stored_hash = security.get("password_hash")

    if (
        stored_hash
        and username == stored_user
        and check_password_hash(stored_hash, password)
    ):
        return "admin"

    viewer_password = os.getenv("SMARTCCTV_VIEWER_PASSWORD")

    viewer_user = os.getenv("SMARTCCTV_VIEWER_USER", "viewer")

    if (
        viewer_password
        and username == viewer_user
        and password == viewer_password
    ):
        return "viewer"

    return None


_AUTH_ENABLED = True


def set_auth_enabled(value):

    global _AUTH_ENABLED

    _AUTH_ENABLED = bool(value)


def is_admin():
    return session.get("role") == "admin"


def get_csrf_token():
    """Return the session CSRF token, creating it on first use."""

    token = session.get("_csrf")

    if not token:

        token = secrets.token_urlsafe(32)

        session["_csrf"] = token

    return token


def validate_csrf_token():
    """Check form field or X-CSRF-Token header against the session token."""

    expected = session.get("_csrf")

    if not expected:
        return False

    supplied = (
        request.headers.get("X-CSRF-Token")
        or request.form.get("csrf_token")
        or ""
    )

    return bool(supplied) and secrets.compare_digest(
        str(expected), str(supplied)
    )


LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 900

_login_failures = {}
_login_lock = threading.Lock()


def login_rate_limited(ip):
    """Return True when this IP failed too many logins recently."""

    now = time.monotonic()

    with _login_lock:

        attempts = _login_failures.get(ip)

        if not attempts:
            return False

        while attempts and now - attempts[0] > LOGIN_WINDOW_SECONDS:
            attempts.popleft()

        if not attempts:
            _login_failures.pop(ip, None)
            return False

        return len(attempts) >= LOGIN_MAX_FAILURES


def record_login_failure(ip):

    now = time.monotonic()

    with _login_lock:

        if len(_login_failures) > 10000:
            _login_failures.clear()

        attempts = _login_failures.setdefault(ip, deque())

        attempts.append(now)


def clear_login_failures(ip):

    with _login_lock:
        _login_failures.pop(ip, None)


def login_required(role=None):
    """Protect a view; API calls get JSON errors, pages get a redirect."""

    def decorator(function):

        @wraps(function)
        def wrapper(*args, **kwargs):

            if not _AUTH_ENABLED:
                return function(*args, **kwargs)

            if not session.get("user"):

                if request.path.startswith("/api/"):

                    return jsonify({

                        "success": False,

                        "message": "Authentication required."

                    }), 401

                return redirect(
                    url_for("login_page", next=request.path)
                )

            if role == "admin" and not is_admin():

                return jsonify({

                    "success": False,

                    "message": "Admin role required."

                }), 403

            return function(*args, **kwargs)

        return wrapper

    return decorator
