"""检索后端接口（ARCHITECTURE.md §8）。

L5 服务层只依赖本模块的抽象。后端从 SQLite FTS5 切换到 OpenSearch 时，
``service/`` 下的代码不得需要修改——这是 §8「后端切换不得改动 L2/L3/L5 代码」
约束的可执行形式。

**后端不得自行拼装附录 F 契约字段**。契约的唯一装配点在 L5：
若每个后端各自产出契约对象，新增一个后端就多一份契约实现，
SEA-014 要求的「四入口同一契约」会在无人察觉的情况下分叉。
因此后端只返回 :class:`Candidate`（原始字段 + 通道 + 分数），由服务层统一映射。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, fields
from typing import Any, Mapping

__all__ = [
    "BACKEND_CONTRACT_VERSION",
    "RECALL_KEYWORD",
    "RECALL_SYMBOL",
    "RECALL_VECTOR",
    "Candidate",
    "SearchFilters",
    "SearchBackend",
]

BACKEND_CONTRACT_VERSION = "search-backend-1.0.0"

# 召回通道（SEA-014：recall_channel 取值域）
RECALL_KEYWORD = "keyword"
RECALL_SYMBOL = "symbol"
RECALL_VECTOR = "vector"


@dataclass(frozen=True, slots=True)
class Candidate:
    """后端返回的单条候选。

    :param key: 后端内的稳定标识（``chunk_id`` 或 ``symbol_id``）。
    :param channel: 召回通道，取 ``RECALL_*`` 之一。
    :param score: 后端原始分数，语义由后端定义（FTS5 的 bm25 越小越相关）。
    :param fields: 后端原始字段，服务层负责映射到附录 F。
    """

    key: str
    channel: str
    score: float
    fields: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class SearchFilters:
    """SEA-004 过滤条件。值为 ``None`` 表示该维度不过滤。

    仅登记知识层确实存在的字段。SEA-004 提到的「平台」与「SDK」
    目前未从语料中抽取，因此不在此提供伪过滤入口——
    提供一个永远筛不掉任何东西的过滤器，比明确不支持更有害。
    """

    language: str | None = None
    authority_level: str | None = None
    doc_type: str | None = None
    lifecycle_state: str | None = None
    corpus_dialect: str | None = None
    # LIC-002 授权闸门：命中的 license_status 必须在白名单内。
    # 未登记决策（NULL）不属于任何白名单，因此天然被拒绝——
    # 这正是所需的默认拒绝，不得写成“NULL 视为通过”。
    license_statuses: tuple[str, ...] | None = None

    def is_empty(self) -> bool:
        return all(getattr(self, item.name) is None for item in fields(self))

    def as_dict(self) -> dict[str, str]:
        """标量等值过滤项。``license_statuses`` 为集合语义，不在此列。"""
        return {
            item.name: getattr(self, item.name)
            for item in fields(self)
            if item.name != "license_statuses" and getattr(self, item.name) is not None
        }


class SearchBackend(ABC):
    """检索后端。实现方负责召回与打分，不负责契约装配。"""

    backend_id: str = "abstract"

    @abstractmethod
    def keyword_search(
        self, query: str, limit: int, filters: SearchFilters
    ) -> list[Candidate]:
        """关键词全文召回（SEA-001）。"""

    @abstractmethod
    def symbol_search(
        self, query: str, limit: int, filters: SearchFilters
    ) -> list[Candidate]:
        """ArkTS 符号召回；精确匹配优先于前缀匹配（REF-002）。"""

    @abstractmethod
    def release_info(self) -> Mapping[str, Any]:
        """返回 ``index_release_id`` 与 ``knowledge_snapshot_id`` 等发布标识。"""

    def close(self) -> None:
        return None

    def __enter__(self) -> "SearchBackend":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
