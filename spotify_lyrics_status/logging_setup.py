from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, cast

from .config import sanitize_message


class SecretSanitizingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = sanitize_message(record.msg)
        if record.args:
            record.args = cast(Any, _sanitize_log_value(record.args))
        return True


def _sanitize_log_value(value: object) -> object:
    if isinstance(value, str):
        return sanitize_message(value)
    if isinstance(value, dict):
        return {key: _sanitize_log_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(_sanitize_log_value(item) for item in value)
    if isinstance(value, list):
        return [_sanitize_log_value(item) for item in value]
    return value


def initialize_logging(directory: Path, *, verbose_lyrics: bool = False) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "spotify_discord.log"
    handler = RotatingFileHandler(
        path,
        maxBytes=1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    handler.addFilter(SecretSanitizingFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose_lyrics else logging.INFO)
    root.handlers.clear()
    root.addHandler(handler)
    return path
