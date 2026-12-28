"""Structured JSON logging helpers with request correlation ID propagation."""

from contextvars import ContextVar, Token
from datetime import datetime, timezone
import json
import logging
from typing import Any

_REQUEST_ID_CTX: ContextVar[str] = ContextVar("request_id", default="-")


def get_request_id() -> str:
    """Return the active correlation ID for the current request or background task."""
    return _REQUEST_ID_CTX.get()


def set_request_id(request_id: str) -> Token[str]:
    """Bind a correlation ID into the current context."""
    return _REQUEST_ID_CTX.set(request_id or "-")


def reset_request_id(token: Token[str]) -> None:
    """Restore the previous correlation ID context token."""
    _REQUEST_ID_CTX.reset(token)


def log_event(
    logger: logging.Logger,
    event: str,
    level: int = logging.INFO,
    **fields: Any,
) -> None:
    """Emit a single-line structured JSON log record tagged with request_id."""
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": event,
        "request_id": get_request_id(),
        **fields,
    }
    logger.log(level, json.dumps(payload, default=str))
