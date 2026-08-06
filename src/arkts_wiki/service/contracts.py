"""检索响应契约（SRS 附录 F / SEA-014）。

契约是**版本化对象**：字段缺失或语义变更视为破坏性变更，必须提升
:data:`CONTRACT_VERSION` 并写入发布清单。

SEA-014 的硬性要求是「文档搜索、场景检索、组件/规范检索和 AI 工具调用
MUST 使用同一契约，不得为 AI 单独维护不同字段集」。因此本模块是**唯一**
的契约定义处，四个入口共用 :class:`SearchResponse`，不存在按入口裁剪的变体。

未知值一律显式置 ``None`` 而不是省略字段：省略会让调用方无法区分
「该维度不适用」与「该维度忘了填」，而这正是契约要消除的歧义。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

__all__ = [
    "CONTRACT_VERSION",
    "ENTRY_DOCUMENT",
    "ENTRY_SCENARIO",
    "ENTRY_REFERENCE",
    "ENTRY_AI_TOOL",
    "ENTRY_POINTS",
    "Locator",
    "Timestamps",
    "SearchHit",
    "SearchResponse",
]

CONTRACT_VERSION = "search-contract-1.0.0"

# 四个入口（SEA-002 / SEA-014 / AC-SEA-11）。
ENTRY_DOCUMENT = "document_search"
ENTRY_SCENARIO = "scenario_search"
ENTRY_REFERENCE = "reference_search"
ENTRY_AI_TOOL = "ai_tool"

ENTRY_POINTS = (ENTRY_DOCUMENT, ENTRY_SCENARIO, ENTRY_REFERENCE, ENTRY_AI_TOOL)


@dataclass(frozen=True, slots=True)
class Locator:
    """精确定位（SEA-007）。三种定位方式按来源形态择一或并存。"""

    page: int | None = None
    printed_page: int | None = None
    line_start: int | None = None
    line_end: int | None = None
    anchor: str | None = None

    def is_resolvable(self) -> bool:
        return any(
            value is not None
            for value in (self.page, self.printed_page, self.line_start, self.anchor)
        )


@dataclass(frozen=True, slots=True)
class Timestamps:
    upstream_modified_at: str | None = None
    fetched_at: str | None = None
    indexed_at: str | None = None
    manual_edited_at: str | None = None
    last_checked_at: str | None = None


@dataclass(frozen=True, slots=True)
class SearchHit:
    # --- 稳定标识：跨入口必须一致 ---
    document_id: str | None
    revision_id: str | None
    chunk_id: str | None
    symbol_id: str | None = None

    # --- 展示 ---
    title: str | None = None
    section_path: str | None = None
    snippet: str | None = None
    highlights: tuple[str, ...] = ()
    locator: Locator = field(default_factory=Locator)

    # --- 来源定位（SEA-007：需定位到仓库、文件路径及章节/页码/代码行）---
    repo_path: str | None = None
    file_path: str | None = None

    # --- 符号类结果的展示事实（REF-003）---
    symbol_name: str | None = None
    symbol_kind: str | None = None
    signature: str | None = None
    runtime_flavor: str | None = None

    # --- 排序与解释 ---
    score: float = 0.0
    rerank_score: float | None = None
    recall_channel: tuple[str, ...] = ()
    match_reason: str | None = None

    # --- 治理与适用范围 ---
    authority_level: str | None = None
    lifecycle_state: str | None = None
    license_status: str | None = None
    platforms: tuple[str, ...] | None = None
    api_level_range: str | None = None
    arkts_version: str | None = None
    sdk_version: str | None = None
    corpus_dialect: str | None = None
    version_status: str | None = None
    version_evidence: str | None = None

    # --- 文档属性 ---
    doc_type: str | None = None
    language: str | None = None
    translation_of: str | None = None
    dedup_cluster_id: str | None = None
    is_primary: bool | None = None

    # --- 来源可追溯（I4） ---
    snapshot_url: str = ""
    upstream_url: str | None = None
    upstream_url_status: str | None = None
    source_commit: str | None = None
    source_commit_committed_at: str | None = None
    timestamps: Timestamps = field(default_factory=Timestamps)

    # --- 符号类结果必填（DAT-018） ---
    extraction_mode: str | None = None
    symbol_confidence: float | None = None

    def is_traceable(self) -> bool:
        """来源可追溯：内部快照链接 + 明确定位（SEA-007 / I4）。"""
        return bool(self.snapshot_url) and self.locator.is_resolvable()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SearchResponse:
    contract_version: str
    query_id: str
    entry: str
    query: str
    knowledge_snapshot_id: str | None
    index_release_id: str | None
    threshold_version: str
    retrieval_profile_version: str
    total_candidates: int
    returned: int
    results: tuple[SearchHit, ...]
    # SEA-009：低于阈值的内容不得混入主结果，只能置于独立区域。
    exploratory: tuple[SearchHit, ...] = ()
    # SCN-003：场景检索必填，预期但未召回的证据类型。
    missing_evidence_types: tuple[str, ...] = ()
    # §3.4：命中范围涉及已登记来源缺口时的用户可见提示。
    gap_notices: tuple[str, ...] = ()
    # AIA-019：预算截断标记。
    truncated: bool = False
    truncation_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
