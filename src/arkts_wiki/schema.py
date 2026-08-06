"""记录 Schema 的加载与校验（ARCHITECTURE.md §4.1）。

``schemas/`` 是 Python 与 Node 共同的记录契约事实源。本模块提供加载、
批量校验与差异发现能力：除了报告不合法记录，还会统计「Schema 未覆盖的字段」，
用于在重构阶段把散落字段逐步收敛进契约。
"""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

from .errors import ConfigurationError

__all__ = ["SchemaRegistry", "ValidationReport", "DEFAULT_SCHEMA_DIR"]

DEFAULT_SCHEMA_DIR = "schemas"


@dataclass(slots=True)
class ValidationReport:
    schema_id: str
    total: int = 0
    valid: int = 0
    errors: list[dict] = field(default_factory=list)
    uncovered_fields: Counter = field(default_factory=Counter)

    @property
    def invalid(self) -> int:
        return self.total - self.valid

    @property
    def passed(self) -> bool:
        return self.invalid == 0

    def to_dict(self, *, max_errors: int = 20) -> dict:
        return {
            "schema_id": self.schema_id,
            "total": self.total,
            "valid": self.valid,
            "invalid": self.invalid,
            "passed": self.passed,
            "errors": self.errors[:max_errors],
            "uncovered_fields": dict(self.uncovered_fields.most_common(30)),
        }


class SchemaRegistry:
    """按名称加载 ``schemas/*.schema.json`` 并提供校验。"""

    __slots__ = ("_dir", "_cache", "_declared", "_validator_cls")

    def __init__(self, schema_dir: str = DEFAULT_SCHEMA_DIR) -> None:
        self._dir = os.path.abspath(schema_dir)
        if not os.path.isdir(self._dir):
            raise ConfigurationError(f"Schema 目录不存在: {self._dir}")
        self._cache: dict[str, dict] = {}
        self._declared: dict[str, frozenset[str]] = {}
        try:
            from jsonschema import Draft202012Validator
        except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确指引
            raise ConfigurationError("缺少 jsonschema 依赖，请先安装 dev 依赖") from exc
        self._validator_cls = Draft202012Validator

    def names(self) -> list[str]:
        return sorted(
            name.removesuffix(".schema.json")
            for name in os.listdir(self._dir)
            if name.endswith(".schema.json")
        )

    def load(self, name: str) -> dict:
        if name not in self._cache:
            path = os.path.join(self._dir, f"{name}.schema.json")
            if not os.path.exists(path):
                raise ConfigurationError(f"未找到 Schema: {path}")
            with open(path, encoding="utf-8") as handle:
                self._cache[name] = json.load(handle)
        return self._cache[name]

    def _declared_properties(self, name: str) -> frozenset[str]:
        if name not in self._declared:
            schema = self.load(name)
            self._declared[name] = frozenset(schema.get("properties", {}))
        return self._declared[name]

    def validate_records(
        self,
        name: str,
        records: Iterable[dict],
        *,
        max_errors: int = 200,
    ) -> ValidationReport:
        schema = self.load(name)
        validator = self._validator_cls(schema)
        declared = self._declared_properties(name)
        report = ValidationReport(schema_id=schema.get("$id", name))

        for index, record in enumerate(records):
            report.total += 1
            errors = sorted(validator.iter_errors(record), key=lambda e: list(e.path))
            if errors:
                if len(report.errors) < max_errors:
                    first = errors[0]
                    report.errors.append(
                        {
                            "index": index,
                            "path": "/".join(str(p) for p in first.path) or "<root>",
                            "message": first.message[:300],
                            "identifier": _identifier_of(record),
                        }
                    )
            else:
                report.valid += 1
            for key in record:
                if key not in declared:
                    report.uncovered_fields[key] += 1
        return report

    def validate_jsonl(self, name: str, path: str, **kwargs) -> ValidationReport:
        return self.validate_records(name, _iter_jsonl(path), **kwargs)


def _identifier_of(record: dict) -> str | None:
    for key in ("chunk_id", "symbol_id", "document_id", "relation_id", "path", "file_path"):
        value = record.get(key)
        if isinstance(value, str):
            return value
    return None


def _iter_jsonl(path: str) -> Iterator[dict]:
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)
