"""检索响应契约 `search-contract-2.1.0`（SRS 附录 F / SEA-014 / SEA-017）。

契约是**版本化对象**：字段缺失或语义变更视为破坏性变更，必须提升
:data:`CONTRACT_VERSION` 并写入发布清单。

相对 1.0.0 的破坏性变更（对应 ADR-008 的职责收口）：

* 删除场景专用的 ``missing_evidence_types`` 与 ``ENTRY_SCENARIO``；
* 删除响应里的 ``entry``/``query`` 回显——调用方身份只作为内部诊断写入
  ``search_queries.entry_type``，不属于对外契约；
* 含义混杂的 ``truncated`` 拆为 ``requested_limit``/``has_more``（正常 Top-K）
  与 ``service_truncated``（服务限制导致不完整）；
* 命中增加 ``result_kind`` 与条件必填规则，``recall_channel`` 改为非空数组
  ``recall_channels``，``arkts_version`` 更名为事实字段原名 ``arkts_language_version``。

未知值一律显式置 ``None`` 而不是省略字段：省略会让调用方无法区分
「该维度不适用」与「该维度忘了填」，而这正是契约要消除的歧义。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from ..values import Locator, Timestamps

__all__ = [
    "CALLERS",
    "CALLER_AI_TOOL",
    "CALLER_DOCUMENT_SEARCH",
    "CALLER_REFERENCE_VIEW",
    "CONTRACT_VERSION",
    "RESULT_KIND_CHUNK",
    "RESULT_KIND_SYMBOL",
    "SOURCE_KINDS",
    "VERSION_STATUSES",
    "DegradationNotice",
    "Locator",
    "SearchHit",
    "SearchResponse",
    "Timestamps",
]

CONTRACT_VERSION = "search-contract-2.1.0"

# 调用方身份是**诊断信息**，不是契约字段。SEA-014 要求四个调用方共用同一契约；
# 把调用方写进响应会立刻招来「按 entry 裁剪字段」的实现，而那正是被禁止的。
CALLER_DOCUMENT_SEARCH = "document_search"
CALLER_REFERENCE_VIEW = "reference_view"
CALLER_AI_TOOL = "ai_tool"
CALLERS = (CALLER_DOCUMENT_SEARCH, CALLER_REFERENCE_VIEW, CALLER_AI_TOOL)

RESULT_KIND_CHUNK = "chunk"
RESULT_KIND_SYMBOL = "symbol"

SOURCE_KINDS = (
    "git",
    "file_external",
    "manual_external",
    "manual_internal",
    "ai_draft",
)

VERSION_STATUSES = (
    "explicit",
    "explicit_unparsed",
    "source_inferred",
    "content_inferred",
    "unknown",
)


@dataclass(frozen=True, slots=True)
class DegradationNotice:
    """能力降级提示（附录 F）。

    不支持的能力必须显式拒绝或留下可审计的降级标记；静默忽略会让调用方
    以为过滤已生效——这比直接报错危险得多。
    """

    requested_capability: str
    impact: str
    applied_capability: str | None = None
    code: str = "search_capability_degraded"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SearchHit:
    # --- 命中类型与稳定标识：跨调用方必须一致 ---
    result_kind: str
    document_id: str | None
    revision_id: str | None
    chunk_id: str | None
    # 同一文档在本次请求同一响应区域内已观测的切片数：results 统计已通过
    # 相关性阈值的切片，exploratory 统计低于阈值的切片。文档结果必填；
    # 符号结果不按文档折叠，因此必须为 null。
    document_match_count: int | None
    symbol_id: str | None = None

    # --- 展示 ---
    title: str | None = None
    section_path: str | None = None
    snippet: str | None = None
    highlights: tuple[str, ...] = ()
    locator: Locator = field(default_factory=Locator)

    # --- 来源定位（SEA-007）---
    source_id: str | None = None
    source_kind: str | None = None
    repo_path: str | None = None
    file_path: str | None = None
    manual_revision: str | None = None

    # --- 符号类结果的展示事实（REF-003）---
    symbol_name: str | None = None
    symbol_kind: str | None = None
    signature: str | None = None
    runtime_flavor: str | None = None

    # --- 排序与解释 ---
    score: float = 0.0
    rerank_score: float | None = None
    recall_channels: tuple[str, ...] = ()
    match_reason: str | None = None

    # --- 治理与适用范围 ---
    authority_level: str | None = None
    lifecycle_state: str | None = None
    license_status: str | None = None
    platforms: tuple[str, ...] | None = None
    api_level_range: str | None = None
    arkts_language_version: str | None = None
    sdk_version: str | None = None
    corpus_dialect: str | None = None
    version_status: str | None = None
    version_evidence: str | None = None
    arkts_language_version_evidence: str | None = None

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

    def __post_init__(self) -> None:
        if self.result_kind == RESULT_KIND_CHUNK:
            self._require_chunk()
        elif self.result_kind == RESULT_KIND_SYMBOL:
            self._require_symbol()
        else:
            raise ValueError(
                f"result_kind 仅允许 chunk/symbol，收到 {self.result_kind!r}"
            )
        if not self.recall_channels:
            raise ValueError("recall_channels[] 必须非空（附录 F）")
        if self.source_kind is not None and self.source_kind not in SOURCE_KINDS:
            raise ValueError(f"未知 source_kind {self.source_kind!r}")

    def _require_chunk(self) -> None:
        missing = [
            name
            for name in ("document_id", "revision_id", "chunk_id")
            if getattr(self, name) is None
        ]
        if missing:
            raise ValueError(f"chunk 命中缺少必填标识 {missing}（附录 F）")
        if (
            isinstance(self.document_match_count, bool)
            or not isinstance(self.document_match_count, int)
            or self.document_match_count < 1
        ):
            raise ValueError("chunk 命中的 document_match_count 必须是大于等于 1 的整数")
        present = [
            name
            for name in ("symbol_id", "symbol_name", "symbol_kind", "signature",
                         "runtime_flavor")
            if getattr(self, name) is not None
        ]
        if present:
            raise ValueError(
                f"chunk 命中的符号字段必须为 null，收到 {present}；"
                "混填会让调用方把文档片段当成符号定义"
            )

    def _require_symbol(self) -> None:
        if self.symbol_id is None:
            raise ValueError("symbol 命中必须给出 symbol_id（附录 F）")
        if not self.symbol_name or not self.symbol_kind:
            raise ValueError("symbol 命中的 symbol_name/symbol_kind 必须非空")
        if (self.document_id is None) != (self.revision_id is None):
            raise ValueError("symbol 命中的 document_id/revision_id 必须同现同缺")
        if self.extraction_mode is None or self.symbol_confidence is None:
            raise ValueError(
                "符号类结果必须给出 extraction_mode 与 symbol_confidence（DAT-018）"
            )
        if self.document_match_count is not None:
            raise ValueError("symbol 命中的 document_match_count 必须为 null")

    def is_traceable(self) -> bool:
        """来源可追溯：内部快照链接 + 明确定位（SEA-007 / I4）。"""
        return bool(self.snapshot_url) and self.locator.is_resolvable()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SearchResponse:
    contract_version: str
    query_id: str
    capabilities_version: str
    knowledge_snapshot_id: str | None
    index_release_id: str | None
    threshold_version: str
    requested_limit: int
    returned: int
    results: tuple[SearchHit, ...]
    observed_candidates: int
    eligible_observed: int
    total_candidates: int | None
    total_candidates_relation: str
    has_more: bool | None
    # SEA-009：低于阈值的内容不得混入主结果，只能置于独立区域。
    # 不计入 returned/eligible_observed/has_more——那三项只描述主结果。
    exploratory: tuple[SearchHit, ...] = ()
    # §3.4：命中范围涉及已登记来源缺口时的用户可见提示。
    gap_notices: tuple[str, ...] = ()
    degradation_notices: tuple[DegradationNotice, ...] = ()
    service_truncated: bool = False
    service_truncation_reason: str | None = None

    def __post_init__(self) -> None:
        if self.returned != len(self.results):
            raise ValueError(
                f"returned 必须等于 results 长度：{self.returned} != {len(self.results)}"
            )
        if self.returned > self.requested_limit:
            raise ValueError("returned 不得超过 requested_limit")
        if not (self.returned <= self.eligible_observed <= self.observed_candidates):
            raise ValueError(
                "必须满足 returned <= eligible_observed <= observed_candidates；"
                f"收到 {self.returned}/{self.eligible_observed}/{self.observed_candidates}"
            )
        if self.total_candidates_relation == "unknown":
            if self.total_candidates is not None:
                raise ValueError("relation=unknown 时 total_candidates 必须为 null")
        elif self.total_candidates is None:
            raise ValueError("relation=eq/gte 时必须给出 total_candidates")
        if not self.service_truncated:
            if self.service_truncation_reason is not None:
                raise ValueError("未截断时 service_truncation_reason 必须为 null")
            if self.has_more is None:
                raise ValueError(
                    "service_truncated=false 时 has_more 必须是精确布尔值（附录 F）"
                )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
