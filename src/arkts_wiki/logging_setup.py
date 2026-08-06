"""结构化日志（ARCHITECTURE.md §4.5）。

要求：日志为 JSONL，便于机器聚合；**不得包含敏感正文**（NFR-OBS-003）。
本模块在写出前对已知敏感模式做脱敏，并对超长字段截断。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any

from .safety import SecretScanner

__all__ = ["configure", "get_logger", "StageLogger"]

_MAX_FIELD_CHARS = 512
_CONFIGURED = False


def _sanitize(value: Any) -> Any:
    if isinstance(value, str):
        redacted, _ = SecretScanner.redact(value)
        if len(redacted) > _MAX_FIELD_CHARS:
            return redacted[:_MAX_FIELD_CHARS] + "…"
        return redacted
    if isinstance(value, dict):
        return {k: _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value][:50]
    return value


class _JsonlFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).astimezone().isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(_sanitize(extra))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)[:2000]
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def configure(*, level: str = "INFO", log_file: str | None = None, console: bool = True) -> None:
    """初始化根日志。重复调用是幂等的。"""
    global _CONFIGURED
    if _CONFIGURED:
        return
    root = logging.getLogger("arkts_wiki")
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False
    formatter = _JsonlFormatter()

    if console:
        handler = logging.StreamHandler(stream=sys.stderr)
        handler.setFormatter(formatter)
        root.addHandler(handler)

    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    configure()
    return logging.getLogger(f"arkts_wiki.{name}")


class StageLogger:
    """为单个处理阶段绑定固定上下文字段，避免每次调用重复传参。"""

    __slots__ = ("_logger", "_context")

    def __init__(self, stage: str, **context: Any) -> None:
        self._logger = get_logger(stage)
        self._context = {"stage": stage, **context}

    def bind(self, **context: Any) -> "StageLogger":
        merged = {**self._context, **context}
        stage = merged.pop("stage")
        return StageLogger(stage, **merged)

    def _emit(self, level: int, event: str, **fields: Any) -> None:
        self._logger.log(level, event, extra={"fields": {**self._context, **fields}})

    def debug(self, event: str, **fields: Any) -> None:
        self._emit(logging.DEBUG, event, **fields)

    def info(self, event: str, **fields: Any) -> None:
        self._emit(logging.INFO, event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        self._emit(logging.WARNING, event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self._emit(logging.ERROR, event, **fields)
