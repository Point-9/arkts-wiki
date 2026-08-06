"""失败项的统一表示、隔离与重试入口（ARCHITECTURE.md §4.4，对应 DAT-010）。

约定：单项失败不得中断批处理；失败必须落盘为 ``failures.jsonl``；
每个阶段提供从失败清单重试的入口。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Iterator

__all__ = ["PipelineError", "FailureCollector", "ConfigurationError", "ContractViolation"]


class ConfigurationError(RuntimeError):
    """配置缺失或非法。属于必须立即中止的错误，不进入失败清单。"""


class ContractViolation(RuntimeError):
    """层间契约被破坏。属于程序缺陷，必须立即中止而非降级处理。"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class PipelineError:
    """单个处理项的失败记录。

    ``retryable`` 表示重跑同一输入是否有可能成功：
      * 解析器缺陷、超时、资源不足 -> True
      * 输入本身不合法（如超出体积上限、非法路径） -> False
    """

    stage: str
    item_id: str
    reason: str
    retryable: bool = True
    evidence: dict = field(default_factory=dict)
    occurred_at: str = field(default_factory=_utcnow)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "PipelineError":
        return cls(
            stage=data["stage"],
            item_id=data["item_id"],
            reason=data["reason"],
            retryable=bool(data.get("retryable", True)),
            evidence=data.get("evidence") or {},
            occurred_at=data.get("occurred_at") or _utcnow(),
        )


class FailureCollector:
    """收集失败项并支持落盘与重试读取。"""

    __slots__ = ("stage", "_items")

    def __init__(self, stage: str) -> None:
        self.stage = stage
        self._items: list[PipelineError] = []

    def add(self, item_id: str, reason: str, *, retryable: bool = True, **evidence) -> PipelineError:
        error = PipelineError(
            stage=self.stage,
            item_id=item_id,
            reason=reason if len(reason) <= 2000 else reason[:2000] + "…",
            retryable=retryable,
            evidence=evidence,
        )
        self._items.append(error)
        return error

    def capture(self, item_id: str, exc: BaseException, *, retryable: bool = True, **evidence) -> PipelineError:
        return self.add(
            item_id,
            f"{type(exc).__name__}: {exc}",
            retryable=retryable,
            **evidence,
        )

    def extend(self, errors: Iterable[PipelineError]) -> None:
        self._items.extend(errors)

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[PipelineError]:
        return iter(self._items)

    @property
    def retryable_items(self) -> list[str]:
        return [error.item_id for error in self._items if error.retryable]

    def summary(self) -> dict:
        by_reason: dict[str, int] = {}
        for error in self._items:
            head = error.reason.split(":", 1)[0]
            by_reason[head] = by_reason.get(head, 0) + 1
        return {
            "stage": self.stage,
            "total": len(self._items),
            "retryable": len(self.retryable_items),
            "by_reason": dict(sorted(by_reason.items(), key=lambda kv: -kv[1])),
        }

    def write(self, path: str) -> str | None:
        if not self._items:
            return None
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            for error in self._items:
                handle.write(json.dumps(error.to_dict(), ensure_ascii=False, sort_keys=True))
                handle.write("\n")
        return path

    @staticmethod
    def read_retryable(path: str) -> list[str]:
        """从失败清单读取可重试项标识，供 ``--retry-from`` 使用。"""
        if not os.path.exists(path):
            return []
        items: list[str] = []
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                error = PipelineError.from_dict(json.loads(line))
                if error.retryable:
                    items.append(error.item_id)
        return items
