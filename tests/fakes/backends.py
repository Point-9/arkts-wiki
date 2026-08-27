"""测试用伪后端（ARCHITECTURE §8：P4 契约测试必须覆盖四种后端形态）。

它们的作用不是模拟真实召回质量，而是证明**替换后端只改变装配与配置，
不修改 SearchService 控制流**。因此每个伪后端都记录自己收到的请求，
测试据此断言服务层对四者走的是同一串调用。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from arkts_wiki.index.backends.base import (
    BACKEND_CONTRACT_VERSION,
    EXECUTION_NATIVE_HYBRID,
    OP_ANY_OF,
    OP_IN,
    OP_RANGE,
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    RECALL_VECTOR,
    RELATION_EQ,
    SCORE_HIGHER_IS_BETTER,
    SCORE_LOWER_IS_BETTER,
    UNKNOWN_EXCLUDE_BY_DEFAULT,
    BackendCapabilities,
    BackendFilterCapability,
    CandidateBase,
    CandidatePage,
    CandidateRequest,
    ChannelScore,
    ChunkCandidate,
    SearchBackend,
    SymbolCandidate,
)
from arkts_wiki.service.capabilities import CONDITIONAL_FILTER_FIELDS, CORE_FILTER_FIELDS
from arkts_wiki.values import Locator

_OPERATORS: Mapping[str, tuple[str, ...]] = {
    "platform": (OP_ANY_OF,),
    "api_level": (OP_RANGE, OP_IN),
    "published_at": (OP_RANGE,),
}


def backend_filters() -> tuple[BackendFilterCapability, ...]:
    fields = (*CORE_FILTER_FIELDS, *CONDITIONAL_FILTER_FIELDS, "license_status")
    return tuple(
        BackendFilterCapability(
            field=name,
            operators=_OPERATORS.get(name, (OP_IN,)),
            unknown_policy=UNKNOWN_EXCLUDE_BY_DEFAULT,
        )
        for name in fields
    )


def chunk(
    chunk_id: str,
    *,
    authority: str = "A",
    match_text: str = "",
    score: float = -1.0,
    doc_type: str = "howto",
    cluster: str | None = None,
    channel: str = RECALL_KEYWORD,
    semantics: str = SCORE_LOWER_IS_BETTER,
) -> ChunkCandidate:
    return ChunkCandidate(
        document_id=f"doc-{chunk_id}",
        revision_id=f"rev-{chunk_id}",
        chunk_id=chunk_id,
        recall_channels=(channel,),
        channel_scores=(ChannelScore(channel, score, semantics),),
        title=f"标题 {chunk_id}",
        snippet=match_text[:20],
        locator=Locator(line_start=1, line_end=9),
        source_id="fixture",
        source_kind="git",
        repo_path="repo",
        file_path=f"{chunk_id}.md",
        authority_level=authority,
        doc_type=doc_type,
        language="zh-cn",
        lifecycle_state="active",
        platforms=("openharmony",),
        dedup_cluster_id=cluster,
        snapshot_url=f"/chunk/{chunk_id}",
        match_text=match_text,
    )


def symbol(
    symbol_id: str, *, name: str = "Column", authority: str = "A", rank: float = 0.0
) -> SymbolCandidate:
    return SymbolCandidate(
        symbol_id=symbol_id,
        symbol_name=name,
        symbol_kind="component",
        extraction_mode="declaration",
        symbol_confidence=1.0,
        signature=f"declare function {name}()",
        recall_channels=(RECALL_SYMBOL,),
        channel_scores=(ChannelScore(RECALL_SYMBOL, rank, SCORE_LOWER_IS_BETTER),),
        title=name,
        locator=Locator(line_start=3, line_end=8),
        source_id="fixture",
        source_kind="git",
        repo_path="repo",
        file_path="api/index.d.ts",
        authority_level=authority,
        platforms=("openharmony",),
        snapshot_url=f"/symbol/{symbol_id}",
    )


class RecordingBackend(SearchBackend):
    """按页返回预置候选，并记录收到的每一个请求。"""

    channels: tuple[str, ...] = (RECALL_KEYWORD,)
    execution_modes: tuple[str, ...] = ()
    score_semantics: Mapping[str, str] = {RECALL_KEYWORD: SCORE_LOWER_IS_BETTER}
    fusion_profiles: tuple[str, ...] = ()

    def __init__(self, pages: Sequence[Sequence[CandidateBase]] = ()) -> None:
        self.pages = [tuple(page) for page in pages] or [()]
        self.requests: list[CandidateRequest] = []

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            backend_contract_version=BACKEND_CONTRACT_VERSION,
            backend_id=self.backend_id,
            supported_channels=self.channels,
            filters=backend_filters(),
            max_limit=100,
            score_semantics_by_channel=dict(self.score_semantics),
            native_fusion_profiles=self.fusion_profiles,
        )

    def search(self, request: CandidateRequest) -> CandidatePage:
        self.requests.append(request)
        index = int(request.cursor or 0)
        candidates = self.pages[index] if index < len(self.pages) else ()
        has_more = index + 1 < len(self.pages)
        total = sum(len(page) for page in self.pages)
        return CandidatePage(
            candidates=tuple(candidates),
            observed_candidates=len(candidates),
            total_candidates=total,
            total_candidates_relation=RELATION_EQ,
            backend_has_more=has_more,
            next_cursor=str(index + 1) if has_more else None,
        )

    def release_info(self) -> Mapping[str, Any]:
        return {"index_release_id": "rel-fake", "knowledge_snapshot_id": "snap-fake"}


class KeywordBackend(RecordingBackend):
    backend_id = "fake-keyword"


class SymbolBackend(RecordingBackend):
    backend_id = "fake-symbol"
    channels = (RECALL_SYMBOL,)
    score_semantics = {RECALL_SYMBOL: SCORE_LOWER_IS_BETTER}


class VectorOnlyBackend(RecordingBackend):
    """只提供语义通道：分数越大越相关，语义与关键词后端相反。"""

    backend_id = "fake-vector"
    channels = (RECALL_VECTOR,)
    score_semantics = {RECALL_VECTOR: SCORE_HIGHER_IS_BETTER}


class NativeHybridBackend(RecordingBackend):
    """原生混合：一次调用同时给出多通道命中与版本化融合分。"""

    backend_id = "fake-native-hybrid"
    channels = (RECALL_KEYWORD, RECALL_SYMBOL, RECALL_VECTOR)
    execution_modes = (EXECUTION_NATIVE_HYBRID,)
    score_semantics = {
        RECALL_KEYWORD: SCORE_LOWER_IS_BETTER,
        RECALL_SYMBOL: SCORE_LOWER_IS_BETTER,
        RECALL_VECTOR: SCORE_HIGHER_IS_BETTER,
    }
    fusion_profiles = ("rrf-1.0.0",)
