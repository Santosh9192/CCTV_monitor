import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path


def configure_logging(project_dir):
    """Log to console and to a rotating file under recordings/logs."""

    log_dir = Path(project_dir) / "recordings" / "logs"

    log_dir.mkdir(parents=True, exist_ok=True)

    level_name = os.getenv("SMARTCCTV_LOG_LEVEL", "INFO").upper()

    level = getattr(logging, level_name, logging.INFO)

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s"
    )

    root = logging.getLogger()

    root.setLevel(level)

    for handler in list(root.handlers):

        if isinstance(handler, RotatingFileHandler):
            root.removeHandler(handler)

    file_handler = RotatingFileHandler(
        log_dir / "smart_cctv.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8"
    )

    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()

    console_handler.setFormatter(formatter)

    root.addHandler(file_handler)

    root.addHandler(console_handler)

    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    return logging.getLogger("smart_cctv")
