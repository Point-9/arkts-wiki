"""检索服务（L5）—— 附录 F `search-contract-2.1.0` 的唯一装配点。

SEA-002 把文档搜索、组件/规范视图与 AI 内部工具定义为**同一个通用检索服务的
不同调用方或查询模式**；SEA-014 要求它们共用同一响应契约，
并明令「不得为 AI 单独维护检索字段集」。

因此本模块所有公开方法都委派给同一个 :meth:`SearchService._execute`：
调用方之间只允许在**通道选择与过滤条件**上有差异，命中的装配、阈值判定、
去重折叠与可追溯性检查走完全相同的代码路径。这样 AC-SEA-11
「同一命中的 document_id/revision_id/chunk_id 一致」不是靠测试去发现偏差，
而是结构上无从偏离。

ADR-008 之后不再有独立场景检索路径：``scenario_search`` 与
``missing_evidence_types`` 已随契约 1.0.0 一起移除。调用方身份只作为诊断
写入 ``search_queries.entry_type``，不进入响应。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..analysis import TextAnalyzer, default_analyzer
from ..errors import ConfigurationError
from ..identity import hash_parts
from ..index.backends.base import (
    OP_IN,
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    RELATION_EQ,
    RELATION_GTE,
    RELATION_UNKNOWN,
    CandidateBase,
    CandidatePage,
    CandidateRequest,
    ChannelScore,
    ChunkCandidate,
    FilterExpression,
    SearchBackend,
    SymbolCandidate,
)
from .capabilities import SearchCapabilities
from .contracts import (
    CALLER_AI_TOOL,
    CALLER_DOCUMENT_SEARCH,
    CALLER_REFERENCE_VIEW,
    CONTRACT_VERSION,
    RESULT_KIND_CHUNK,
    RESULT_KIND_SYMBOL,
    DegradationNotice,
    SearchHit,
    SearchResponse,
)
from .fusion import FusionProfile, reciprocal_rank_fusion
from .relevance import RelevanceJudge, Verdict
from .rerank import DEFAULT_FEATURE_WEIGHTS, RERANK_PROFILE_VERSION, FeatureReranker
from .search_errors import UnsupportedSearchCapability

__all__ = ["LICENSE_STATUS_FIELD", "SearchRequest", "SearchService"]

LICENSE_STATUS_FIELD = "license_status"

# 服务侧翻页守卫。没有它，一个恰好没有第 K+1 条的查询会把整个语料翻完；
# 触发时按附录 F 记为 response_size_guard，并让 has_more 诚实地变成 null。
# 文档级折叠后，一个文档的许多切片可能连续占据候选页。8 页只够证明
# “第 K+1 个切片”，不足以证明“第 K+1 篇文档”；真实 scn-004 有 177 个候选，
# 前 80 个只折成 7 篇文档。预算扩大到 32 页后能读完该集合，同时仍保留
# response_size_guard，避免错误后端无界翻页。
_MAX_CANDIDATE_PAGES = 32

QueryLogSink = Callable[[Mapping[str, Any]], None]


@dataclass(frozen=True, slots=True)
class SearchRequest:
    """一次通用检索调用。

    ``caller`` 只用于诊断留痕（``search_queries.entry_type``）：
    它既不进入响应，也不允许影响装配——一旦允许，SEA-014 的
    「同一契约」就会退化成「按调用方裁剪的四份契约」。
    """

    query: str
    limit: int | None = None
    channels: tuple[str, ...] = (RECALL_KEYWORD,)
    filters: tuple[FilterExpression, ...] = ()
    exact_anchors: tuple[str, ...] = ()
    caller: str = CALLER_DOCUMENT_SEARCH


class SearchService:
    """附录 F 契约的唯一装配点。"""

    def __init__(
        self,
        backend: SearchBackend,
        retrieval_config: Mapping[str, Any],
        *,
        capabilities: SearchCapabilities,
        governance_config: Mapping[str, Any] | None = None,
        gap_notices: Sequence[str] = (),
        query_log: QueryLogSink | None = None,
        analyzer: TextAnalyzer | None = None,
    ) -> None:
        self._backend = backend
        self._config = retrieval_config
        self._gap_notices = tuple(gap_notices)
        self._query_log = query_log
        self._analyzer = analyzer or default_analyzer()
        try:
            self._profile_version = str(retrieval_config["retrieval_profile_version"])
            threshold = retrieval_config["relevance_threshold"]
            self._min_coverage = float(threshold["min_term_coverage"])
            self._coverage_field = str(threshold["computed_on"])
            self._require_discriminative = bool(
                threshold.get("require_discriminative_unit", True)
            )
            self._default_k = int(retrieval_config["default_result_count"])
            self._allowed_k = tuple(int(v) for v in retrieval_config["allowed_result_counts"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigurationError(f"检索配置不完整或格式错误: {exc}") from exc

        ranking = retrieval_config.get("ranking") or {}
        self._rank_enabled = bool(ranking.get("enabled"))
        order = ranking.get("authority_order") or ()
        self._authority_rank = {str(level): i for i, level in enumerate(order)}
        self._unknown_rank = int(ranking.get("unknown_authority_rank", 9))

        fusion = retrieval_config.get("fusion") or {}
        self._fusion = FusionProfile(
            version=str(fusion.get("fusion_profile_version", FusionProfile().version)),
            k=int(fusion.get("k", FusionProfile().k)),
        )
        rerank = retrieval_config.get("rerank") or {}
        self._reranker = (
            FeatureReranker(
                weights=rerank.get("weights") or DEFAULT_FEATURE_WEIGHTS,
                version=str(rerank.get("rerank_profile_version", RERANK_PROFILE_VERSION)),
            )
            if capabilities.rerank_enabled
            else None
        )
        if capabilities.rerank_enabled and not rerank:
            raise ConfigurationError(
                "能力声明 rerank_enabled=true，但检索配置里没有 rerank 档案。"
                "对外承诺重排却没有可冻结的 profile，附录 F 的 rerank_score 就无从解释"
            )

        gate = (governance_config or {}).get("license_gate") or {}
        self._license_gate_enabled = bool(gate.get("enabled"))
        self._license_allowed = tuple(gate.get("allowed_statuses") or ())
        if self._license_gate_enabled and not self._license_allowed:
            raise ConfigurationError(
                "授权闸门已开启但未声明允许的状态；"
                "空白名单会使检索恒为空集，应当显式配置而非隐式轻信（LIC-002）"
            )

        backend_capabilities = backend.capabilities()
        self._capabilities = capabilities
        self._channels = tuple(
            item
            for item in capabilities.supported_channels
            if item in backend_capabilities.supported_channels
        )
        if not self._channels:
            raise ConfigurationError(
                "冻结能力声明与当前后端没有共同的召回通道："
                f"声明 {list(capabilities.supported_channels)}，"
                f"后端 {list(backend_capabilities.supported_channels)}"
            )
        self._backend_capabilities = backend_capabilities

    # ------------------------------------------------------------------
    # 查询模式（SEA-002：调用方而非独立服务）
    # ------------------------------------------------------------------

    @property
    def capabilities(self) -> SearchCapabilities:
        """当前发布对外承诺的能力（SEA-017）。"""
        return replace(self._capabilities, supported_channels=self._channels)

    @property
    def retrieval_profiles(self) -> dict[str, Any]:
        """写入发布清单的融合与重排档案（P5 完成判据）。"""
        return {
            "retrieval_profile_version": self._profile_version,
            "fusion": self._fusion.to_dict(),
            "rerank": self._reranker.profile.to_dict() if self._reranker else None,
            "analyzer": dict(self._analyzer.profile),
        }

    @property
    def result_count_options(self) -> tuple[int, ...]:
        """SEA-003 允许的返回条数。调用方必须从中取值，不得自行指定。"""
        return self._allowed_k

    @property
    def default_result_count(self) -> int:
        return self._default_k

    def document_search(self, query: str, **kwargs: Any) -> SearchResponse:
        """文档搜索：关键词全文通道。"""
        return self.search(
            SearchRequest(
                query=query,
                channels=(RECALL_KEYWORD,),
                caller=CALLER_DOCUMENT_SEARCH,
                **_request_kwargs(kwargs, fixed_channels=True),
            )
        )

    def reference_search(self, query: str, **kwargs: Any) -> SearchResponse:
        """组件/规范视图：符号通道，精确匹配优先（REF-001 / REF-002）。"""
        return self.search(
            SearchRequest(
                query=query,
                channels=(RECALL_SYMBOL,),
                caller=CALLER_REFERENCE_VIEW,
                **_request_kwargs(kwargs, fixed_channels=True),
            )
        )

    def ai_search(self, query: str, **kwargs: Any) -> SearchResponse:
        """AI 内部工具调用：与其余调用方同契约、同执行路径（AIP-004）。"""
        kwargs.setdefault("channels", (RECALL_KEYWORD,))
        return self._execute(
            SearchRequest(query=query, caller=CALLER_AI_TOOL, **_request_kwargs(kwargs)),
            fold_documents=False,
        )

    # ------------------------------------------------------------------
    # 共用执行路径
    # ------------------------------------------------------------------

    def search(self, request: SearchRequest) -> SearchResponse:
        return self._execute(request)

    def _execute(
        self, request: SearchRequest, *, fold_documents: bool = True
    ) -> SearchResponse:
        limit = self._resolve_limit(request.limit)
        channels = self._resolve_channels(request.channels)
        degradations = self._check_filters(request.filters)
        filters = self._gated(request.filters)
        release = self._backend.release_info()
        release_id = str(release.get("index_release_id") or "")
        judge = self._judge(request.query, release_id)

        merged: dict[str, CandidateBase] = {}
        order: list[str] = []
        channel_ranks: dict[str, list[str]] = {}
        total: int | None = 0
        relation = RELATION_EQ
        truncated = False
        truncation_reason: str | None = None
        cursor: str | None = None
        exhausted = False

        for _ in range(_MAX_CANDIDATE_PAGES):
            page = self._backend.search(
                CandidateRequest(
                    index_release_id=release_id,
                    query=request.query,
                    channels=channels,
                    limit=limit,
                    exact_anchors=request.exact_anchors,
                    filters=filters,
                    required_terms=judge.required_terms,
                    cursor=cursor,
                )
            )
            total, relation = _combine_totals(total, relation, page)
            if page.service_truncated:
                truncated = True
                truncation_reason = page.service_truncation_reason
            for candidate in page.candidates:
                key = f"{candidate.result_kind}:{candidate.primary_id}"
                if key in merged:
                    merged[key] = _merge(merged[key], candidate)
                else:
                    merged[key] = candidate
                    order.append(key)
                # RRF 只看通道内名次，因此必须按后端返回顺序逐通道记账；
                # 用合并后的全局顺序去算等于把三条通道当成了一条。
                for channel in candidate.recall_channels:
                    ranks = channel_ranks.setdefault(channel, [])
                    if key not in ranks:
                        ranks.append(key)
            # 证明存在第 K+1 条可展示主结果即可停止（附录 F）。
            probe, _ = self._eligible(merged, order, request, channel_ranks, judge)
            if len(self._prepare_hits(probe, fold_documents=fold_documents)[0]) > limit:
                break
            if page.backend_has_more is False:
                exhausted = True
                break
            if page.backend_has_more is None:
                # 后端无法证明是否还有候选：不得据此宣称已耗尽。
                truncated = True
                truncation_reason = truncation_reason or "backend_hard_limit"
                break
            cursor = page.next_cursor
        else:
            truncated = True
            truncation_reason = "response_size_guard"

        primary, exploratory = self._eligible(
            merged, order, request, channel_ranks, judge
        )
        folded, eligible_count = self._prepare_hits(
            primary, fold_documents=fold_documents
        )
        folded_exploratory, _ = self._prepare_hits(
            exploratory, fold_documents=fold_documents
        )
        results = folded[:limit]
        has_more = self._has_more(
            len(folded), limit, truncated=truncated, exhausted=exhausted
        )

        response = SearchResponse(
            contract_version=CONTRACT_VERSION,
            query_id=self._query_id(
                request,
                channels,
                limit,
                filters,
                release_id,
                fold_documents=fold_documents,
            ),
            capabilities_version=self._capabilities.contract_version,
            knowledge_snapshot_id=release.get("knowledge_snapshot_id"),
            index_release_id=release.get("index_release_id"),
            threshold_version=self._profile_version,
            requested_limit=limit,
            returned=len(results),
            results=tuple(results),
            observed_candidates=len(merged),
            eligible_observed=eligible_count,
            total_candidates=total,
            total_candidates_relation=relation,
            has_more=has_more,
            exploratory=tuple(folded_exploratory[:limit]),
            gap_notices=self._gap_notices,
            degradation_notices=tuple(degradations),
            service_truncated=truncated,
            service_truncation_reason=truncation_reason,
        )
        self._log_query(request, response, channels, filters)
        return response

    # ------------------------------------------------------------------
    # 请求校验（SEA-003 / SEA-017）
    # ------------------------------------------------------------------

    def _resolve_limit(self, limit: int | None) -> int:
        if limit is None:
            return self._default_k
        if limit not in self._allowed_k:
            raise ConfigurationError(
                f"不允许的返回条数 {limit}；SEA-003 限定为 {list(self._allowed_k)}"
            )
        if limit > self._capabilities.max_limit:
            raise ConfigurationError(
                f"返回条数 {limit} 超过当前发布声明的 max_limit "
                f"{self._capabilities.max_limit}"
            )
        return limit

    def _resolve_channels(self, channels: Sequence[str]) -> tuple[str, ...]:
        if not channels:
            raise ConfigurationError("检索请求必须至少指定一条召回通道")
        unsupported = [item for item in channels if item not in self._channels]
        if unsupported:
            raise UnsupportedSearchCapability(
                [f"channel:{item}" for item in unsupported],
                f"当前发布未启用召回通道 {unsupported}；"
                f"可用通道 {list(self._channels)}（SEA-017）",
            )
        return tuple(channels)

    def _check_filters(
        self, filters: Sequence[FilterExpression]
    ) -> list[DegradationNotice]:
        """校验过滤能力，并对可安全降级的情形留下可审计标记。

        不支持的维度/操作符直接拒绝：静默忽略会让调用方以为过滤已生效。
        「显式包含未知值」是唯一可安全降级的情形——结果仍然正确，只是范围更宽，
        因此按附录 F 返回降级提示而不是错误。
        """
        unsupported: list[str] = []
        notices: list[DegradationNotice] = []
        for expression in filters:
            capability = self._capabilities.filter_for(expression.field)
            if capability is None or not capability.enabled:
                unsupported.append(f"filter:{expression.field}")
                continue
            if expression.operator not in capability.operators:
                unsupported.append(f"filter:{expression.field}:{expression.operator}")
                continue
            if not self._backend_capabilities.supports(expression):
                unsupported.append(f"filter:{expression.field}:{expression.operator}")
                continue
            if expression.include_unknown:
                notices.append(
                    DegradationNotice(
                        requested_capability=f"filter:{expression.field}:strict",
                        applied_capability=f"filter:{expression.field}:include_unknown",
                        impact=(
                            f"{expression.field} 过滤已按显式要求包含未知与无法解析的版本值，"
                            "这些结果不保证匹配所选范围（§9.2）"
                        ),
                    )
                )
        if unsupported:
            raise UnsupportedSearchCapability(
                unsupported,
                f"当前发布不支持所请求的过滤能力 {unsupported}；"
                "可用能力见 /v1/capabilities（SEA-017）",
            )
        return notices

    def _gated(self, filters: Sequence[FilterExpression]) -> tuple[FilterExpression, ...]:
        """施加授权闸门（LIC-002）。

        闸门**下推到后端**而不是召回后再筛：若在服务层过滤，未授权内容会先占掉
        召回名额，用户看到的结果变少却无从得知原因；而 ``observed_candidates``
        一旦把不可见内容计入，权限前计数就能被差值反推出来（附录 F 明令禁止）。
        """
        if not self._license_gate_enabled:
            return tuple(filters)
        if any(item.field == LICENSE_STATUS_FIELD for item in filters):
            return tuple(filters)
        return (
            *filters,
            FilterExpression(
                field=LICENSE_STATUS_FIELD, operator=OP_IN, values=self._license_allowed
            ),
        )

    def _query_id(
        self,
        request: SearchRequest,
        channels: Sequence[str],
        limit: int,
        filters: Sequence[FilterExpression],
        release_id: str,
        *,
        fold_documents: bool,
    ) -> str:
        """由调用参数与结果粒度确定性导出，**不含调用方身份**。

        确定性使评测回放与线上诊断能对同一次检索得到同一标识；
        随机 ID 会让「同一查询两次结果不同」无法与「两次是不同调用」区分开。
        排除调用方身份，但必须纳入文档/切片粒度：两种粒度会产生不同结果集，
        若共用标识，AI 草稿留存的 query_id 将无法准确回放当时证据。
        """
        return hash_parts(
            "query",
            CONTRACT_VERSION,
            release_id,
            ",".join(channels),
            str(limit),
            "document" if fold_documents else "chunk",
            "|".join(sorted(item.key() for item in filters)),
            "|".join(request.exact_anchors),
            request.query,
            length=24,
        )

    # ------------------------------------------------------------------
    # 阈值（SEA-009 / SEA-016）与去重折叠（SEA-008）
    # ------------------------------------------------------------------

    @classmethod
    def _prepare_hits(
        cls, primary: Sequence[SearchHit], *, fold_documents: bool
    ) -> tuple[list[SearchHit], int]:
        """按调用入口选择展示粒度，同时保持统一的命中契约。

        普通搜索按文档折叠，避免一个文档的多个切片占据多个结果位；AI 工具需要
        多个切片作为不同段落的证据，因此只执行原有的去重簇折叠。该选择是服务
        内部行为，不由 HTTP 请求或可伪造的 ``caller`` 字段控制。
        """
        if fold_documents:
            return cls._fold(primary)
        return cls._deduplicate_chunks(primary)

    def _judge(self, query: str, release_id: str) -> RelevanceJudge:
        """为本次查询构建相关性判定器（统计只取一次）。"""
        statistics = None
        if self._require_discriminative:
            statistics = self._backend.term_statistics(
                release_id, self._analyzer.units(query)
            )
        return RelevanceJudge(
            query,
            analyzer=self._analyzer,
            min_coverage=self._min_coverage,
            statistics=statistics,
            require_discriminative_unit=self._require_discriminative,
        )

    def _eligible(
        self,
        merged: Mapping[str, CandidateBase],
        order: Sequence[str],
        request: SearchRequest,
        channel_ranks: Mapping[str, Sequence[str]],
        judge: RelevanceJudge,
    ) -> tuple[list[SearchHit], list[SearchHit]]:
        """按相关性判定划分主结果与探索性结果，并对主结果融合、重排。

        判定使用与装配一并算出的**未舍入**覆盖率。绝不能从 ``match_reason``
        字符串反解析：该字段为展示而保留两位小数，0.5999 会被格式化成 "0.60"
        并因此越过 0.6 的阈值，造成阈值在无人察觉的情况下被放宽。
        """
        primary: list[tuple[str, SearchHit]] = []
        exploratory: list[SearchHit] = []
        for key in order:
            hit, verdict = self._to_hit(merged[key], judge)
            if verdict.eligible:
                primary.append((key, hit))
            else:
                exploratory.append(hit)
        return self._rank(primary, request, channel_ranks), exploratory

    def _fusion_scores(
        self, channel_ranks: Mapping[str, Sequence[str]]
    ) -> dict[str, float]:
        """归一化到 [0,1] 的 RRF 分数。

        除数取**理论上限**（通道数 / (k+1)）而不是本次结果集里的最大值：
        用集合内最大值归一会让同一条命中的分数随翻页而变化，
        重排结果也就不再可重现。
        """
        raw = reciprocal_rank_fusion(channel_ranks, k=self._fusion.k)
        ceiling = max(len(channel_ranks), 1) / (self._fusion.k + 1)
        return {key: min(value / ceiling, 1.0) for key, value in raw.items()}

    @staticmethod
    def _fold(primary: Sequence[SearchHit]) -> tuple[list[SearchHit], int]:
        """SEA-008：文档先按 ``document_id``、再按去重簇折叠。

        输入已按最终排名排序，因此每篇文档保留的必然是排名最高的切片。
        ``document_match_count`` 只统计获胜文档自己的已观测合格切片；跨文档的
        镜像簇成员不会混入这个数字。主结果与探索区分别调用本方法，所以计数也
        严格局限于各自区域。符号结果不按文档折叠，仍以 ``symbol_id`` 为稳定身份。
        """
        document_counts: dict[str, int] = {}
        for hit in primary:
            if hit.result_kind == RESULT_KIND_CHUNK and hit.document_id is not None:
                document_counts[hit.document_id] = document_counts.get(hit.document_id, 0) + 1

        seen_documents: set[str] = set()
        seen_clusters: set[str] = set()
        seen_symbols: set[str] = set()
        folded: list[SearchHit] = []
        for hit in primary:
            if hit.result_kind == RESULT_KIND_SYMBOL:
                symbol_id = hit.symbol_id or ""
                if symbol_id in seen_symbols:
                    continue
                seen_symbols.add(symbol_id)
                folded.append(hit)
                continue

            document_id = hit.document_id or ""
            if document_id in seen_documents:
                continue
            seen_documents.add(document_id)
            if hit.dedup_cluster_id and hit.dedup_cluster_id in seen_clusters:
                continue
            if hit.dedup_cluster_id:
                seen_clusters.add(hit.dedup_cluster_id)
            folded.append(
                replace(hit, document_match_count=document_counts[document_id])
            )
        return folded, len(folded)

    @staticmethod
    def _deduplicate_chunks(
        primary: Sequence[SearchHit],
    ) -> tuple[list[SearchHit], int]:
        """保留 AI 所需的切片粒度，仅按原有去重簇规则消除镜像命中。"""
        document_counts: dict[str, int] = {}
        for hit in primary:
            if hit.result_kind == RESULT_KIND_CHUNK and hit.document_id is not None:
                document_counts[hit.document_id] = document_counts.get(hit.document_id, 0) + 1

        seen: set[str] = set()
        selected: list[SearchHit] = []
        for hit in primary:
            cluster = hit.dedup_cluster_id or f"{hit.result_kind}:{_primary_id(hit)}"
            if cluster in seen:
                continue
            seen.add(cluster)
            if hit.result_kind == RESULT_KIND_CHUNK and hit.document_id is not None:
                hit = replace(
                    hit,
                    document_match_count=document_counts[hit.document_id],
                )
            selected.append(hit)
        return selected, len(selected)

    @staticmethod
    def _has_more(
        eligible: int, limit: int, *, truncated: bool, exhausted: bool
    ) -> bool | None:
        if eligible > limit:
            return True
        if truncated and not exhausted:
            # 结果可能不完整且未观测到第 K+1 条：附录 F 要求返回 null 而不是 false。
            return None
        return False

    # ------------------------------------------------------------------
    # 排序（SEA-010）
    # ------------------------------------------------------------------

    def _rank(
        self,
        pairs: Sequence[tuple[str, SearchHit]],
        request: SearchRequest,
        channel_ranks: Mapping[str, Sequence[str]],
    ) -> list[SearchHit]:
        """先按来源权威等级分档，档内按重排分排序。

        SEA-010 要求当前正式官方资料默认高于旧版本、候选、实现证据和社区资料。
        纯 BM25 排序不含任何权威项：摄入候选与实现证据来源后，
        C 档文档立刻压过官方文档（证据见 config/retrieval.json 的 ranking.evidence）。

        **权威分档是硬约束，不是重排器的一个特征**。做成特征意味着某次权重调整
        就能让候选资料压过官方资料，而 SEA-010 不允许这种可能性存在；
        重排只在档内决定次序。

        重排未启用时档内保持召回顺序，且 ``rerank_score`` 必须留空——
        用档位序号冒充重排分会让 P5 的真实重排无从区分（附录 F）。
        """
        if not pairs:
            return []
        fusion = self._fusion_scores(channel_ranks)
        anchors = self._rerank_anchors(request)
        scores: dict[str, float | None] = {}
        scored: list[tuple[int, float, int]] = []
        for position, (key, hit) in enumerate(pairs):
            band = self._rank_of(hit) if self._rank_enabled else 0
            score = (
                self._reranker.score(
                    hit, fusion_score=fusion.get(key, 0.0), anchors=anchors
                )
                if self._reranker is not None
                else None
            )
            scores[key] = score
            scored.append((band, -(score if score is not None else 0.0), position))
        scored.sort()
        ordered: list[SearchHit] = []
        for _, _, position in scored:
            key, hit = pairs[position]
            score = scores[key]
            reason = hit.match_reason
            if self._rank_enabled:
                reason = f"{reason}; authority={hit.authority_level or '未知'}"
            if score is not None:
                reason = f"{reason}; rerank={score:.3f}"
            ordered.append(replace(hit, rerank_score=score, match_reason=reason))
        return ordered

    def _rerank_anchors(self, request: SearchRequest) -> tuple[str, ...]:
        """重排使用的精确锚点。

        调用方未显式给出锚点时，整条查询本身就是锚点：``Column`` 这种单词查询
        的意图显然是找同名符号，而不是找一篇提到 Column 的文档（REF-002）。
        """
        if request.exact_anchors:
            return tuple(request.exact_anchors)
        return (request.query.strip(),) if request.query.strip() else ()

    def _rank_of(self, hit: SearchHit) -> int:
        return self._authority_rank.get(hit.authority_level or "", self._unknown_rank)

    # ------------------------------------------------------------------
    # 契约装配
    # ------------------------------------------------------------------

    def _to_hit(
        self, candidate: CandidateBase, judge: RelevanceJudge
    ) -> tuple[SearchHit, Verdict]:
        """装配契约命中，并返回相关性裁定。

        符号命中同样要判定。它曾经无条件通过，理由是「符号召回是精确匹配」——
        但 P5 给符号通道加了分析词项回退（为了让 ``text_input`` 找到 ``TextInput``），
        回退是靠**子词**匹配的，于是 iOS 类名 ``UIViewController`` 会因为拆出的
        ui/view/controller 命中一堆 ArkUI 符号，让本该无解的 ref-020 返回 10 条结果。
        精确匹配天然满足判定，多这一层不会误伤；漏掉这一层则直接击穿 AC-SEA-09。
        """
        if isinstance(candidate, SymbolCandidate):
            hit = self._symbol_hit(candidate)
            if candidate.match_text is None:
                return hit, Verdict(1.0, True, "symbol_match")
            return hit, judge.judge_symbol(candidate.match_text)
        if not isinstance(candidate, ChunkCandidate):
            raise ConfigurationError(
                f"未知候选类型 {type(candidate).__name__}；"
                "后端只能返回 ChunkCandidate 或 SymbolCandidate"
            )
        return self._chunk_hit(candidate, judge)

    def _chunk_hit(
        self, candidate: ChunkCandidate, judge: RelevanceJudge
    ) -> tuple[SearchHit, Verdict]:
        """装配切片命中。

        相关性始终在**词法**层面判定，包括仅由向量通道召回的候选。
        这不是疏漏：实测表明当前模型与语料上不存在可用的绝对相似度阈值
        （可回答查询 top1 0.701—0.823，不可回答 0.604—0.695，区间几乎完全重叠），
        在这种分布上取切分点会让 SwiftUI/Kotlin 这类语料外查询拿到看似自信的结果，
        直接破坏 AC-SEA-09。因此向量召回只参与融合与排序；
        未被其它通道印证的语义命中落入 ``exploratory[]``（SEA-009 的独立区域）。
        证据与 M1 标定要求记在 config/retrieval.json 的 relevance_threshold.vector_channel。
        """
        if candidate.match_text is None:
            raise ConfigurationError(
                "切片候选未携带索引文本，无法在与索引一致的字段上计算阈值（SEA-016）；"
                f"当前配置要求的字段是 {self._coverage_field}"
            )
        verdict = judge.judge(candidate.match_text)
        hit = SearchHit(
            result_kind=RESULT_KIND_CHUNK,
            document_id=candidate.document_id,
            revision_id=candidate.revision_id,
            chunk_id=candidate.chunk_id,
            document_match_count=1,
            **_common_fields(candidate),
            match_reason=verdict.reason,
        )
        return hit, verdict

    @staticmethod
    def _symbol_hit(candidate: SymbolCandidate) -> SearchHit:
        rank = candidate.channel_scores[0].raw_score
        return SearchHit(
            result_kind=RESULT_KIND_SYMBOL,
            document_id=candidate.document_id,
            revision_id=candidate.revision_id,
            chunk_id=candidate.chunk_id,
            document_match_count=None,
            symbol_id=candidate.symbol_id,
            symbol_name=candidate.symbol_name,
            symbol_kind=candidate.symbol_kind,
            signature=candidate.signature,
            runtime_flavor=candidate.runtime_flavor,
            extraction_mode=candidate.extraction_mode,
            symbol_confidence=candidate.symbol_confidence,
            **_common_fields(candidate),
            match_reason=f"match_rank={rank:g}",
        )

    # ------------------------------------------------------------------
    # 诊断留痕（NFR-OBS-003：不保存查询正文）
    # ------------------------------------------------------------------

    def _log_query(
        self,
        request: SearchRequest,
        response: SearchResponse,
        channels: Sequence[str],
        filters: Sequence[FilterExpression],
    ) -> None:
        if self._query_log is None:
            return
        self._query_log(
            {
                "query_id": response.query_id,
                "query_fingerprint": hash_parts("qfp", request.query, length=16),
                "entry_type": request.caller,
                "filters": [item.key() for item in filters],
                "channels": list(channels),
                "result_count": response.returned,
                "release_id": response.index_release_id,
            }
        )


def _request_kwargs(
    kwargs: dict[str, Any], *, fixed_channels: bool = False
) -> dict[str, Any]:
    allowed = {"limit", "filters", "exact_anchors"}
    if not fixed_channels:
        allowed.add("channels")
    unknown = sorted(set(kwargs) - allowed)
    if unknown:
        raise ConfigurationError(f"未知检索参数 {unknown}；可用参数 {sorted(allowed)}")
    return kwargs


def _primary_id(hit: SearchHit) -> str:
    return hit.symbol_id or hit.chunk_id or hit.document_id or ""


def _common_fields(candidate: CandidateBase) -> dict[str, Any]:
    """候选 -> 契约的公共字段映射。

    单一映射点：若 chunk 与 symbol 各写一份，两类命中的治理字段会逐渐分叉，
    而分叉出来的差异在响应里看起来完全正常。
    """
    return {
        "title": candidate.title,
        "section_path": candidate.section_path,
        "snippet": candidate.snippet,
        "highlights": candidate.highlights,
        "locator": candidate.locator,
        "source_id": candidate.source_id,
        "source_kind": candidate.source_kind,
        "repo_path": candidate.repo_path,
        "file_path": candidate.file_path,
        "manual_revision": candidate.manual_revision,
        "score": candidate.channel_scores[0].raw_score,
        "rerank_score": None,
        "recall_channels": candidate.recall_channels,
        "authority_level": candidate.authority_level,
        "lifecycle_state": candidate.lifecycle_state,
        "license_status": candidate.license_status,
        "platforms": candidate.platforms,
        "api_level_range": candidate.api_level_range,
        "arkts_language_version": candidate.arkts_language_version,
        "sdk_version": candidate.sdk_version,
        "corpus_dialect": candidate.corpus_dialect,
        "version_status": candidate.version_status,
        "version_evidence": candidate.version_evidence,
        "arkts_language_version_evidence": candidate.arkts_language_version_evidence,
        "doc_type": candidate.doc_type,
        "language": candidate.language,
        "translation_of": candidate.translation_of,
        "dedup_cluster_id": candidate.dedup_cluster_id,
        "is_primary": candidate.is_primary,
        "snapshot_url": candidate.snapshot_url,
        "upstream_url": candidate.upstream_url,
        "upstream_url_status": candidate.upstream_url_status,
        "source_commit": candidate.source_commit,
        "source_commit_committed_at": candidate.source_commit_committed_at,
        "timestamps": candidate.timestamps,
    }


def _merge(existing: CandidateBase, other: CandidateBase) -> CandidateBase:
    """同一主键被多条通道命中时合并为一条（附录 F）。"""
    channels = tuple(dict.fromkeys([*existing.recall_channels, *other.recall_channels]))
    scores: dict[str, ChannelScore] = {item.channel: item for item in existing.channel_scores}
    for item in other.channel_scores:
        scores.setdefault(item.channel, item)
    return replace(
        existing,
        recall_channels=channels,
        channel_scores=tuple(scores[name] for name in channels),
    )


def _combine_totals(
    total: int | None, relation: str, page: CandidatePage
) -> tuple[int | None, str]:
    """跨页合并候选总数。

    只取各页报告的最大值而非累加：后端每页返回的是**同一个查询的总数**，
    累加会让翻页越多总数越大，而那个数字没有任何含义。
    """
    if page.total_candidates_relation == RELATION_UNKNOWN or relation == RELATION_UNKNOWN:
        return None, RELATION_UNKNOWN
    merged = max(total or 0, page.total_candidates or 0)
    if page.total_candidates_relation == RELATION_GTE or relation == RELATION_GTE:
        return merged, RELATION_GTE
    return merged, RELATION_EQ
