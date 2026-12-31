"""Centralized logging configuration.

Sets up the `eve_mm` logger hierarchy (all module loggers are children of it)
with three sinks:

  - console          : INFO+ so the user sees progress live
  - data/logs/eve_mm.log        : full trail (INFO+), rotating
  - data/logs/eve_mm_error.log  : errors/warnings only (WARNING+), rotating

Call `setup_logging()` once at an entry point (CLI `main`, GUI `run_gui`).
It is idempotent — repeated calls are no-ops. Logs live under `data/` which is
gitignored, so they are never committed.

The separate error log exists so you can answer "what broke?" without scrolling
the full INFO trail. The trading-decision audit trail is a different thing and
lives in `data/audit.log` (see engine/risk.py).
"""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler

LOG_DIR = os.path.join("data", "logs")
FULL_LOG_NAME = "eve_mm.log"
ERROR_LOG_NAME = "eve_mm_error.log"
LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_BYTES = 5_000_000      # 5 MB per file
BACKUP_COUNT = 3           # keep 3 rotated backups -> ~20 MB cap per sink

_configured = False


def setup_logging(level: int = logging.INFO, log_dir: str = LOG_DIR) -> None:
    """Configure the `eve_mm` logger. Idempotent; safe to call from any entry point."""
    global _configured
    if _configured:
        return

    logger = logging.getLogger("eve_mm")
    logger.setLevel(level)
    logger.propagate = False  # don't also emit to the root logger

    formatter = logging.Formatter(LOG_FORMAT, DATE_FORMAT)

    # --- console sink ---
    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(formatter)
    logger.addHandler(console)

    # --- file sinks (best-effort: never let logging setup crash the app) ---
    try:
        os.makedirs(log_dir, exist_ok=True)

        full_handler = RotatingFileHandler(
            os.path.join(log_dir, FULL_LOG_NAME),
            maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8")
        full_handler.setLevel(level)
        full_handler.setFormatter(formatter)
        logger.addHandler(full_handler)

        error_handler = RotatingFileHandler(
            os.path.join(log_dir, ERROR_LOG_NAME),
            maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8")
        error_handler.setLevel(logging.WARNING)
        error_handler.setFormatter(formatter)
        logger.addHandler(error_handler)
    except OSError as e:  # e.g. read-only fs — fall back to console-only
        logger.warning("could not create log files in %s (%s); console-only logging",
                       log_dir, e)

    _configured = True


def get_logger(name: str) -> logging.Logger:
    """Convenience: return a child logger of `eve_mm`."""
    if not name.startswith("eve_mm"):
        name = f"eve_mm.{name}"
    return logging.getLogger(name)