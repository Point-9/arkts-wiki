"""指标注册表（ARCHITECTURE.md §4.5，对应 NFR-OBS-001~004）。

M0/M1 早期以进程内注册表 + 快照落盘的方式满足可观测要求，
后续可在不改调用点的前提下替换为外部指标后端。

约束：指标只保存数值与低基数标签，**不得保存正文或查询原文**（NFR-OBS-003）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from bisect import bisect_left
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterator

__all__ = ["MetricsRegistry", "metrics", "timed"]

_MAX_LABEL_CARDINALITY = 200


def _key(name: str, labels: dict[str, str] | None) -> tuple:
    if not labels:
        return (name,)
    return (name, tuple(sorted((str(k), str(v)) for k, v in labels.items())))


@dataclass
class _Histogram:
    values: list[float] = field(default_factory=list)

    def observe(self, value: float) -> None:
        self.values.append(value)

    def snapshot(self) -> dict:
        if not self.values:
            return {"count": 0}
        ordered = sorted(self.values)
        total = len(ordered)

        def percentile(p: float) -> float:
            if total == 1:
                return ordered[0]
            index = min(total - 1, max(0, int(round(p * (total - 1)))))
            return ordered[index]

        return {
            "count": total,
            "sum": round(sum(ordered), 4),
            "min": ordered[0],
            "p50": percentile(0.50),
            "p95": percentile(0.95),
            "p99": percentile(0.99),
            "max": ordered[-1],
        }


class MetricsRegistry:
    """线程安全的进程内指标注册表。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple, float] = {}
        self._gauges: dict[tuple, float] = {}
        self._histograms: dict[tuple, _Histogram] = {}
        self._dropped_high_cardinality = 0

    def _guard(self, store: dict, key: tuple) -> bool:
        if key in store:
            return True
        if len(store) >= _MAX_LABEL_CARDINALITY:
            self._dropped_high_cardinality += 1
            return False
        return True

    def increment(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = _key(name, labels)
        with self._lock:
            if not self._guard(self._counters, key):
                return
            self._counters[key] = self._counters.get(key, 0.0) + value

    def set_gauge(self, name: str, value: float, **labels: str) -> None:
        key = _key(name, labels)
        with self._lock:
            if not self._guard(self._gauges, key):
                return
            self._gauges[key] = value

    def observe(self, name: str, value: float, **labels: str) -> None:
        key = _key(name, labels)
        with self._lock:
            if not self._guard(self._histograms, key):
                return
            self._histograms.setdefault(key, _Histogram()).observe(value)

    @staticmethod
    def _render(key: tuple) -> dict:
        if len(key) == 1:
            return {"name": key[0], "labels": {}}
        return {"name": key[0], "labels": dict(key[1])}

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                "counters": [{**self._render(k), "value": v} for k, v in sorted(self._counters.items(), key=str)],
                "gauges": [{**self._render(k), "value": v} for k, v in sorted(self._gauges.items(), key=str)],
                "histograms": [
                    {**self._render(k), **h.snapshot()} for k, h in sorted(self._histograms.items(), key=str)
                ],
                "dropped_high_cardinality": self._dropped_high_cardinality,
            }

    def write(self, path: str) -> str:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(self.snapshot(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        return path

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._histograms.clear()
            self._dropped_high_cardinality = 0


metrics = MetricsRegistry()


@contextmanager
def timed(name: str, registry: MetricsRegistry | None = None, **labels: str) -> Iterator[None]:
    """记录一段代码的耗时（秒）到直方图。"""
    target = registry or metrics
    started = time.perf_counter()
    try:
        yield
    finally:
        target.observe(name, round(time.perf_counter() - started, 6), **labels)
