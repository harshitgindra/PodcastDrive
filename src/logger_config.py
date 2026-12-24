"""Centralized logging configuration for playlist-downloader.

Call ``setup_logging()`` once at application startup (as orchestrator.py and
reset.py do).  AWS Lambda already ships logs to CloudWatch, so the
rotating file handler is only attached when running locally.

Set ``LOG_FORMAT=json`` (env var) to emit structured JSON log lines instead of
the default human-readable text format.  JSON lines include ``timestamp``,
``level``, ``logger``, ``message``, plus any extra fields passed via
``logging.LoggerAdapter`` or the ``extra=`` kwarg.
"""

import json
import logging
import os
from datetime import UTC, datetime
from logging.handlers import TimedRotatingFileHandler

import settings

# Detect Lambda environment — file logging is skipped there.
_IS_LAMBDA = bool(settings.get("AWS_LAMBDA_FUNCTION_NAME"))

LOG_FORMAT = "[%(asctime)s] [%(levelname)-5s] [%(name)s] [%(runner)s] %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class _RunnerFilter(logging.Filter):
    """Inject RUNNER env var into every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.runner = settings.get("RUNNER", default="-")
        return True


class _JsonFormatter(logging.Formatter):
    """Emit each log record as a single-line JSON object.

    Standard fields emitted:
        timestamp  – ISO-8601 UTC string
        level      – log level name (INFO, ERROR, …)
        logger     – logger name
        message    – formatted log message

    Any keys passed via ``extra=`` are merged into the top-level JSON object,
    making it easy to add structured context (e.g. ``podcast_id``, ``video_id``).
    """

    _RESERVED = frozenset(
        {
            "args",
            "created",
            "exc_info",
            "exc_text",
            "filename",
            "funcName",
            "levelname",
            "levelno",
            "lineno",
            "message",
            "module",
            "msecs",
            "msg",
            "name",
            "pathname",
            "process",
            "processName",
            "relativeCreated",
            "stack_info",
            "thread",
            "threadName",
        }
    )

    def format(self, record: logging.LogRecord) -> str:
        record.message = record.getMessage()
        doc: dict = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.message,
            **{k: v for k, v in record.__dict__.items() if k not in self._RESERVED and not k.startswith("_")},
        }

        if record.exc_info:
            doc["exc_info"] = self.formatException(record.exc_info)

        return json.dumps(doc, default=str)


def setup_logging(
    log_dir: str = "./logs",
    log_level: str = "INFO",
    retention_days: int = 30,
) -> None:
    """Configure the root logger with a console handler and (locally) a
    rotating daily file handler.

    Args:
        log_dir:        Directory where log files are written.  Created
                        automatically if it does not exist.  Ignored on Lambda.
        log_level:      Logging level string, e.g. ``"INFO"`` or ``"DEBUG"``.
                        Can also be set via the ``LOG_LEVEL`` env var.
        retention_days: How many daily log files to keep before rotating them
                        away.  Can also be set via the ``LOG_RETENTION_DAYS``
                        env var.

    Environment variables:
        LOG_FORMAT: Set to ``"json"`` to emit structured JSON log lines.
                    Defaults to human-readable text.
    """
    # Allow env-var overrides so cron / launchd jobs can tune without code changes.
    log_level = settings.get("LOG_LEVEL", default=log_level).upper()
    retention_days = settings.get("LOG_RETENTION_DAYS", default=retention_days)
    log_dir = os.path.expanduser(settings.get("LOG_DIR", default=log_dir))
    use_json = settings.get("LOG_FORMAT").lower() == "json"

    numeric_level = getattr(logging, log_level, logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)

    # Avoid adding duplicate handlers if setup_logging() is called more than once.
    if root_logger.handlers:
        return

    _runner_filter = _RunnerFilter()

    formatter: logging.Formatter
    if use_json:
        formatter = _JsonFormatter()
    else:
        formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=DATE_FORMAT)

    # --- Console handler (always active) ---
    console_handler = logging.StreamHandler()
    console_handler.setLevel(numeric_level)
    console_handler.setFormatter(formatter)
    console_handler.addFilter(_runner_filter)
    root_logger.addHandler(console_handler)

    # --- Rotating file handler (local runs only) ---
    if not _IS_LAMBDA:
        os.makedirs(log_dir, exist_ok=True)
        log_file = os.path.join(log_dir, "playlist_downloader.log")

        file_handler = TimedRotatingFileHandler(
            filename=log_file,
            when="midnight",  # rotate at midnight
            interval=1,  # every 1 day
            backupCount=retention_days,
            encoding="utf-8",
            utc=False,
        )
        # Rotated files get a date suffix: playlist_downloader.log.YYYY-MM-DD
        file_handler.suffix = "%Y-%m-%d"
        file_handler.setLevel(numeric_level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(_runner_filter)
        root_logger.addHandler(file_handler)

        run_dir = settings.get("RUN_DIR")
        if run_dir and os.path.isdir(run_dir):
            run_handler = logging.FileHandler(os.path.join(run_dir, "run.log"), encoding="utf-8")
            run_handler.setLevel(numeric_level)
            run_handler.setFormatter(formatter)
            run_handler.addFilter(_runner_filter)
            root_logger.addHandler(run_handler)

        logging.getLogger(__name__).info(
            "File logging enabled → %s (rotating daily, keeping %d days, format=%s)",
            log_file,
            retention_days,
            "json" if use_json else "text",
        )
