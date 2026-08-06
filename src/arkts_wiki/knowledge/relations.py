"""跨快照的符号引用对账（ARCHITECTURE.md §3.2.3）。

ArkTS 的使用点不携带类型信息：源码里的 `Text()` 既可能是 SDK 组件，
也可能是同工程自定义组件，还可能只是个普通函数。摄取层（L2）只能判定
"同快照内是否有同名组件定义"，其余一律产出 ``file_uses_symbol_candidate``。

本模块在知识层（L3）完成剩下的判定：把候选与**全库符号索引**对账。
放在这里而不是 L2，是因为对账需要跨快照的全局视图；若在 L2 读取其他快照的
产物，解析结果就不再由本快照内容唯一决定，重跑顺序会改变结果（违反 DAT-011）。

置信度口径必须诚实：名称匹配**不是**类型解析，同名不等于同物，
因此升格后的关系置信度为 0.7 而非 1.0，检索与展示据此降权。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from ..identity import relation_id
from ..logging_setup import StageLogger
from ..metrics import metrics

__all__ = [
    "RESOLUTION_VERSION",
    "SDK_MATCH_CONFIDENCE",
    "SymbolIndex",
    "ResolutionReport",
    "resolve_symbol_candidates",
]

RESOLUTION_VERSION = "symbol-resolution-1.0.0"

# 名称匹配属于推断而非事实；置信度必须低于显式引用（1.0）
SDK_MATCH_CONFIDENCE = 0.7

CANDIDATE_KIND = "file_uses_symbol_candidate"
RESOLVED_KIND = "file_uses_sdk_symbol"

_SYMBOL_PREFIX = "symbol:"


class SymbolIndex:
    """可用于对账的符号名集合。

    只收录**权威声明来源**的符号：用工程代码里的符号去解析工程代码的引用，
    会把示例之间的偶然同名当成 API 引用，制造大量假关系。
    """

    __slots__ = ("_names", "_authority_levels")

    def __init__(self, names: Iterable[str], authority_levels: Sequence[str] = ("A",)) -> None:
        self._names = frozenset(names)
        self._authority_levels = tuple(authority_levels)

    def __contains__(self, name: str) -> bool:
        return name in self._names

    def __len__(self) -> int:
        return len(self._names)

    @property
    def authority_levels(self) -> tuple[str, ...]:
        return self._authority_levels

    @classmethod
    def from_records(
        cls,
        symbols: Iterable[dict],
        *,
        extraction_modes: Sequence[str] = ("declaration",),
        authority_levels: Sequence[str] = ("A",),
    ) -> "SymbolIndex":
        allowed_modes = frozenset(extraction_modes)
        allowed_authority = frozenset(authority_levels)
        names = {
            record["name"]
            for record in symbols
            if record.get("name")
            and record.get("extraction_mode") in allowed_modes
            and (record.get("authority_level") in allowed_authority)
        }
        return cls(names, authority_levels)

    @classmethod
    def from_store(cls, store, *, authority_levels: Sequence[str] = ("A",)) -> "SymbolIndex":
        placeholders = ",".join("?" * len(authority_levels))
        rows = store.fetch(
            "SELECT DISTINCT name FROM symbols WHERE extraction_mode='declaration' "
            f"AND authority_level IN ({placeholders})",
            tuple(authority_levels),
        )
        return cls((row[0] for row in rows if row[0]), authority_levels)


@dataclass
class ResolutionReport:
    resolution_version: str = RESOLUTION_VERSION
    candidates: int = 0
    resolved: int = 0
    unresolved: int = 0
    index_size: int = 0
    unresolved_top: list[tuple[str, int]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "resolution_version": self.resolution_version,
            "candidates": self.candidates,
            "resolved": self.resolved,
            "unresolved": self.unresolved,
            "index_size": self.index_size,
            "unresolved_top": [{"name": name, "occurrences": n} for name, n in self.unresolved_top],
        }


def resolve_symbol_candidates(
    relations: Sequence[dict],
    index: SymbolIndex,
    *,
    keep_unresolved: bool = True,
) -> tuple[list[dict], ResolutionReport]:
    """把候选关系对账为已解析或未解析。

    返回的关系列表中，候选被替换为对账结果；其他种类的关系原样保留。

    ``keep_unresolved`` 默认为真：未命中的引用是真实存在的代码事实，
    只是本轮无法归属。丢弃它们会让"哪些 API 用得多但没有文档"这类问题
    永远看不见，也违反 DAT-010 的不静默丢弃要求。
    """
    log = StageLogger("knowledge.relations")
    output: list[dict] = []
    report = ResolutionReport(index_size=len(index))
    unresolved_counter: Counter[str] = Counter()

    for relation in relations:
        if relation.get("kind") != CANDIDATE_KIND:
            output.append(relation)
            continue

        report.candidates += 1
        name = _symbol_name(relation["target"])
        if name in index:
            output.append(_promote(relation, name))
            report.resolved += 1
            continue

        report.unresolved += 1
        unresolved_counter[name] += int(relation.get("occurrences") or 1)
        if keep_unresolved:
            output.append(_mark_unresolved(relation))

    report.unresolved_top = unresolved_counter.most_common(20)
    metrics.increment("knowledge.symbol_candidates", report.candidates)
    metrics.increment("knowledge.symbol_resolved", report.resolved)
    metrics.set_gauge("knowledge.symbol_index_size", len(index))
    log.info(
        "symbol_candidates_resolved",
        candidates=report.candidates,
        resolved=report.resolved,
        unresolved=report.unresolved,
        index_size=len(index),
    )
    return output, report


def _symbol_name(target: str) -> str:
    return target[len(_SYMBOL_PREFIX) :] if target.startswith(_SYMBOL_PREFIX) else target


def _promote(relation: dict, name: str) -> dict:
    occurrences = relation.get("occurrences")
    promoted = dict(relation)
    promoted.update(
        {
            "kind": RESOLVED_KIND,
            "relation_id": relation_id(RESOLVED_KIND, relation["source"], relation["target"]),
            "confidence": SDK_MATCH_CONFIDENCE,
            "resolution": "resolved",
            "evidence": (
                f"名称与 SDK 声明符号一致，出现 {occurrences} 次；未做类型解析，属推断关系"
                if occurrences is not None
                else "名称与 SDK 声明符号一致；未做类型解析，属推断关系"
            ),
            "resolution_version": RESOLUTION_VERSION,
        }
    )
    return promoted


def _mark_unresolved(relation: dict) -> dict:
    marked = dict(relation)
    marked.update(
        {
            "resolution": "unresolved",
            "resolution_version": RESOLUTION_VERSION,
            "evidence": relation.get("evidence", "") + "；未在权威声明中找到同名符号",
        }
    )
    return marked
