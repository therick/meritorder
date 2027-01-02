"""Log lines: plain text, or a JSON object a line with MERITORDER_LOG_FORMAT=json, for a log system to read."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime

from .trail import request_id


class JsonLines(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"), "level": record.levelname,
               "logger": record.name, "message": record.getMessage()}
        if rid := request_id():
            out["request_id"] = rid
        out.update(getattr(record, "fields", None) or {})
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


class Text(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        fields = getattr(record, "fields", None)
        return f"{line} {json.dumps({k: v for k, v in fields.items() if v not in (None, {}, [])}, default=str)}" if fields else line


def setup(level: str = "INFO") -> None:
    json_lines = os.environ.get("MERITORDER_LOG_FORMAT", "").strip().lower() == "json"
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLines() if json_lines else Text("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=level, handlers=[handler])


def uvicorn_options() -> dict:
    """What ``uvicorn.run`` needs so its lines are JSON too (each worker process sets its own logging up)."""
    if os.environ.get("MERITORDER_LOG_FORMAT", "").strip().lower() != "json":
        return {}
    lines = {"handlers": ["json"], "level": "INFO", "propagate": False}
    return {"log_config": {"version": 1, "disable_existing_loggers": False, "formatters": {"json": {"()": "meritorder.logs.JsonLines"}},
                           "handlers": {"json": {"class": "logging.StreamHandler", "formatter": "json"}},
                           "loggers": {"uvicorn": lines, "uvicorn.access": lines}}}
