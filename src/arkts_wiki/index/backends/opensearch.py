"""OpenSearch 检索后端（DEC-009 / SEA-001 / SEA-015）。

与 SQLite 后端实现同一个冻结的 `search-backend-2.0.0` 接口；上层代码不因换后端而改动。

**索引的是预处理后的词项，不是原文**。看起来绕远路，实际是三条硬约束逼出来的：

1. SEA-015 要求索引期与查询期使用**同一版本化管线**。若把原文交给 OpenSearch，
   分词就发生在 Java 侧，Python 侧的查询分析与它永远只能「尽量对齐」；
2. IK 之类的中文分词插件与 OpenSearch 版本强耦合，升级集群就可能改变切分结果，
   而 SEA-015 规定分词器变更必须触发索引重建与评测重跑——耦合会让这件事失控；
3. 自定义词典因此只需在一处版本化（`config/term_dictionary.json`），
   不必同步到集群配置里。

集群侧只保留 `whitespace` 分析器：词已经切好，再切一次只会破坏
`@ohos.arkui.UIContext`、`5.0.5(17)` 这类必须整体保留的 token。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ...analysis import TextAnalyzer, default_analyzer
from ...errors import ConfigurationError
from ...values import Locator, Timestamps
from ..embeddings import Embedder
from .base import (
    BACKEND_CONTRACT_VERSION,
    EXECUTION_NATIVE_HYBRID,
    OP_ANY_OF,
    OP_IN,
    OP_RANGE,
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    RECALL_VECTOR,
    RELATION_EQ,
    RELATION_GTE,
    SCORE_HIGHER_IS_BETTER,
    UNKNOWN_EXCLUDE_BY_DEFAULT,
    BackendCapabilities,
    BackendFilterCapability,
    CandidateBase,
    CandidatePage,
    CandidateRequest,
    ChannelScore,
    ChunkCandidate,
    FilterExpression,
    SearchBackend,
    SymbolCandidate,
    TermStatistics,
)

__all__ = [
    "OPENSEARCH_ANALYZER",
    "NATIVE_FUSION_PROFILE",
    "OpenSearchSearchBackend",
    "chunk_index_mapping",
    "symbol_index_mapping",
    "chunk_document",
    "symbol_document",
]

# 集群侧不做分词：词项已由 arkts_wiki.analysis 切好（SEA-015）。
OPENSEARCH_ANALYZER = "whitespace"

# 原生混合召回的融合档案。OpenSearch 的 hybrid query 需要一个 search pipeline，
# 其归一化与加权方式属于集群配置，必须版本化后随发布冻结（ARCHITECTURE §8）。
NATIVE_FUSION_PROFILE = "opensearch-hybrid-minmax-1.0.0"

_TOTAL_TRACK_LIMIT = 1000

_FILTER_FIELDS: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "platform": ("platforms", (OP_ANY_OF,)),
    "api_level": ("api_level_min", (OP_RANGE, OP_IN)),
    "arkts_language_version": ("arkts_language_version", (OP_IN,)),
    "language": ("language", (OP_IN,)),
    "doc_type": ("doc_type", (OP_IN,)),
    "authority_level": ("authority_level", (OP_IN,)),
    "lifecycle_state": ("lifecycle_state", (OP_IN,)),
    "sdk_version": ("sdk_version", (OP_IN,)),
    "published_at": ("published_at", (OP_RANGE,)),
    "license_status": ("license_status", (OP_IN,)),
}

_UNRESOLVED_VERSION_STATUSES = ("explicit_unparsed", "unknown")


def _keyword_field(name: str) -> dict[str, Any]:
    return {"type": "keyword", "ignore_above": 1024}


def chunk_index_mapping(dimension: int | None = None) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "chunk_id": _keyword_field("chunk_id"),
        "document_id": _keyword_field("document_id"),
        "revision_id": _keyword_field("revision_id"),
        "tokens": {"type": "text", "analyzer": OPENSEARCH_ANALYZER},
        "embed_text": {"type": "text", "index": False},
        "title": {"type": "text", "analyzer": OPENSEARCH_ANALYZER},
        "snippet": {"type": "text", "index": False},
        "heading_path": {"type": "text", "index": False},
        "repo_path": _keyword_field("repo_path"),
        "file_path": _keyword_field("file_path"),
        "source_id": _keyword_field("source_id"),
        "source_kind": _keyword_field("source_kind"),
        "platforms": _keyword_field("platforms"),
        "api_level_min": {"type": "integer"},
        "api_level_max": {"type": "integer"},
        "api_level_range": _keyword_field("api_level_range"),
        "sdk_version": _keyword_field("sdk_version"),
        "published_at": _keyword_field("published_at"),
        "language": _keyword_field("language"),
        "doc_type": _keyword_field("doc_type"),
        "authority_level": _keyword_field("authority_level"),
        "lifecycle_state": _keyword_field("lifecycle_state"),
        "license_status": _keyword_field("license_status"),
        "arkts_language_version": _keyword_field("arkts_language_version"),
        "corpus_dialect": _keyword_field("corpus_dialect"),
        "version_status": _keyword_field("version_status"),
        "translation_of": _keyword_field("translation_of"),
        "dedup_cluster_id": _keyword_field("dedup_cluster_id"),
        "is_primary": {"type": "boolean"},
        "snapshot_url": _keyword_field("snapshot_url"),
        "upstream_url": _keyword_field("upstream_url"),
        "upstream_url_status": _keyword_field("upstream_url_status"),
        "source_commit": _keyword_field("source_commit"),
        "source_commit_committed_at": _keyword_field("source_commit_committed_at"),
        "manual_revision": _keyword_field("manual_revision"),
        "line_start": {"type": "integer"},
        "line_end": {"type": "integer"},
        "page_start": {"type": "integer"},
        "printed_page_start": {"type": "integer"},
        "fetched_at": _keyword_field("fetched_at"),
        "indexed_at": _keyword_field("indexed_at"),
        "edited_at": _keyword_field("edited_at"),
        "last_checked_at": _keyword_field("last_checked_at"),
    }
    settings: dict[str, Any] = {"index": {"number_of_shards": 1, "number_of_replicas": 0}}
    if dimension:
        settings["index"]["knn"] = True
        properties["vector"] = {
            "type": "knn_vector",
            "dimension": int(dimension),
            # 向量已在 Python 侧 L2 归一化，内积即余弦；换成 l2 距离会让分数语义与
            # capabilities 声明的 higher_is_better 对不上。
            "method": {"name": "hnsw", "space_type": "innerproduct", "engine": "faiss"},
        }
    return {"settings": settings, "mappings": {"properties": properties}}


def symbol_index_mapping() -> dict[str, Any]:
    properties: dict[str, Any] = {
        "symbol_id": _keyword_field("symbol_id"),
        "document_id": _keyword_field("document_id"),
        "revision_id": _keyword_field("revision_id"),
        "tokens": {"type": "text", "analyzer": OPENSEARCH_ANALYZER},
        "name": _keyword_field("name"),
        "qualified_name": _keyword_field("qualified_name"),
        "kind": _keyword_field("kind"),
        "signature": {"type": "text", "index": False},
        "description": {"type": "text", "index": False},
        "runtime_flavor": _keyword_field("runtime_flavor"),
        "extraction_mode": _keyword_field("extraction_mode"),
        "symbol_confidence": {"type": "float"},
        "repo_path": _keyword_field("repo_path"),
        "file_path": _keyword_field("file_path"),
        "source_id": _keyword_field("source_id"),
        "source_kind": _keyword_field("source_kind"),
        "platforms": _keyword_field("platforms"),
        "api_level_min": {"type": "integer"},
        "api_level_max": {"type": "integer"},
        "api_level_range": _keyword_field("api_level_range"),
        "sdk_version": _keyword_field("sdk_version"),
        "published_at": _keyword_field("published_at"),
        "language": _keyword_field("language"),
        "doc_type": _keyword_field("doc_type"),
        "authority_level": _keyword_field("authority_level"),
        "lifecycle_state": _keyword_field("lifecycle_state"),
        "license_status": _keyword_field("license_status"),
        "arkts_language_version": _keyword_field("arkts_language_version"),
        "arkts_language_version_evidence": {"type": "text", "index": False},
        "corpus_dialect": _keyword_field("corpus_dialect"),
        "version_status": _keyword_field("version_status"),
        "dedup_cluster_id": _keyword_field("dedup_cluster_id"),
        "is_primary": {"type": "boolean"},
        "snapshot_url": _keyword_field("snapshot_url"),
        "upstream_url": _keyword_field("upstream_url"),
        "upstream_url_status": _keyword_field("upstream_url_status"),
        "source_commit": _keyword_field("source_commit"),
        "source_commit_committed_at": _keyword_field("source_commit_committed_at"),
        "manual_revision": _keyword_field("manual_revision"),
        "line_start": {"type": "integer"},
        "line_end": {"type": "integer"},
        "fetched_at": _keyword_field("fetched_at"),
        "indexed_at": _keyword_field("indexed_at"),
        "edited_at": _keyword_field("edited_at"),
        "last_checked_at": _keyword_field("last_checked_at"),
    }
    return {
        "settings": {"index": {"number_of_shards": 1, "number_of_replicas": 0}},
        "mappings": {"properties": properties},
    }


def chunk_document(row: Mapping[str, Any], tokens: str, vector: Any = None) -> dict[str, Any]:
    payload = {key: row.get(key) for key in chunk_index_mapping()["mappings"]["properties"]}
    payload["tokens"] = tokens
    if vector is not None:
        payload["vector"] = list(vector)
    else:
        payload.pop("vector", None)
    return payload


def symbol_document(row: Mapping[str, Any], tokens: str) -> dict[str, Any]:
    payload = {key: row.get(key) for key in symbol_index_mapping()["mappings"]["properties"]}
    payload["tokens"] = tokens
    return payload


class OpenSearchSearchBackend(SearchBackend):
    """把 `search-backend-2.0.0` 映射到 OpenSearch 查询 DSL。"""

    backend_id = "opensearch"

    def __init__(
        self,
        client: Any,
        *,
        chunk_index: str,
        symbol_index: str,
        release_id: str,
        knowledge_snapshot_id: str | None = None,
        analyzer: TextAnalyzer | None = None,
        embedder: Embedder | None = None,
        native_hybrid: bool = False,
        search_pipeline: str | None = None,
    ) -> None:
        self._client = client
        self._chunk_index = chunk_index
        self._symbol_index = symbol_index
        self._release_id = release_id
        self._snapshot_id = knowledge_snapshot_id
        self._analyzer = analyzer or default_analyzer()
        self._embedder = embedder
        self._native_hybrid = native_hybrid
        self._pipeline = search_pipeline
        if native_hybrid and not search_pipeline:
            raise ConfigurationError(
                "启用原生混合召回必须给出 search pipeline 名称："
                "融合的归一化与加权方式属于集群配置，不写进发布清单就无法解释分数"
            )

    # -- 生命周期 -------------------------------------------------------

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if close is not None:
            close()

    def release_info(self) -> Mapping[str, Any]:
        return {
            "backend_id": self.backend_id,
            "index_release_id": self._release_id,
            "knowledge_snapshot_id": self._snapshot_id,
            "chunk_index": self._chunk_index,
            "symbol_index": self._symbol_index,
        }

    # -- 能力自述 -------------------------------------------------------

    def capabilities(self) -> BackendCapabilities:
        channels = [RECALL_KEYWORD, RECALL_SYMBOL]
        semantics = {
            RECALL_KEYWORD: SCORE_HIGHER_IS_BETTER,
            RECALL_SYMBOL: SCORE_HIGHER_IS_BETTER,
        }
        if self._embedder is not None:
            channels.append(RECALL_VECTOR)
            semantics[RECALL_VECTOR] = SCORE_HIGHER_IS_BETTER
        return BackendCapabilities(
            backend_contract_version=BACKEND_CONTRACT_VERSION,
            backend_id=self.backend_id,
            supported_channels=tuple(channels),
            filters=tuple(
                BackendFilterCapability(
                    field=name,
                    operators=operators,
                    unknown_policy=UNKNOWN_EXCLUDE_BY_DEFAULT,
                )
                for name, (_, operators) in _FILTER_FIELDS.items()
            ),
            max_limit=_TOTAL_TRACK_LIMIT,
            score_semantics_by_channel=semantics,
            native_fusion_profiles=(NATIVE_FUSION_PROFILE,) if self._native_hybrid else (),
        )

    # -- 召回 -----------------------------------------------------------

    def search(self, request: CandidateRequest) -> CandidatePage:
        capabilities = self.capabilities()
        if request.execution_mode == EXECUTION_NATIVE_HYBRID and not self._native_hybrid:
            raise ConfigurationError(
                f"{self.backend_id} 当前未启用原生混合执行；能力声明里没有 native_fusion_profiles"
            )
        for channel in request.channels:
            if channel not in capabilities.supported_channels:
                raise ConfigurationError(
                    f"{self.backend_id} 不支持召回通道 {channel!r}"
                )
        for expression in request.filters:
            if not capabilities.supports(expression):
                raise ConfigurationError(
                    f"{expression.field}/{expression.operator} 过滤在 {self.backend_id} 上不可用"
                )

        offsets = _decode_cursor(request.cursor)
        if request.execution_mode == EXECUTION_NATIVE_HYBRID:
            return self._native_hybrid_page(request, offsets)

        candidates: list[CandidateBase] = []
        next_offsets: dict[str, int] = {}
        total = 0
        relation = RELATION_EQ
        has_more = False
        for channel in request.channels:
            offset = int(offsets.get(channel, 0))
            hits, channel_total, capped = self._channel_page(request, channel, offset)
            candidates.extend(hits)
            next_offsets[channel] = offset + len(hits)
            total += channel_total
            if capped:
                relation = RELATION_GTE
                has_more = True
            elif offset + len(hits) < channel_total:
                has_more = True
        return CandidatePage(
            candidates=tuple(candidates),
            observed_candidates=len(candidates),
            total_candidates=total,
            total_candidates_relation=relation,
            backend_has_more=has_more,
            next_cursor=_encode_cursor(next_offsets) if has_more else None,
        )

    def _channel_page(
        self, request: CandidateRequest, channel: str, offset: int
    ) -> tuple[list[CandidateBase], int, bool]:
        index = self._symbol_index if channel == RECALL_SYMBOL else self._chunk_index
        body = self._query_body(request, channel)
        body["from"] = offset
        body["size"] = request.limit
        body["track_total_hits"] = _TOTAL_TRACK_LIMIT + 1
        response = self._client.search(index=index, body=body, params=self._params())
        hits = response["hits"]["hits"]
        total = int(response["hits"]["total"]["value"])
        builder = self._symbol_candidate if channel == RECALL_SYMBOL else self._chunk_candidate
        return (
            [builder(hit, channel) for hit in hits],
            min(total, _TOTAL_TRACK_LIMIT),
            total > _TOTAL_TRACK_LIMIT,
        )

    def _native_hybrid_page(
        self, request: CandidateRequest, offsets: Mapping[str, int]
    ) -> CandidatePage:
        offset = int(offsets.get("hybrid", 0))
        queries = [
            self._query_body(request, channel)["query"]
            for channel in request.channels
            if channel != RECALL_SYMBOL
        ]
        body = {
            "query": {"hybrid": {"queries": queries}},
            "from": offset,
            "size": request.limit,
            "track_total_hits": _TOTAL_TRACK_LIMIT + 1,
        }
        response = self._client.search(
            index=self._chunk_index, body=body, params={"search_pipeline": self._pipeline}
        )
        hits = response["hits"]["hits"]
        total = int(response["hits"]["total"]["value"])
        channels = tuple(item for item in request.channels if item != RECALL_SYMBOL)
        candidates = [
            self._chunk_candidate(hit, channels[0], fused=channels) for hit in hits
        ]
        capped = total > _TOTAL_TRACK_LIMIT
        has_more = capped or offset + len(candidates) < total
        return CandidatePage(
            candidates=tuple(candidates),
            observed_candidates=len(candidates),
            total_candidates=min(total, _TOTAL_TRACK_LIMIT),
            total_candidates_relation=RELATION_GTE if capped else RELATION_EQ,
            backend_has_more=has_more,
            next_cursor=(
                _encode_cursor({"hybrid": offset + len(candidates)}) if has_more else None
            ),
        )

    def _params(self) -> dict[str, Any] | None:
        return {"search_pipeline": self._pipeline} if self._pipeline else None

    def term_statistics(
        self, index_release_id: str, terms: Sequence[str]
    ) -> TermStatistics | None:
        if index_release_id != self._release_id:
            raise ConfigurationError(
                f"发布版本不匹配: 请求 {index_release_id}，后端持有 {self._release_id}"
            )
        unique = tuple(dict.fromkeys(term for term in terms if term))
        total = int(self._client.count(index=self._chunk_index)["count"])
        if not unique:
            return TermStatistics(total_documents=total, document_frequency={})
        # 一次 msearch 拿全部词项的文档数：逐词往返会把一次查询变成 N 次 RTT。
        body: list[Any] = []
        for term in unique:
            body.append({"index": self._chunk_index})
            body.append(
                {"query": {"match": {"tokens": {"query": term}}}, "size": 0, "track_total_hits": True}
            )
        responses = self._client.msearch(body=body, index=self._chunk_index)["responses"]
        frequency: dict[str, int] = {}
        for term, response in zip(unique, responses):
            if "error" in response:
                raise ConfigurationError(f"词项统计查询失败: {response['error']}")
            frequency[term] = int(response["hits"]["total"]["value"])
        return TermStatistics(total_documents=total, document_frequency=frequency)

    # -- 查询构造 -------------------------------------------------------

    def _query_terms(self, request: CandidateRequest) -> list[str]:
        terms = list(self._analyzer.terms(request.query))
        for anchor in request.exact_anchors:
            terms.extend(self._analyzer.terms(anchor))
        return list(dict.fromkeys(terms))

    def _query_body(self, request: CandidateRequest, channel: str) -> dict[str, Any]:
        filters = _filter_clauses(request.filters)
        if channel == RECALL_VECTOR:
            if self._embedder is None:
                raise ConfigurationError("语义通道未配置嵌入器")
            vector = self._embedder.embed([request.query])[0]
            query: dict[str, Any] = {
                "knn": {
                    "vector": {
                        "vector": [float(value) for value in vector],
                        "k": max(request.limit * 5, 50),
                    }
                }
            }
        else:
            terms = self._query_terms(request)
            if not terms:
                query = {"match_none": {}}
            elif channel == RECALL_SYMBOL:
                anchors = [request.query, *request.exact_anchors]
                query = {
                    "bool": {
                        "should": [
                            # 精确名/限定名的权重远高于词项匹配（REF-002）。
                            {"terms": {"name": anchors, "boost": 8.0}},
                            {"terms": {"qualified_name": anchors, "boost": 4.0}},
                            {"match": {"tokens": {"query": " ".join(terms)}}},
                        ],
                        "minimum_should_match": 1,
                    }
                }
            else:
                query = {"match": {"tokens": {"query": " ".join(terms)}}}
            if request.required_terms and channel != RECALL_VECTOR:
                # 与 SQLite 后端的 `... AND "必要词"` 等价：区分度谓词必须在召回层
                # 生效，否则语料外查询会翻满页预算却一条都留不下。
                query = {
                    "bool": {
                        "must": [
                            query,
                            *(
                                {"match": {"tokens": {"query": term}}}
                                for term in request.required_terms
                            ),
                        ]
                    }
                }
        if filters:
            query = {"bool": {"must": [query], "filter": filters}}
        return {"query": query}

    # -- 候选装配 -------------------------------------------------------

    def _chunk_candidate(
        self, hit: Mapping[str, Any], channel: str, *, fused: Sequence[str] | None = None
    ) -> ChunkCandidate:
        row = hit["_source"]
        score = float(hit["_score"])
        channels = tuple(fused) if fused else (channel,)
        return ChunkCandidate(
            document_id=row["document_id"],
            revision_id=row["revision_id"],
            chunk_id=row["chunk_id"],
            recall_channels=channels,
            channel_scores=tuple(
                ChannelScore(item, score, SCORE_HIGHER_IS_BETTER) for item in channels
            ),
            native_fusion_score=score if fused else None,
            native_fusion_profile=NATIVE_FUSION_PROFILE if fused else None,
            title=row.get("title"),
            section_path=row.get("heading_path"),
            snippet=row.get("snippet"),
            locator=Locator(
                page=row.get("page_start"),
                printed_page=row.get("printed_page_start"),
                line_start=row.get("line_start"),
                line_end=row.get("line_end"),
            ),
            **_common_source_fields(row),
            language=row.get("language"),
            translation_of=row.get("translation_of"),
            match_text=row.get("embed_text"),
        )

    def _symbol_candidate(self, hit: Mapping[str, Any], channel: str) -> SymbolCandidate:
        row = hit["_source"]
        score = float(hit["_score"])
        return SymbolCandidate(
            symbol_id=row["symbol_id"],
            symbol_name=row.get("name") or "",
            symbol_kind=row.get("kind") or "",
            extraction_mode=row.get("extraction_mode") or "",
            symbol_confidence=float(row.get("symbol_confidence") or 0.0),
            signature=row.get("signature"),
            runtime_flavor=row.get("runtime_flavor"),
            document_id=row.get("document_id"),
            revision_id=row.get("revision_id"),
            recall_channels=(channel,),
            channel_scores=(ChannelScore(channel, score, SCORE_HIGHER_IS_BETTER),),
            title=row.get("qualified_name") or row.get("name"),
            section_path=row.get("qualified_name"),
            snippet=row.get("signature") or row.get("description"),
            locator=Locator(line_start=row.get("line_start"), line_end=row.get("line_end")),
            arkts_language_version_evidence=row.get("arkts_language_version_evidence"),
            **_common_source_fields(row),
            match_text=row.get("description"),
        )


def _common_source_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "source_id": row.get("source_id"),
        "source_kind": row.get("source_kind"),
        "repo_path": row.get("repo_path"),
        "file_path": row.get("file_path"),
        "manual_revision": row.get("manual_revision"),
        "authority_level": row.get("authority_level"),
        "lifecycle_state": row.get("lifecycle_state"),
        "license_status": row.get("license_status"),
        "platforms": tuple(row.get("platforms") or ()) or None,
        "api_level_range": row.get("api_level_range"),
        "arkts_language_version": row.get("arkts_language_version"),
        "sdk_version": row.get("sdk_version"),
        "corpus_dialect": row.get("corpus_dialect"),
        "version_status": row.get("version_status"),
        "doc_type": row.get("doc_type"),
        "dedup_cluster_id": row.get("dedup_cluster_id"),
        "is_primary": row.get("is_primary"),
        "snapshot_url": row.get("snapshot_url") or "",
        "upstream_url": row.get("upstream_url"),
        "upstream_url_status": row.get("upstream_url_status"),
        "source_commit": row.get("source_commit"),
        "source_commit_committed_at": row.get("source_commit_committed_at"),
        "timestamps": Timestamps(
            fetched_at=row.get("fetched_at"),
            indexed_at=row.get("indexed_at"),
            manual_edited_at=row.get("edited_at"),
            last_checked_at=row.get("last_checked_at"),
        ),
    }


def _filter_clauses(filters: Sequence[FilterExpression]) -> list[dict[str, Any]]:
    clauses: list[dict[str, Any]] = []
    for expression in filters:
        field, _ = _FILTER_FIELDS[expression.field]
        if expression.operator == OP_RANGE:
            bounds: dict[str, Any] = {}
            if expression.lower is not None:
                bounds["gte"] = expression.lower
            if expression.upper is not None:
                bounds["lte"] = expression.upper
            clause: dict[str, Any] = {"range": {field: bounds}}
        else:
            clause = {"terms": {field: list(expression.values)}}
        if expression.include_unknown:
            # 显式包含未知：缺字段与「无法映射到目标版本」的状态一并放行（§9.2）。
            unknown: list[dict[str, Any]] = [
                {"bool": {"must_not": {"exists": {"field": field}}}}
            ]
            if expression.field in {"arkts_language_version", "api_level", "sdk_version"}:
                unknown.append(
                    {"terms": {"version_status": list(_UNRESOLVED_VERSION_STATUSES)}}
                )
            clause = {"bool": {"should": [clause, *unknown], "minimum_should_match": 1}}
        elif expression.field in {"arkts_language_version", "api_level", "sdk_version"}:
            clause = {
                "bool": {
                    "must": [clause],
                    "must_not": [
                        {"terms": {"version_status": list(_UNRESOLVED_VERSION_STATUSES)}}
                    ],
                }
            }
        clauses.append(clause)
    return clauses


def _encode_cursor(offsets: Mapping[str, int]) -> str:
    import base64
    import json

    return base64.urlsafe_b64encode(
        json.dumps(dict(offsets), sort_keys=True).encode("utf-8")
    ).decode("ascii")


def _decode_cursor(cursor: str | None) -> dict[str, int]:
    if not cursor:
        return {}
    import base64
    import json

    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
    except (ValueError, TypeError) as exc:
        raise ConfigurationError(f"检索游标无法解析: {exc}") from exc
    return {str(key): int(value) for key, value in payload.items()}
