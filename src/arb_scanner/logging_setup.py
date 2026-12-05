"""Logging configuration.

Fixes the original ``setupLoggers`` problems:

* the ``logs/`` directory is created if missing (it used to crash a fresh clone);
* file handlers are created only when installed, and previous handlers are closed
  before being replaced, so repeated calls neither duplicate output nor leak
  file handles (``hasHandlers()`` also looked at ancestor loggers);
* every record passes through a redaction filter so webhook URLs, tokens and
  ``key=value`` secrets never reach the log files.
"""

from __future__ import annotations

import logging
import re
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT_LOGGER = "arb_scanner"
FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_MARKER = "_arb_scanner_handler"
MASK = "***"

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Telegram bot tokens: 123456789:AA...
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"), MASK),
    # Slack / Discord webhook paths
    (re.compile(r"(hooks\.slack\.com/services/)[^\s\"']+"), rf"\1{MASK}"),
    (re.compile(r"(/api/webhooks/)[^\s\"']+"), rf"\1{MASK}"),
    # key=value or key: value style secrets
    (
        re.compile(r"(?i)\b(api[_-]?key|secret|token|password|passphrase|signature)(\s*[=:]\s*)[^\s&\"',]+"),
        rf"\1\2{MASK}",
    ),
]

_secrets: set[str] = set()
_secrets_lock = threading.Lock()


def register_secret(value: str | None) -> None:
    """Mask this exact value in all future log records (ignored if short or empty)."""
    if value and len(value) >= 6:
        with _secrets_lock:
            _secrets.add(value)


def redact(text: str) -> str:
    with _secrets_lock:
        known = sorted(_secrets, key=len, reverse=True)
    for secret in known:
        text = text.replace(secret, MASK)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        cleaned = redact(message)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        return True


def _install(logger: logging.Logger, handler: logging.Handler, level: int) -> None:
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(FORMAT))
    handler.addFilter(RedactingFilter())
    setattr(handler, _MARKER, True)
    logger.addHandler(handler)


def shutdown_logging() -> None:
    """Close and remove handlers installed by :func:`setup_logging`."""
    logger = logging.getLogger(ROOT_LOGGER)
    for handler in list(logger.handlers):
        if getattr(handler, _MARKER, False):
            logger.removeHandler(handler)
            handler.close()


def setup_logging(directory: str | Path = "logs", level: str = "INFO", console: bool = False) -> logging.Logger:
    """Configure the ``arb_scanner`` logger tree; safe to call repeatedly."""
    shutdown_logging()
    log_dir = Path(directory)
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(ROOT_LOGGER)
    logger.setLevel(level)
    logger.propagate = False
    _install(
        logger,
        RotatingFileHandler(log_dir / "info.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"),
        logging.getLevelName(level),
    )
    _install(
        logger,
        RotatingFileHandler(log_dir / "error.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"),
        logging.ERROR,
    )
    if console:
        _install(logger, logging.StreamHandler(sys.stderr), logging.getLevelName(level))
    return logger
