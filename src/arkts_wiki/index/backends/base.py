"""检索后端接口 `search-backend-2.0.0`（ARCHITECTURE.md §8）。

L5 服务层只依赖本模块的抽象。后端从 SQLite FTS5 切换到 OpenSearch 时，
``service/`` 下的代码不得需要修改——这是 §8「后端切换不得改动 L2/L3/L5 代码」
约束的可执行形式。

相对 v1 的三处冻结变更：

1. **候选是强类型投影**。v1 用无类型 ``fields`` 映射传原始行，等于让每个后端
   自行解释字段名；新增后端时缺字段只会表现为响应里多出一个 ``None``。
   v2 用 :class:`ChunkCandidate` / :class:`SymbolCandidate` 固定形状，缺字段直接构造失败。
2. **单一 `search()` 入口 + 分页游标**。v1 的 ``keyword_search``/``symbol_search`` 把
   通道写进方法名，加一个通道就要改 L5；且没有续取能力，
   附录 F 要求的「证明存在第 K+1 条」无从实现。
3. **能力自述**。调用方只能请求 :meth:`SearchBackend.capabilities` 声明的通道与操作符
   （SEA-017）；不支持的能力必须显式失败，不得静默忽略。

**后端仍不得自行拼装附录 F 契约字段**：契约的唯一装配点在 L5。
若每个后端各自产出契约对象，SEA-014 要求的「四入口同一契约」会在无人察觉时分叉。
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from ...values import Locator, Timestamps

__all__ = [
    "BACKEND_CONTRACT_VERSION",
    "RECALL_KEYWORD",
    "RECALL_SYMBOL",
    "RECALL_VECTOR",
    "RECALL_CHANNELS",
    "EXECUTION_PER_CHANNEL",
    "EXECUTION_NATIVE_HYBRID",
    "EXECUTION_MODES",
    "SCORE_LOWER_IS_BETTER",
    "SCORE_HIGHER_IS_BETTER",
    "RESULT_KIND_CHUNK",
    "RESULT_KIND_SYMBOL",
    "RESULT_KINDS",
    "OP_IN",
    "OP_ANY_OF",
    "OP_RANGE",
    "OPERATORS",
    "UNKNOWN_EXCLUDE_BY_DEFAULT",
    "UNKNOWN_ALWAYS_INCLUDED",
    "RELATION_EQ",
    "RELATION_GTE",
    "RELATION_UNKNOWN",
    "TOTAL_RELATIONS",
    "TRUNCATION_REASONS",
    "FilterExpression",
    "BackendFilterCapability",
    "BackendCapabilities",
    "CandidateRequest",
    "ChannelScore",
    "CandidateBase",
    "ChunkCandidate",
    "SymbolCandidate",
    "CandidatePage",
    "TermStatistics",
    "SearchBackend",
]

BACKEND_CONTRACT_VERSION = "search-backend-2.1.0"

# 召回通道（附录 F：recall_channels[] 取值域）
RECALL_KEYWORD = "keyword"
RECALL_SYMBOL = "symbol"
RECALL_VECTOR = "vector"
RECALL_CHANNELS = (RECALL_KEYWORD, RECALL_SYMBOL, RECALL_VECTOR)

EXECUTION_PER_CHANNEL = "per_channel"
EXECUTION_NATIVE_HYBRID = "native_hybrid"
EXECUTION_MODES = (EXECUTION_PER_CHANNEL, EXECUTION_NATIVE_HYBRID)

# 分数语义由后端声明。FTS5 的 bm25 越小越相关，向量相似度越大越相关；
# 不声明就无法跨通道比较，也无法判断重排是否把顺序弄反了。
SCORE_LOWER_IS_BETTER = "lower_is_better"
SCORE_HIGHER_IS_BETTER = "higher_is_better"

RESULT_KIND_CHUNK = "chunk"
RESULT_KIND_SYMBOL = "symbol"
RESULT_KINDS = (RESULT_KIND_CHUNK, RESULT_KIND_SYMBOL)

OP_IN = "in"
OP_ANY_OF = "any_of"
OP_RANGE = "range"
OPERATORS = (OP_IN, OP_ANY_OF, OP_RANGE)

# §9.2：严格版本过滤默认排除无法映射到目标版本的值，显式包含时必须警告。
UNKNOWN_EXCLUDE_BY_DEFAULT = "exclude_by_default_warn_on_include"
# 该维度不存在「未知」语义时使用。
UNKNOWN_ALWAYS_INCLUDED = "always_included"

RELATION_EQ = "eq"
RELATION_GTE = "gte"
RELATION_UNKNOWN = "unknown"
TOTAL_RELATIONS = (RELATION_EQ, RELATION_GTE, RELATION_UNKNOWN)

# 附录 F：只有服务限制导致候选获取/响应不完整时才允许置真。
TRUNCATION_REASONS = (
    "backend_hard_limit",
    "timeout",
    "partial_channel_failure",
    "response_size_guard",
)


@dataclass(frozen=True, slots=True)
class FilterExpression:
    """单条过滤条件（SEA-004）。

    ``include_unknown`` 是用户的显式选择，不是实现细节：默认排除
    ``explicit_unparsed``/``unknown``，显式包含时服务层必须产出警告。
    """

    field: str
    operator: str
    values: tuple[Any, ...] = ()
    lower: Any = None
    upper: Any = None
    include_unknown: bool = False

    def __post_init__(self) -> None:
        if self.operator not in OPERATORS:
            raise ValueError(f"未知过滤操作符 {self.operator!r}；可选 {list(OPERATORS)}")
        if self.operator == OP_RANGE:
            if self.lower is None and self.upper is None:
                raise ValueError(f"{self.field} 的区间过滤至少需要一个端点")
        elif not self.values:
            raise ValueError(f"{self.field} 的 {self.operator} 过滤必须给出取值")

    def key(self) -> str:
        """用于游标绑定与查询指纹的稳定表示。"""
        return json.dumps(
            [self.field, self.operator, list(self.values), self.lower, self.upper,
             self.include_unknown],
            ensure_ascii=False,
            sort_keys=True,
        )


@dataclass(frozen=True, slots=True)
class BackendFilterCapability:
    field: str
    operators: tuple[str, ...]
    unknown_policy: str


@dataclass(frozen=True, slots=True)
class BackendCapabilities:
    backend_contract_version: str
    backend_id: str
    supported_channels: tuple[str, ...]
    filters: tuple[BackendFilterCapability, ...]
    max_limit: int
    score_semantics_by_channel: Mapping[str, str]
    native_fusion_profiles: tuple[str, ...] = ()

    def filter_for(self, field_name: str) -> BackendFilterCapability | None:
        return next((item for item in self.filters if item.field == field_name), None)

    def supports(self, expression: "FilterExpression") -> bool:
        capability = self.filter_for(expression.field)
        return capability is not None and expression.operator in capability.operators


@dataclass(frozen=True, slots=True)
class CandidateRequest:
    index_release_id: str
    query: str
    channels: tuple[str, ...]
    limit: int
    exact_anchors: tuple[str, ...] = ()
    filters: tuple[FilterExpression, ...] = ()
    required_terms: tuple[str, ...] = ()
    """候选必须包含的词项（查询中区分度最高的那个）。

    把这条必要条件下推到召回，而不是留给服务层过滤：服务层过滤掉的候选
    仍然占用翻页预算，语料外查询会翻满 8 页、一条都留不下，还因为无法证明
    已耗尽而只能返回 ``has_more=null``。不支持该谓词的通道（如 ANN 向量检索）
    可以忽略它，服务层仍会在判定时把关。
    """
    execution_mode: str = EXECUTION_PER_CHANNEL
    cursor: str | None = None

    def __post_init__(self) -> None:
        if not self.channels:
            raise ValueError("候选请求必须至少指定一个召回通道")
        unknown = [item for item in self.channels if item not in RECALL_CHANNELS]
        if unknown:
            raise ValueError(f"未知召回通道 {unknown}；可选 {list(RECALL_CHANNELS)}")
        if self.execution_mode not in EXECUTION_MODES:
            raise ValueError(f"未知执行模式 {self.execution_mode!r}")
        if self.limit <= 0:
            raise ValueError("候选请求的 limit 必须为正数")

    def binding_parts(self) -> tuple[str, ...]:
        """游标绑定项：跨发布或跨查询复用游标会返回错位的页。"""
        return (
            self.index_release_id,
            self.query,
            ",".join(self.channels),
            self.execution_mode,
            "|".join(sorted(item.key() for item in self.filters)),
            "|".join(self.required_terms),
        )

    def with_cursor(self, cursor: str | None) -> "CandidateRequest":
        return replace(self, cursor=cursor)


@dataclass(frozen=True, slots=True)
class ChannelScore:
    channel: str
    raw_score: float
    score_semantics: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CandidateBase:
    """候选事实的冻结投影。字段集与 ARCHITECTURE §8 一致。"""

    result_kind: str
    primary_id: str
    recall_channels: tuple[str, ...]
    channel_scores: tuple[ChannelScore, ...]
    native_fusion_score: float | None = None
    native_fusion_profile: str | None = None

    title: str | None = None
    section_path: str | None = None
    snippet: str | None = None
    highlights: tuple[str, ...] = ()
    locator: Locator = field(default_factory=Locator)

    source_id: str | None = None
    source_kind: str | None = None
    repo_path: str | None = None
    file_path: str | None = None
    manual_revision: str | None = None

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

    doc_type: str | None = None
    language: str | None = None
    translation_of: str | None = None

    dedup_cluster_id: str | None = None
    is_primary: bool | None = None
    snapshot_url: str = ""

    upstream_url: str | None = None
    upstream_url_status: str | None = None
    source_commit: str | None = None
    source_commit_committed_at: str | None = None
    timestamps: Timestamps = field(default_factory=Timestamps)

    # SEA-016 要求相关阈值在与索引一致的字段上计算，因此候选必须携带该字段原文。
    # 它是服务层内部输入，不进入附录 F 响应。
    match_text: str | None = None

    def __post_init__(self) -> None:
        if not self.recall_channels:
            raise ValueError("recall_channels[] 必须非空：候选总是由某条通道召回的")
        unknown = [item for item in self.recall_channels if item not in RECALL_CHANNELS]
        if unknown:
            raise ValueError(f"未知召回通道 {unknown}")
        if not self.channel_scores:
            raise ValueError("channel_scores[] 必须非空，否则无法解释排序")
        scored = {item.channel for item in self.channel_scores}
        if scored != set(self.recall_channels):
            raise ValueError(
                f"channel_scores 与 recall_channels 不一致: {sorted(scored)} vs "
                f"{sorted(set(self.recall_channels))}"
            )
        if self.native_fusion_score is not None and not self.native_fusion_profile:
            raise ValueError(
                "原生混合分数必须同时给出版本化 native_fusion_profile，"
                "否则融合分会被当成某条通道的原始分（ARCHITECTURE §8）"
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class ChunkCandidate(CandidateBase):
    document_id: str
    revision_id: str
    chunk_id: str
    result_kind: str = RESULT_KIND_CHUNK
    primary_id: str = ""

    def __post_init__(self) -> None:
        if self.result_kind != RESULT_KIND_CHUNK:
            raise ValueError("ChunkCandidate 的 result_kind 必须为 chunk")
        missing = [
            name
            for name in ("document_id", "revision_id", "chunk_id")
            if not getattr(self, name)
        ]
        if missing:
            raise ValueError(
                f"切片候选缺少必填标识 {missing}；缺字段必须在后端边界就失败，"
                "拖到契约装配才报错会让问题看起来像是服务层缺陷"
            )
        object.__setattr__(self, "primary_id", self.chunk_id)
        super().__post_init__()


@dataclass(frozen=True, slots=True, kw_only=True)
class SymbolCandidate(CandidateBase):
    symbol_id: str
    symbol_name: str
    symbol_kind: str
    extraction_mode: str
    symbol_confidence: float
    signature: str | None = None
    runtime_flavor: str | None = None
    chunk_id: str | None = None
    document_id: str | None = None
    revision_id: str | None = None
    result_kind: str = RESULT_KIND_SYMBOL
    primary_id: str = ""

    def __post_init__(self) -> None:
        if self.result_kind != RESULT_KIND_SYMBOL:
            raise ValueError("SymbolCandidate 的 result_kind 必须为 symbol")
        if not self.symbol_id or not self.symbol_name or not self.symbol_kind:
            raise ValueError("符号候选的 symbol_id/symbol_name/symbol_kind 必须非空")
        if (self.document_id is None) != (self.revision_id is None):
            raise ValueError(
                "符号命中的 document_id/revision_id 必须同现同缺：只有一个时"
                "调用方无法判断该符号是否真的关联到已发布文档（附录 F）"
            )
        object.__setattr__(self, "primary_id", self.symbol_id)
        super().__post_init__()


@dataclass(frozen=True, slots=True)
class CandidatePage:
    candidates: tuple[CandidateBase, ...]
    observed_candidates: int
    total_candidates: int | None = None
    total_candidates_relation: str = RELATION_UNKNOWN
    backend_has_more: bool | None = None
    next_cursor: str | None = None
    service_truncated: bool = False
    service_truncation_reason: str | None = None

    def __post_init__(self) -> None:
        if self.observed_candidates != len(self.candidates):
            raise ValueError(
                f"observed_candidates 必须等于本页候选数：{self.observed_candidates}"
                f" != {len(self.candidates)}"
            )
        if self.total_candidates_relation not in TOTAL_RELATIONS:
            raise ValueError(f"未知总数精度 {self.total_candidates_relation!r}")
        if self.total_candidates_relation == RELATION_UNKNOWN:
            if self.total_candidates is not None:
                raise ValueError("relation=unknown 时总数必须为 null，不得给出估计值")
        elif self.total_candidates is None:
            raise ValueError("relation=eq/gte 时必须给出总数")
        if self.backend_has_more is True and not self.next_cursor:
            raise ValueError("backend_has_more=true 时必须给出 next_cursor，否则无法续取")
        if self.backend_has_more is False and self.next_cursor:
            raise ValueError("backend_has_more=false 表示候选已耗尽，不得同时给出游标")
        if self.service_truncated:
            if self.service_truncation_reason not in TRUNCATION_REASONS:
                raise ValueError(
                    f"截断原因仅允许 {list(TRUNCATION_REASONS)}，收到 "
                    f"{self.service_truncation_reason!r}"
                )
        elif self.service_truncation_reason is not None:
            raise ValueError("未截断时 service_truncation_reason 必须为 null")


@dataclass(frozen=True, slots=True)
class TermStatistics:
    """判定相关性所需的语料统计。

    ``total_documents`` 是本发布的可检索文档数，``document_frequency`` 是
    查询词项各自出现的文档数。缺失的词项一律按 0 处理——0 意味着「语料里
    根本没有这个词」，这是判断查询是否超出语料范围最直接的证据。
    """

    total_documents: int
    document_frequency: Mapping[str, int]

    def __post_init__(self) -> None:
        if self.total_documents < 0:
            raise ValueError("total_documents 不得为负")
        for term, frequency in self.document_frequency.items():
            if frequency < 0:
                raise ValueError(f"文档频率不得为负: {term}={frequency}")
            if frequency > self.total_documents:
                raise ValueError(
                    f"文档频率不得超过文档总数: {term}={frequency} > {self.total_documents}"
                )

    def frequency(self, term: str) -> int:
        return self.document_frequency.get(term, 0)


class SearchBackend(ABC):
    """检索后端。实现方负责召回与打分，不负责契约装配。"""

    backend_id: str = "abstract"

    @abstractmethod
    def capabilities(self) -> BackendCapabilities:
        """自述可用通道、过滤操作符与上限（SEA-017）。"""

    @abstractmethod
    def search(self, request: CandidateRequest) -> CandidatePage:
        """执行一页召回。"""

    @abstractmethod
    def release_info(self) -> Mapping[str, Any]:
        """返回 ``index_release_id`` 与 ``knowledge_snapshot_id`` 等发布标识。"""

    def term_statistics(
        self, index_release_id: str, terms: Sequence[str]
    ) -> TermStatistics | None:
        """返回给定词项在本发布中的文档频率；不支持时返回 ``None``。

        相关性判定需要知道查询词的**区分度**：若不区分，四个通用中文词的命中
        会盖过一个语料中根本不存在的关键词，把语料外查询判成有答案。
        默认返回 ``None``，让不具备统计能力的后端仍可实现本契约。
        """
        return None

    def close(self) -> None:
        return None

    def __enter__(self) -> "SearchBackend":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
