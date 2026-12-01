"""Centralized logging configuration."""

import logging
import re
import sys
from pathlib import Path

_WEBHOOK_PATH = re.compile(r"(https://hooks\.slack\.com/services/)[^\s\"']+")


class WebhookUrlFilter(logging.Filter):
    """Redact the path of a Slack incoming-webhook URL from a log record.

    An incoming webhook's URL path is its credential, and httpx logs every
    request's full URL at INFO (``HTTP Request: POST <url> "HTTP/1.1 200 OK"``),
    so without this every webhook post writes the secret to stdout and the log
    file. The record is rendered, redacted, and its ``args`` cleared, so every
    handler and integration downstream sees only the redacted text. Records
    without a webhook URL pass through untouched.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _WEBHOOK_PATH.sub(r"\1[redacted]", message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


def setup_logging(
    level: str = "INFO",
    log_file: Path | None = None,
    format_string: str | None = None,
) -> None:
    """Configure application-wide logging.

    Args:
        level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
        log_file: Optional path to log file. If provided, logs to both file and console
        format_string: Custom log format string. Uses default if not provided
    """
    if format_string is None:
        format_string = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    # Create handlers
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]

    if log_file:
        # Ensure log directory exists
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file))

    # Configure root logger
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format=format_string,
        handlers=handlers,
        force=True,  # Override any existing configuration
    )

    # A logger-level filter: basicConfig(force=True) replaces the root handlers
    # but leaves this in place, so it is added at most once across calls.
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, WebhookUrlFilter) for f in httpx_logger.filters):
        httpx_logger.addFilter(WebhookUrlFilter())

    logger = logging.getLogger(__name__)
    logger.info(f"Logging configured at {level} level")
    if log_file:
        logger.info(f"Logging to file: {log_file}")


def get_logger(name: str) -> logging.Logger:
    """Get a logger instance for a module.

    Args:
        name: Logger name (typically __name__)

    Returns:
        logging.Logger: Logger instance
    """
    return logging.getLogger(name)
