"""检索服务（L5）。

SEA-002 定义两个前端入口（文档搜索、AI 助手）与两种后端检索服务
（组件/规范检索、场景检索）；SEA-014 要求这四条调用路径**共用同一响应契约**，
并明令「不得为 AI 单独维护不同字段集」。

因此本模块的四个公开方法全部委派给同一个 :meth:`SearchService._execute`：
入口之间只允许在**通道选择**与**入口特有的附加字段**上有差异，
命中的装配、阈值判定与可追溯性检查走完全相同的代码路径。
这样 AC-SEA-11「同一命中的 document_id/revision_id/chunk_id 一致」
不是靠测试去发现偏差，而是结构上无从偏离。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from dataclasses import replace

from ..analysis import term_coverage
from ..errors import ConfigurationError
from ..index.backends.base import (
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    Candidate,
    SearchBackend,
    SearchFilters,
)
from ..identity import hash_parts
from .contracts import (
    CONTRACT_VERSION,
    ENTRY_AI_TOOL,
    ENTRY_DOCUMENT,
    ENTRY_REFERENCE,
    ENTRY_SCENARIO,
    Locator,
    SearchHit,
    SearchResponse,
    Timestamps,
)

__all__ = ["SearchService", "SCENARIO_EVIDENCE_TYPES"]

# SCN-003 的证据类型 -> 语料中的 doc_type。
#
# SRS 列出五类证据：操作指南、示例、故障排查、必要配置、相关组件规范。
# 其中「必要配置」在 M0 没有对应的 doc_type——配置事实存放在 configs 解析产物里，
# 并未建模为可检索文档。此处**不为它编造映射**：伪造一个永远命中不了的类型，
# 会让 missing_evidence_types 恒定报缺，反而淹没真实缺失。
SCENARIO_EVIDENCE_TYPES: Mapping[str, str] = {
    "howto": "操作指南",
    "tutorial": "示例",
    "troubleshooting": "故障排查",
    "reference": "组件/接口规范",
}


class SearchService:
    """附录 F 契约的唯一装配点。"""

    def __init__(
        self,
        backend: SearchBackend,
        retrieval_config: Mapping[str, Any],
        *,
        governance_config: Mapping[str, Any] | None = None,
        gap_notices: Sequence[str] = (),
    ) -> None:
        self._backend = backend
        self._config = retrieval_config
        self._gap_notices = tuple(gap_notices)
        try:
            self._profile_version = str(retrieval_config["retrieval_profile_version"])
            threshold = retrieval_config["relevance_threshold"]
            self._min_coverage = float(threshold["min_term_coverage"])
            self._coverage_field = str(threshold["computed_on"])
            self._default_k = int(retrieval_config["default_result_count"])
            self._allowed_k = tuple(int(v) for v in retrieval_config["allowed_result_counts"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigurationError(f"检索配置不完整或格式错误: {exc}") from exc

        ranking = retrieval_config.get("ranking") or {}
        self._rank_enabled = bool(ranking.get("enabled"))
        order = ranking.get("authority_order") or ()
        self._authority_rank = {str(level): i for i, level in enumerate(order)}
        self._unknown_rank = int(ranking.get("unknown_authority_rank", 9))

        gate = (governance_config or {}).get("license_gate") or {}
        self._license_gate_enabled = bool(gate.get("enabled"))
        self._license_allowed = tuple(gate.get("allowed_statuses") or ())
        if self._license_gate_enabled and not self._license_allowed:
            raise ConfigurationError(
                "授权闸门已开启但未声明允许的状态；"
                "空白名单会使检索恒为空集，应当显式配置而非隐式轻信（LIC-002）"
            )

    # ------------------------------------------------------------------
    # 四个入口（SEA-002 / SEA-014）
    # ------------------------------------------------------------------

    def document_search(self, query: str, **kwargs: Any) -> SearchResponse:
        """文档搜索入口：关键词全文通道。"""
        return self._execute(ENTRY_DOCUMENT, query, RECALL_KEYWORD, **kwargs)

    def scenario_search(self, query: str, **kwargs: Any) -> SearchResponse:
        """场景检索：在文档搜索基础上标注缺失的证据类型（SCN-003）。"""
        return self._execute(ENTRY_SCENARIO, query, RECALL_KEYWORD, **kwargs)

    def reference_search(self, query: str, **kwargs: Any) -> SearchResponse:
        """组件/规范检索：符号通道，精确匹配优先（REF-001 / REF-002）。"""
        return self._execute(ENTRY_REFERENCE, query, RECALL_SYMBOL, **kwargs)

    def ai_tool_search(
        self,
        query: str,
        *,
        channel: str = RECALL_KEYWORD,
        max_results: int | None = None,
        **kwargs: Any,
    ) -> SearchResponse:
        """AI 内部工具调用：与其余入口同契约，额外受预算约束（AIA-019）。"""
        return self._execute(
            ENTRY_AI_TOOL, query, channel, budget_max_results=max_results, **kwargs
        )

    # ------------------------------------------------------------------
    # 共用执行路径
    # ------------------------------------------------------------------

    def _execute(
        self,
        entry: str,
        query: str,
        channel: str,
        *,
        k: int | None = None,
        filters: SearchFilters | None = None,
        budget_max_results: int | None = None,
    ) -> SearchResponse:
        limit = self._resolve_k(k)
        active_filters = self._gated(filters or SearchFilters())

        if channel == RECALL_SYMBOL:
            candidates = self._backend.symbol_search(query, limit, active_filters)
        elif channel == RECALL_KEYWORD:
            candidates = self._backend.keyword_search(query, limit, active_filters)
        else:
            raise ConfigurationError(f"未启用的召回通道: {channel}")

        hits = [self._to_hit(candidate, query) for candidate in candidates]
        primary, exploratory = self._apply_threshold(hits)
        primary = self._rank(primary)

        truncated = False
        truncation_reason = None
        if budget_max_results is not None and len(primary) > budget_max_results:
            primary = self._truncate(primary, budget_max_results)
            truncated = True
            truncation_reason = (
                f"AI 预算限制：证据保留 {budget_max_results} 条，"
                "按权威等级、版本匹配度、分数降序截断（AIA-019）"
            )

        release = self._backend.release_info()
        return SearchResponse(
            contract_version=CONTRACT_VERSION,
            query_id=self._query_id(entry, query, channel, limit, active_filters),
            entry=entry,
            query=query,
            knowledge_snapshot_id=release.get("knowledge_snapshot_id"),
            index_release_id=release.get("index_release_id"),
            threshold_version=self._profile_version,
            retrieval_profile_version=self._profile_version,
            total_candidates=len(candidates),
            returned=len(primary),
            results=tuple(primary),
            exploratory=tuple(exploratory),
            missing_evidence_types=(
                self._missing_evidence(primary) if entry == ENTRY_SCENARIO else ()
            ),
            gap_notices=self._gap_notices,
            truncated=truncated,
            truncation_reason=truncation_reason,
        )

    def _resolve_k(self, k: int | None) -> int:
        if k is None:
            return self._default_k
        if k not in self._allowed_k:
            raise ConfigurationError(
                f"不允许的返回条数 {k}；SEA-003 限定为 {list(self._allowed_k)}"
            )
        return k

    def _gated(self, filters: SearchFilters) -> SearchFilters:
        """施加授权闸门（LIC-002）。

        闸门**下推到后端**而不是召回后再筛：若在服务层过滤，未授权内容会先占掉
        召回名额，用户看到的结果变少却无从得知原因，且 ``total_candidates``
        会把不可见内容也计入，使"为什么只有 3 条"无法解释。

        调用方显式指定 ``license_statuses`` 时不覆盖——那是管理入口按更严条件
        查询的正当用法；闸门只负责在未指定时补上默认约束。
        """
        if not self._license_gate_enabled or filters.license_statuses is not None:
            return filters
        return replace(filters, license_statuses=self._license_allowed)

    def _query_id(
        self, entry: str, query: str, channel: str, limit: int, filters: SearchFilters
    ) -> str:
        """由调用参数确定性导出。

        取确定性而非随机值，是为了让评测回放与线上诊断能对同一次检索得到同一标识；
        随机 ID 会使「同一查询两次结果不同」无法与「两次是不同调用」区分开。
        """
        release = self._backend.release_info()
        return hash_parts(
            "query",
            CONTRACT_VERSION,
            str(release.get("index_release_id")),
            entry,
            channel,
            str(limit),
            repr(sorted(filters.as_dict().items())),
            query,
            length=24,
        )

    # ------------------------------------------------------------------
    # 阈值（SEA-009 / SEA-016）
    # ------------------------------------------------------------------

    def _apply_threshold(
        self, scored: Sequence[tuple[SearchHit, float]]
    ) -> tuple[list[SearchHit], list[SearchHit]]:
        """按最低相关阈值划分主结果与探索性结果。

        判定使用 :meth:`_to_hit` 一并算出的**未舍入**覆盖率。
        绝不能从 ``match_reason`` 字符串反解析：该字段为展示而保留两位小数，
        0.5999 会被格式化成 "0.60" 并因此越过 0.6 的阈值，
        造成阈值在无人察觉的情况下被放宽。
        """
        primary: list[SearchHit] = []
        exploratory: list[SearchHit] = []
        for hit, coverage in scored:
            (primary if coverage >= self._min_coverage else exploratory).append(hit)
        return primary, exploratory

    def _missing_evidence(self, hits: Sequence[SearchHit]) -> tuple[str, ...]:
        present = {hit.doc_type for hit in hits if hit.doc_type}
        return tuple(
            label
            for doc_type, label in SCENARIO_EVIDENCE_TYPES.items()
            if doc_type not in present
        )

    # ------------------------------------------------------------------
    # 排序（SEA-010）
    # ------------------------------------------------------------------

    def _rank(self, hits: Sequence[SearchHit]) -> list[SearchHit]:
        """按来源权威等级分档重排，档内保持召回顺序。

        SEA-010 要求当前正式官方资料默认高于旧版本、候选、实现证据和社区资料。
        纯 BM25 排序不含任何权威项，该要求此前完全没有落实——摄入候选与实现证据
        来源后，C 档文档立刻压过官方文档（证据见 config/retrieval.json 的 ranking.evidence）。

        采用**稳定分档**而非加权求和：加权需要标定系数，而当前只有机器构造的临时标注，
        在其上标定等于把过拟合固化进配置。分档只依赖 SRS 已明确的优先级次序，无需标定。
        """
        if not self._rank_enabled or not hits:
            return list(hits)
        ordered = sorted(enumerate(hits), key=lambda item: (self._rank_of(item[1]), item[0]))
        return [
            replace(
                hit,
                rerank_score=float(self._rank_of(hit) * 1000 + position),
                match_reason=f"{hit.match_reason}; authority={hit.authority_level or '未知'}",
            )
            for position, (_, hit) in enumerate(ordered)
        ]

    def _rank_of(self, hit: SearchHit) -> int:
        return self._authority_rank.get(hit.authority_level or "", self._unknown_rank)

    @staticmethod
    def _truncate(hits: Sequence[SearchHit], budget: int) -> list[SearchHit]:
        """确定性截断：权威等级 → 版本匹配度 → 分数（AIA-019）。"""
        authority_rank = {"A": 0, "B": 1, "C": 2, "D": 3}
        version_rank = {"explicit": 0, "source_inferred": 1, "content_inferred": 2}
        ordered = sorted(
            enumerate(hits),
            key=lambda item: (
                authority_rank.get(item[1].authority_level or "", 9),
                version_rank.get(item[1].version_status or "", 9),
                item[1].score,
                item[0],
            ),
        )
        keep = {index for index, _ in ordered[:budget]}
        return [hit for index, hit in enumerate(hits) if index in keep]

    # ------------------------------------------------------------------
    # 契约装配
    # ------------------------------------------------------------------

    def _to_hit(self, candidate: Candidate, query: str) -> tuple[SearchHit, float]:
        """装配契约命中，并返回用于阈值判定的相关性分值。

        符号通道恒返回 ``1.0``：符号召回本身是精确/前缀匹配，
        词项覆盖率对它恒等于 1，套用阈值只会增加一层无意义的计算。
        """
        row = candidate.fields
        if candidate.channel == RECALL_SYMBOL:
            return self._symbol_hit(candidate, row), 1.0
        return self._chunk_hit(candidate, row, query)

    def _chunk_hit(
        self, candidate: Candidate, row: Mapping[str, Any], query: str
    ) -> tuple[SearchHit, float]:
        # SEA-016：覆盖率必须在与索引一致的字段上计算。
        matched_field = row.get(self._coverage_field) or ""
        coverage = term_coverage(query, matched_field)
        hit = SearchHit(
            document_id=row.get("document_id"),
            revision_id=row.get("revision_id"),
            chunk_id=row.get("chunk_id"),
            title=row.get("title"),
            section_path=row.get("heading_path"),
            snippet=row.get("snippet"),
            locator=Locator(
                page=row.get("page_start"),
                printed_page=row.get("printed_page_start"),
                line_start=row.get("line_start"),
                line_end=row.get("line_end"),
            ),
            repo_path=row.get("repo_path"),
            file_path=row.get("file_path"),
            score=candidate.score,
            recall_channel=(candidate.channel,),
            match_reason=f"term_coverage={coverage:.2f}",
            authority_level=row.get("authority_level"),
            lifecycle_state=row.get("lifecycle_state"),
            license_status=row.get("license_status"),
            platforms=None,  # 语料中尚未抽取目标平台，见 §3.4 来源缺口
            api_level_range=row.get("api_levels"),
            arkts_version=row.get("arkts_language_version"),
            corpus_dialect=row.get("corpus_dialect"),
            version_status=row.get("version_status"),
            doc_type=row.get("doc_type"),
            language=row.get("language"),
            translation_of=row.get("translation_of"),
            dedup_cluster_id=row.get("dedup_cluster_id"),
            is_primary=_as_bool(row.get("is_primary")),
            snapshot_url=row.get("snapshot_url") or "",
            upstream_url=row.get("upstream_url"),
            upstream_url_status=row.get("upstream_url_status"),
            source_commit=row.get("source_commit"),
            source_commit_committed_at=row.get("source_commit_committed_at"),
            timestamps=Timestamps(
                fetched_at=row.get("fetched_at"),
                indexed_at=row.get("indexed_at"),
                manual_edited_at=row.get("edited_at"),
                last_checked_at=row.get("last_checked_at"),
            ),
        )
        return hit, coverage

    @staticmethod
    def _symbol_hit(candidate: Candidate, row: Mapping[str, Any]) -> SearchHit:
        api_level = row.get("api_level")
        return SearchHit(
            document_id=row.get("document_id"),
            revision_id=row.get("revision_id"),
            chunk_id=None,
            symbol_id=row.get("symbol_id"),
            title=row.get("qualified_name") or row.get("name"),
            section_path=row.get("qualified_name"),
            snippet=row.get("signature") or row.get("description"),
            locator=Locator(
                line_start=row.get("line_start"), line_end=row.get("line_end")
            ),
            repo_path=row.get("repo_path"),
            file_path=row.get("file_path"),
            symbol_name=row.get("name"),
            symbol_kind=row.get("kind"),
            signature=row.get("signature"),
            runtime_flavor=row.get("runtime_flavor"),
            score=candidate.score,
            recall_channel=(candidate.channel,),
            match_reason=f"match_rank={row.get('match_rank')}",
            authority_level=row.get("authority_level"),
            lifecycle_state=row.get("lifecycle_state"),
            license_status=row.get("license_status"),
            platforms=None,
            api_level_range=str(api_level) if api_level is not None else None,
            arkts_version=row.get("arkts_language_version"),
            corpus_dialect=row.get("corpus_dialect"),
            version_status=row.get("version_status"),
            version_evidence=row.get("arkts_language_version_evidence"),
            doc_type=row.get("doc_type"),
            dedup_cluster_id=row.get("dedup_cluster_id"),
            is_primary=_as_bool(row.get("is_primary")),
            snapshot_url=row.get("snapshot_url") or "",
            upstream_url=row.get("upstream_url"),
            upstream_url_status=row.get("upstream_url_status"),
            source_commit=row.get("source_commit"),
            source_commit_committed_at=row.get("source_commit_committed_at"),
            timestamps=Timestamps(
                fetched_at=row.get("fetched_at"),
                indexed_at=row.get("indexed_at"),
                manual_edited_at=row.get("edited_at"),
                last_checked_at=row.get("last_checked_at"),
            ),
            extraction_mode=row.get("extraction_mode"),
            symbol_confidence=row.get("symbol_confidence"),
        )


def _as_bool(value: Any) -> bool | None:
    return None if value is None else bool(value)
