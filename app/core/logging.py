"""Logging configuration: human-readable locally, JSON lines in production."""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from app.config import settings

request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)

_RESERVED_ATTRS = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", (), None)).keys() | {"message", "asctime", "request_id"}
)


class RequestIdFilter(logging.Filter):
    """Attach the current request ID to every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_ctx.get() or "-"
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line; ``extra=`` fields are included as top-level keys."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        for key, value in vars(record).items():
            if key not in _RESERVED_ATTRS and key not in payload:
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging() -> None:
    """Configure the root logger. Safe to call more than once."""
    fmt = logging.Formatter("%(asctime)s %(levelname)-8s [%(request_id)s] %(name)s: %(message)s")
    json_fmt = JsonFormatter()

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.addFilter(RequestIdFilter())
    stdout_handler.setFormatter(json_fmt if settings.LOG_JSON else fmt)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(stdout_handler)

    # In development, also write to a file so OTP codes can be read by test scripts.
    if not settings.is_production:
        import pathlib
        log_file = pathlib.Path(__file__).resolve().parent.parent.parent / "dev.log"
        file_handler = logging.FileHandler(str(log_file), encoding="utf-8", mode="a")
        file_handler.addFilter(RequestIdFilter())
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)

    root.setLevel(settings.LOG_LEVEL)
    # Route uvicorn's loggers through our handler so everything shares one format.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("sqlalchemy.engine").setLevel(logging.INFO if settings.DB_ECHO else logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
