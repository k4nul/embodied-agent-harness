"""Structured logging with conservative secret redaction."""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping, MutableMapping
from typing import Any, cast

import structlog

SENSITIVE_KEYS = {
    "authorization",
    "api_key",
    "openai_api_key",
    "confirmation_token",
    "token",
    "raw_audio",
}


def _redact_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {
            str(key): "[REDACTED]" if str(key).lower() in SENSITIVE_KEYS else _redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    return value


def redact_sensitive(
    _logger: object, _method_name: str, event_dict: MutableMapping[str, Any]
) -> Mapping[str, Any]:
    """Structlog processor that removes secret-bearing fields recursively."""

    return {
        key: "[REDACTED]" if key.lower() in SENSITIVE_KEYS else _redact_value(value)
        for key, value in event_dict.items()
    }


def configure_logging(level: str = "INFO", json_logging: bool = True) -> None:
    """Configure standard logging and structlog for the process."""

    renderer: structlog.types.Processor
    if json_logging:
        renderer = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="timestamp"),
        redact_sensitive,
        renderer,
    ]
    logging.basicConfig(format="%(message)s", stream=sys.stderr, level=level)
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, level)),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a named structured logger."""

    return cast(structlog.stdlib.BoundLogger, structlog.get_logger(name))
