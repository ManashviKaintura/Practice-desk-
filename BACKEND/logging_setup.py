"""Structured (JSON) logging. Only safe identifiers are logged: never passwords, keys or document text."""
import json
import logging
import sys
import time
from contextvars import ContextVar

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
SAFE_KEYS = {"job_id", "document_id", "firm_id", "client_id", "stage", "duration_ms", "status", "attempt",
             "path", "method", "http_status", "cache", "error_type"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)), "level": record.levelname,
                "msg": record.getMessage(), "request_id": request_id_var.get()}
        for k in SAFE_KEYS:
            if hasattr(record, k):
                data[k] = getattr(record, k)
        return json.dumps(data)


def setup_logging() -> None:
    root = logging.getLogger()
    if any(getattr(h, "_pd", False) for h in root.handlers):
        return
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(JsonFormatter())
    h._pd = True  # type: ignore[attr-defined]
    root.handlers = [h]
    root.setLevel(logging.INFO)
    logging.getLogger("uvicorn.access").disabled = True


def get_logger(name: str = "pd") -> logging.Logger:
    return logging.getLogger(name)
