"""SQLite 检索后端（M0/M1，ADR-003 / DEC-009）—— `search-backend-2.0.0`。

三条召回通道：

* **keyword** —— 优先使用发布 sidecar 里的**分析后倒排** ``chunk_terms_fts``。
  没有 sidecar 时退回知识库自带的 ``chunks_fts``（trigram）。两者的差别不是性能而是能力：
  trigram 无法匹配长度不足 3 的串，中文两字词会在进入 MATCH 之前就被丢掉（SEA-005）。
* **symbol** —— 精确名 > 精确限定名 > 前缀 > 分析后词项匹配。前三档与 P4 逐条一致，
  第四档是新增的：它让 ``text_input`` 能命中 ``TextInput``（M0 已知缺陷 ref-010）。
* **vector** —— 对 sidecar 中的归一化向量做全量点积。16 万 × 512 维在 numpy 上
  是一次 84 MFLOP 的矩阵乘，不需要 ANN 索引；换 OpenSearch 后由 kNN 承担。

排序、阈值、融合与重排都不在本层：后端只负责召回与打分。
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...analysis import TextAnalyzer, default_analyzer
from ...errors import ConfigurationError
from ...identity import hash_parts
from ...values import Locator, Timestamps
from ..embeddings import Embedder
from ..facets import (
    CHUNK_TERMS_TABLE,
    FACETS_TABLE,
    PLATFORM_SEPARATOR,
    SYMBOL_TERMS_TABLE,
    decode_platforms,
    vector_asset_paths,
)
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
    SCORE_LOWER_IS_BETTER,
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

__all__ = ["LICENSE_STATUS_FIELD", "TOTAL_COUNT_CAP", "SqliteSearchBackend", "build_fts_query"]

LICENSE_STATUS_FIELD = "license_status"

# 总数封顶：全量语料 16 万切片，精确 COUNT 会把每次检索都变成一次全表扫描。
# 未触顶即精确值（relation=eq），触顶即已证明下界（relation=gte）——
# 两者都是诚实的；猜一个估计值填进 total_candidates 才不是。
TOTAL_COUNT_CAP = 1000

# 向量通道的游标链路通常只存活于一次 SearchService.search() 调用内，但服务可能
# 在证明“第 K+1 篇文档”之前连续取多页。每页重新做 query embedding 与全矩阵点积
# 会把同一次公开搜索的语义召回成本放大数十倍。这里仅缓存点积结果，不缓存 SQL
# 行、排序页或最终响应，因此游标偏移、过滤、排序与计数语义均保持不变。
#
# token 随首个游标页生成，不按 query 指纹共享，避免两个独立请求互相复用状态；
# 正常耗尽时立即删除，提前停止的链路再由 TTL/LRU 兜底。8 个 float32 计分数组在
# 当前 103,840 切片规模下约占 3.2 MiB，不构成不受控的跨请求缓存。
_VECTOR_CURSOR_CACHE_MAX_ENTRIES = 8
_VECTOR_CURSOR_CACHE_TTL_SECONDS = 60.0

# 符号通道的分析词项匹配档位。前三档保持 P4 语义（REF-002 精确优先）。
_SYMBOL_RANK_ANALYZED = 3.0

_VERSION_UNKNOWN_STATUSES = ("explicit_unparsed", "unknown")

_FACET_ALIAS = "facets"
_FACET_SCHEMA = "facetsdb"
_VOCAB_TABLE = "chunk_terms_vocab"


@dataclass(frozen=True, slots=True)
class _Column:
    """一个过滤维度在某条通道上的 SQL 落点。"""

    value_expr: str
    unknown_expr: str
    requires_facets: bool = False
    multi_value: bool = False


@dataclass(frozen=True, slots=True)
class _VectorScoreCacheEntry:
    binding: str
    scores: Any
    touched_at: float


def _version_unknown(column: str, status: str) -> str:
    placeholders = ",".join(f"'{item}'" for item in _VERSION_UNKNOWN_STATUSES)
    return f"({column} IS NULL OR COALESCE({status}, 'unknown') IN ({placeholders}))"


_FACET_PLATFORM = _Column(
    value_expr=f"{_FACET_ALIAS}.platforms",
    unknown_expr=(
        f"({_FACET_ALIAS}.platforms IS NULL OR {_FACET_ALIAS}.platforms LIKE"
        f" '%{PLATFORM_SEPARATOR}unknown{PLATFORM_SEPARATOR}%')"
    ),
    requires_facets=True,
    multi_value=True,
)
_FACET_SDK = _Column(
    value_expr=f"{_FACET_ALIAS}.sdk_version",
    unknown_expr=f"{_FACET_ALIAS}.sdk_version IS NULL",
    requires_facets=True,
)
_FACET_PUBLISHED = _Column(
    value_expr=f"{_FACET_ALIAS}.published_at",
    unknown_expr=f"{_FACET_ALIAS}.published_at IS NULL",
    requires_facets=True,
)
_FACET_API_LEVEL = _Column(
    value_expr=f"{_FACET_ALIAS}.api_level_min",
    unknown_expr=f"{_FACET_ALIAS}.api_level_min IS NULL",
    requires_facets=True,
)

_CHUNK_FILTER_COLUMNS: dict[str, _Column] = {
    "platform": _FACET_PLATFORM,
    "api_level": _FACET_API_LEVEL,
    "arkts_language_version": _Column(
        "d.arkts_language_version",
        _version_unknown("d.arkts_language_version", "d.version_status"),
    ),
    "language": _Column("c.language", "c.language IS NULL"),
    "doc_type": _Column("d.doc_type", "d.doc_type IS NULL"),
    "authority_level": _Column("c.authority_level", "c.authority_level IS NULL"),
    "lifecycle_state": _Column("d.lifecycle_state", "d.lifecycle_state IS NULL"),
    "sdk_version": _FACET_SDK,
    "published_at": _FACET_PUBLISHED,
    LICENSE_STATUS_FIELD: _Column("d.license_status", "d.license_status IS NULL"),
}

_SYMBOL_FILTER_COLUMNS: dict[str, _Column] = {
    "platform": _FACET_PLATFORM,
    "api_level": _FACET_API_LEVEL,
    "arkts_language_version": _Column(
        "s.arkts_language_version",
        _version_unknown("s.arkts_language_version", "s.version_status"),
    ),
    # 符号记录没有自然语言属性：一律视为未知，按 §9.2 默认排除。
    "language": _Column("NULL", "1 = 1"),
    "doc_type": _Column("d.doc_type", "d.doc_type IS NULL"),
    "authority_level": _Column("s.authority_level", "s.authority_level IS NULL"),
    "lifecycle_state": _Column("d.lifecycle_state", "d.lifecycle_state IS NULL"),
    "sdk_version": _FACET_SDK,
    "published_at": _FACET_PUBLISHED,
    LICENSE_STATUS_FIELD: _Column("d.license_status", "d.license_status IS NULL"),
}

_FILTER_OPERATORS: dict[str, tuple[str, ...]] = {
    "platform": (OP_ANY_OF,),
    "api_level": (OP_RANGE, OP_IN),
    "arkts_language_version": (OP_IN,),
    "language": (OP_IN,),
    "doc_type": (OP_IN,),
    "authority_level": (OP_IN,),
    "lifecycle_state": (OP_IN,),
    "sdk_version": (OP_IN,),
    "published_at": (OP_RANGE,),
    LICENSE_STATUS_FIELD: (OP_IN,),
}

_CHUNK_COLUMNS = """
        c.chunk_id, c.document_id, c.revision_id, c.heading_path,
        c.line_start, c.line_end, c.page_start, c.printed_page_start,
        c.language, c.authority_level, c.corpus_dialect,
        c.snapshot_url, c.embed_text AS embed_text,
        substr(c.text, 1, 160) AS snippet,
        d.title, d.doc_type, d.file_path, d.repo_path, d.upstream_url,
        d.upstream_url_status, d.source_commit, d.source_commit_committed_at,
        d.version_status, d.api_levels, d.arkts_language_version, d.is_primary,
        d.dedup_cluster_id, d.lifecycle_state, d.translation_of, d.license_status,
        d.fetched_at, d.indexed_at, d.edited_at, d.last_checked_at
"""

_SYMBOL_COLUMNS = """
        s.symbol_id, s.name, s.qualified_name, s.kind, s.signature,
        s.api_level, s.runtime_flavor, s.arkts_language_version,
        s.arkts_language_version_evidence,
        s.version_status, s.extraction_mode, s.symbol_confidence,
        s.authority_level, s.corpus_dialect, s.repo_path, s.file_path,
        s.line_start, s.line_end, s.snapshot_url, s.upstream_url, s.description,
        d.document_id, d.revision_id, d.title, d.doc_type, d.lifecycle_state,
        d.license_status, d.dedup_cluster_id, d.is_primary, d.source_commit,
        d.source_commit_committed_at, d.upstream_url_status, d.fetched_at,
        d.indexed_at, d.edited_at, d.last_checked_at
"""

_FACET_SELECT = f"""
        {_FACET_ALIAS}.platforms AS facet_platforms,
        {_FACET_ALIAS}.source_id AS facet_source_id,
        {_FACET_ALIAS}.source_kind AS facet_source_kind,
        {_FACET_ALIAS}.manual_revision AS facet_manual_revision,
        {_FACET_ALIAS}.sdk_version AS facet_sdk_version
"""


def build_fts_query(
    terms: Sequence[str],
    *,
    combinator: str = "OR",
    substring: bool = False,
    fallback: str = "",
    required: Sequence[str] = (),
) -> str | None:
    """把已分析的词项组装成 FTS5 MATCH 表达式。

    ``combinator`` 默认取 ``OR``：真实分词之后，要求全部词项同时出现会把
    「导航 页面 跳转 传参」这类多词查询压成空集，而 BM25 本来就偏好多词命中，
    由 SEA-009 阈值负责剔除弱相关即可。M0 的 AND 组合是为补偿 trigram 子串匹配
    才存在的，分析器落地后不再需要。

    ``required`` 是必须同时出现的词项（查询中区分度最高的那个）。把它下推到召回
    而不是留给服务层过滤，是因为服务层过滤掉的候选**仍然占用翻页预算**：
    「Jetpack Compose 迁移…」这类语料外查询会翻满 8 页、观测 80 条候选、
    最后一条都留不下，还因为无法证明已耗尽而只能返回 ``has_more=null``。
    下推之后这类查询直接命中空集，能如实回答「没有更多」。

    ``substring=True`` 是 trigram 退化路径：它必须丢弃长度不足 3 的词项，
    一旦丢到一个不剩就退回整句短语——不回退的话，全两字词的中文查询会直接得到空集。
    """
    kept = [term for term in dict.fromkeys(terms) if term]
    if substring:
        kept = [term for term in kept if len(term) >= 3]
        if not kept and len(fallback) >= 3:
            kept = [fallback]
    if not kept:
        return None
    expression = f" {combinator} ".join(_quote(term) for term in kept)
    mandatory = [term for term in dict.fromkeys(required) if term]
    if mandatory:
        expression = " AND ".join([f"({expression})", *(_quote(t) for t in mandatory)])
    return expression


def _quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


class SqliteSearchBackend(SearchBackend):
    """只读打开知识库与发布 sidecar 并执行召回。"""

    backend_id = "sqlite-fts5"

    def __init__(
        self,
        db_path: str,
        *,
        release_id: str | None = None,
        knowledge_snapshot_id: str | None = None,
        facets_path: str | None = None,
        release_dir: str | None = None,
        analyzer: TextAnalyzer | None = None,
        embedder: Embedder | None = None,
    ) -> None:
        if not os.path.exists(db_path):
            raise ConfigurationError(f"检索库不存在: {db_path}")
        self._db_path = os.path.abspath(db_path)
        # 以只读方式连接：检索路径不得写库（NFR-SEC / §4.9 只读保证）。
        #
        # ``check_same_thread=False`` + 锁：FastAPI 把同步端点放在线程池里执行，
        # 每个请求未必落在同一线程。默认的同线程检查会让 HTTP 服务直接报
        # ``SQLite objects created in a thread can only be used in that same thread``，
        # 而这一点在单线程的 CLI 与单测里永远不会暴露。
        # 只读不代表线程安全：游标状态仍是共享的，因此必须加锁串行化。
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            _read_only_uri(self._db_path), uri=True, check_same_thread=False
        )
        self._release_id = release_id or os.path.basename(os.path.dirname(self._db_path))
        self._snapshot_id = knowledge_snapshot_id
        self._release_dir = os.path.abspath(release_dir) if release_dir else None
        self._analyzer = analyzer or default_analyzer()
        self._embedder = embedder
        self._vectors: Any = None
        self._vector_ids: list[str] = []
        self._vector_cache_lock = threading.Lock()
        self._vector_score_cache: OrderedDict[str, _VectorScoreCacheEntry] = OrderedDict()

        self._facets_path = os.path.abspath(facets_path) if facets_path else None
        self._has_facets = False
        self._analyzed = False
        if self._facets_path:
            if not os.path.exists(self._facets_path):
                raise ConfigurationError(f"派生检索资产不存在: {self._facets_path}")
            self._conn.execute(
                f"ATTACH DATABASE ? AS {_FACET_SCHEMA}",
                (_read_only_uri(self._facets_path),),
            )
            self._has_facets = True
            self._analyzed = self._sidecar_has(CHUNK_TERMS_TABLE, SYMBOL_TERMS_TABLE)
            if self._analyzed:
                # fts5vocab 直接读取 FTS5 的词表，按词项 O(log n) 拿到文档频率；
                # 用 `COUNT(*) ... MATCH` 代替会退化成遍历倒排链，高频词要扫上万行。
                self._conn.execute(
                    f"CREATE VIRTUAL TABLE temp.{_VOCAB_TABLE} USING fts5vocab"
                    f"({_FACET_SCHEMA}, {CHUNK_TERMS_TABLE}, row)"
                )

    # -- 生命周期 -------------------------------------------------------

    def close(self) -> None:
        with self._vector_cache_lock:
            self._vector_score_cache.clear()
        with self._lock:
            self._conn.close()

    def release_info(self) -> Mapping[str, Any]:
        return {
            "backend_id": self.backend_id,
            "index_release_id": self._release_id,
            "knowledge_snapshot_id": self._snapshot_id,
            "db_path": self._db_path,
            "facets_path": self._facets_path,
            "analyzed": self._analyzed,
        }

    def term_statistics(
        self, index_release_id: str, terms: Sequence[str]
    ) -> TermStatistics | None:
        if not self._analyzed:
            return None
        if index_release_id != self._release_id:
            raise ConfigurationError(
                f"发布版本不匹配: 请求 {index_release_id}，后端持有 {self._release_id}"
            )
        unique = tuple(dict.fromkeys(terms))
        with self._lock:
            total = self._conn.execute(
                f"SELECT count(*) FROM {_FACET_SCHEMA}.{CHUNK_TERMS_TABLE}"
            ).fetchone()[0]
            frequency = {term: 0 for term in unique}
            if unique:
                placeholders = ",".join("?" for _ in unique)
                rows = self._conn.execute(
                    f"SELECT term, doc FROM temp.{_VOCAB_TABLE} "
                    f"WHERE term IN ({placeholders})",
                    unique,
                ).fetchall()
                for row in rows:
                    frequency[row[0]] = int(row[1])
        return TermStatistics(total_documents=int(total), document_frequency=frequency)

    def _sidecar_has(self, *tables: str) -> bool:
        with self._lock:
            found = {
                row[0]
                for row in self._conn.execute(
                    f"SELECT name FROM {_FACET_SCHEMA}.sqlite_master WHERE type='table'"
                )
            }
        return all(table in found for table in tables)

    # -- 能力自述（SEA-017）---------------------------------------------

    def capabilities(self) -> BackendCapabilities:
        filters = [
            BackendFilterCapability(
                field=name,
                operators=_FILTER_OPERATORS[name],
                unknown_policy=UNKNOWN_EXCLUDE_BY_DEFAULT,
            )
            for name, column in _CHUNK_FILTER_COLUMNS.items()
            if self._has_facets or not column.requires_facets
        ]
        channels = [RECALL_KEYWORD, RECALL_SYMBOL]
        semantics = {
            RECALL_KEYWORD: SCORE_LOWER_IS_BETTER,
            RECALL_SYMBOL: SCORE_LOWER_IS_BETTER,
        }
        if self._vector_assets_ready():
            channels.append(RECALL_VECTOR)
            semantics[RECALL_VECTOR] = SCORE_HIGHER_IS_BETTER
        return BackendCapabilities(
            backend_contract_version=BACKEND_CONTRACT_VERSION,
            backend_id=self.backend_id,
            supported_channels=tuple(channels),
            filters=tuple(filters),
            max_limit=TOTAL_COUNT_CAP,
            score_semantics_by_channel=semantics,
        )

    def _vector_assets_ready(self) -> bool:
        if self._embedder is None or self._release_dir is None:
            return False
        return all(os.path.exists(path) for path in vector_asset_paths(self._release_dir))

    # -- 召回 -----------------------------------------------------------

    def search(self, request: CandidateRequest) -> CandidatePage:
        capabilities = self.capabilities()
        if request.execution_mode == EXECUTION_NATIVE_HYBRID:
            raise ConfigurationError(
                f"{self.backend_id} 不支持原生混合执行；能力声明里没有 native_fusion_profiles"
            )
        for channel in request.channels:
            if channel not in capabilities.supported_channels:
                raise ConfigurationError(
                    f"{self.backend_id} 不支持召回通道 {channel!r}；"
                    f"可用通道 {list(capabilities.supported_channels)}"
                )
        for expression in request.filters:
            if not capabilities.supports(expression):
                raise ConfigurationError(
                    f"{expression.field}/{expression.operator} 过滤在 {self.backend_id} 上不可用；"
                    "可用能力见 capabilities()"
                )

        offsets, vector_cache_id = self._decode_cursor(request)
        if RECALL_VECTOR in request.channels and vector_cache_id is None:
            vector_cache_id = secrets.token_urlsafe(12)
        elif RECALL_VECTOR not in request.channels:
            vector_cache_id = None
        candidates: list[CandidateBase] = []
        next_offsets: dict[str, int] = {}
        has_more = False
        total = 0
        relation = RELATION_EQ

        for channel in request.channels:
            offset = int(offsets.get(channel, 0))
            if channel == RECALL_KEYWORD:
                rows, channel_total, capped = self._keyword_page(request, offset)
                built: list[CandidateBase] = [self._chunk_candidate(row) for row in rows]
            elif channel == RECALL_SYMBOL:
                rows, channel_total, capped = self._symbol_page(request, offset)
                built = [self._symbol_candidate(row) for row in rows]
            else:
                rows, channel_total, capped = self._vector_page(
                    request, offset, cache_id=vector_cache_id
                )
                built = [self._chunk_candidate(row, channel=RECALL_VECTOR) for row in rows]
            candidates.extend(built)
            next_offsets[channel] = offset + len(built)
            total += channel_total
            if capped:
                relation = RELATION_GTE
                has_more = True
            elif offset + len(built) < channel_total:
                has_more = True

        if has_more:
            cursor = self._encode_cursor(
                request, next_offsets, vector_cache_id=vector_cache_id
            )
        else:
            cursor = None
            if vector_cache_id is not None:
                self._discard_vector_score_cache(vector_cache_id)
        return CandidatePage(
            candidates=tuple(candidates),
            observed_candidates=len(candidates),
            total_candidates=total,
            total_candidates_relation=relation,
            backend_has_more=has_more,
            next_cursor=cursor,
        )

    # -- 分页游标 -------------------------------------------------------

    def _binding(self, request: CandidateRequest) -> str:
        return hash_parts("cursor", self.backend_id, *request.binding_parts(), length=16)

    def _encode_cursor(
        self,
        request: CandidateRequest,
        offsets: Mapping[str, int],
        *,
        vector_cache_id: str | None = None,
    ) -> str:
        state: dict[str, Any] = {"b": self._binding(request), "o": dict(offsets)}
        if vector_cache_id is not None:
            state["v"] = vector_cache_id
        payload = json.dumps(
            state,
            ensure_ascii=False,
            sort_keys=True,
        )
        return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")

    def _decode_cursor(self, request: CandidateRequest) -> tuple[dict[str, int], str | None]:
        if not request.cursor:
            return {}, None
        try:
            payload = json.loads(base64.urlsafe_b64decode(request.cursor.encode("ascii")))
        except (ValueError, TypeError) as exc:
            raise ConfigurationError(f"检索游标无法解析: {exc}") from exc
        if payload.get("b") != self._binding(request):
            raise ConfigurationError(
                "检索游标与当前请求不匹配。游标绑定发布、查询、过滤与通道集合，"
                "跨请求复用会返回错位的页（ARCHITECTURE §8）"
            )
        vector_cache_id = payload.get("v")
        if vector_cache_id is not None and (
            not isinstance(vector_cache_id, str)
            or not vector_cache_id
            or len(vector_cache_id) > 64
        ):
            raise ConfigurationError("检索游标里的向量缓存标识无效")
        return (
            {str(key): int(value) for key, value in (payload.get("o") or {}).items()},
            vector_cache_id,
        )

    # -- 关键词通道 -----------------------------------------------------

    def _keyword_page(
        self, request: CandidateRequest, offset: int
    ) -> tuple[list[dict[str, Any]], int, bool]:
        terms = self._query_terms(request)
        clauses, params = self._conditions(request.filters, _CHUNK_FILTER_COLUMNS)
        facet_join = self._facet_join("'chunk'", "c.chunk_id")
        facet_select = f", {_FACET_SELECT.strip()}" if self._has_facets else ""

        if self._analyzed:
            match_query = build_fts_query(terms, required=request.required_terms)
            # FTS5 的 MATCH 与 bm25() 只接受**表名**，别名会被当成列引用（no such column）。
            fts_table, fts_name = f"{_FACET_SCHEMA}.{CHUNK_TERMS_TABLE}", CHUNK_TERMS_TABLE
        else:
            match_query = build_fts_query(
                terms, combinator="AND", substring=True, fallback=request.query
            )
            fts_table, fts_name = "chunks_fts", "chunks_fts"
        if match_query is None:
            return [], 0, False

        where = " AND ".join([f"{fts_name} MATCH ?", *clauses])
        source = f"""
            FROM {fts_table}
            JOIN chunks c ON c.chunk_id = {fts_name}.chunk_id
            JOIN documents d ON c.document_id = d.document_id{facet_join}
            WHERE {where}
        """
        rows = self._fetch(
            f"SELECT {_CHUNK_COLUMNS.strip()}{facet_select}, bm25({fts_name}) AS score"
            f"{source} ORDER BY score LIMIT ? OFFSET ?",
            (match_query, *params, request.limit, offset),
        )
        total = self._scalar(
            f"SELECT COUNT(*) FROM (SELECT c.chunk_id{source} LIMIT ?)",
            (match_query, *params, TOTAL_COUNT_CAP + 1),
        )
        return rows, min(total, TOTAL_COUNT_CAP), total > TOTAL_COUNT_CAP

    def _query_terms(self, request: CandidateRequest) -> list[str]:
        """查询期分析。与索引期共用同一分析器实例（SEA-015）。

        ``exact_anchors`` 直接作为词项加入：它们是调用方声明必须保留的标识，
        再交给分析器切一遍会把 ``@ohos.arkui.UIContext`` 这类锚点重新拆碎。
        """
        terms = list(self._analyzer.terms(request.query))
        for anchor in request.exact_anchors:
            terms.extend(self._analyzer.terms(anchor))
        return terms

    # -- 符号通道 -------------------------------------------------------

    def _symbol_page(
        self, request: CandidateRequest, offset: int
    ) -> tuple[list[dict[str, Any]], int, bool]:
        clauses, params = self._conditions(request.filters, _SYMBOL_FILTER_COLUMNS)
        anchors = tuple(dict.fromkeys([request.query, *request.exact_anchors]))
        name_match = " OR ".join("s.name = ?" for _ in anchors)
        qname_match = " OR ".join("s.qualified_name = ?" for _ in anchors)
        anchor_clause = f"({name_match} OR {qname_match} OR s.name LIKE ?)"
        rank_expr = (
            f"CASE WHEN {name_match} THEN 0 WHEN {qname_match} THEN 1"
            " WHEN s.name LIKE ? THEN 2 ELSE 3 END"
        )
        where = " AND ".join([anchor_clause, *clauses])
        facet_join = self._facet_join("'symbol'", "s.symbol_id")
        facet_select = f", {_FACET_SELECT.strip()}" if self._has_facets else ""
        like = f"{request.query}%"
        anchor_params = (*anchors, *anchors, like)
        source = f"""
            FROM symbols s
            LEFT JOIN documents d
                   ON d.repo_path = s.repo_path AND d.file_path = s.file_path{facet_join}
            WHERE {where}
        """
        rows = self._fetch(
            f"SELECT {_SYMBOL_COLUMNS.strip()}{facet_select}, {rank_expr} AS match_rank"
            f"{source}"
            " ORDER BY match_rank,"
            "          CASE s.authority_level WHEN 'A' THEN 0 WHEN 'B' THEN 1"
            "               WHEN 'C' THEN 2 WHEN 'D' THEN 3 ELSE 4 END,"
            "          s.symbol_confidence DESC,"
            "          COALESCE(s.api_level, 0) DESC"
            " LIMIT ? OFFSET ?",
            (*anchor_params, *anchor_params, *params, request.limit, offset),
        )
        total = self._scalar(
            f"SELECT COUNT(*) FROM (SELECT s.symbol_id{source} LIMIT ?)",
            (*anchor_params, *params, TOTAL_COUNT_CAP + 1),
        )
        if len(rows) < request.limit and self._analyzed:
            extra, extra_total = self._symbol_analyzed_page(
                request, clauses, params, facet_join, facet_select,
                exclude={row["symbol_id"] for row in rows},
                limit=request.limit - len(rows),
            )
            rows.extend(extra)
            total += extra_total
        return rows, min(total, TOTAL_COUNT_CAP), total > TOTAL_COUNT_CAP

    def _symbol_analyzed_page(
        self,
        request: CandidateRequest,
        clauses: list[str],
        params: list[Any],
        facet_join: str,
        facet_select: str,
        *,
        exclude: set[str],
        limit: int,
    ) -> tuple[list[dict[str, Any]], int]:
        """分析后词项匹配档（match_rank=3）。

        这一档修复了 M0 的 ref-010：查询 ``text_input`` 分析后产出
        ``text``/``input``，而 ``TextInput`` 在索引期同样被拆出这两个词项，
        于是下划线命名可以命中驼峰符号。精确匹配仍排在它前面（REF-002）。
        """
        match_query = build_fts_query(
            self._query_terms(request), required=request.required_terms
        )
        if match_query is None:
            return [], 0
        where = " AND ".join([f"{SYMBOL_TERMS_TABLE} MATCH ?", *clauses])
        source = f"""
            FROM {_FACET_SCHEMA}.{SYMBOL_TERMS_TABLE}
            JOIN symbols s ON s.symbol_id = {SYMBOL_TERMS_TABLE}.symbol_id
            LEFT JOIN documents d
                   ON d.repo_path = s.repo_path AND d.file_path = s.file_path{facet_join}
            WHERE {where}
        """
        rows = self._fetch(
            f"SELECT {_SYMBOL_COLUMNS.strip()}{facet_select},"
            f" {_SYMBOL_RANK_ANALYZED} AS match_rank,"
            f" bm25({SYMBOL_TERMS_TABLE}) AS bm25_score"
            f"{source} ORDER BY bm25_score LIMIT ?",
            (match_query, *params, limit + len(exclude)),
        )
        kept = [row for row in rows if row["symbol_id"] not in exclude][:limit]
        return kept, len(kept)

    def _facet_join(self, kind_literal: str, id_expr: str) -> str:
        if not self._has_facets:
            return ""
        return (
            f"\n            LEFT JOIN {_FACET_SCHEMA}.{FACETS_TABLE} AS {_FACET_ALIAS}"
            f" ON {_FACET_ALIAS}.result_kind = {kind_literal}"
            f" AND {_FACET_ALIAS}.primary_id = {id_expr}"
        )

    # -- 语义通道 -------------------------------------------------------

    def _vector_page(
        self,
        request: CandidateRequest,
        offset: int,
        *,
        cache_id: str | None,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        import numpy as np

        self._load_vectors()
        if self._vectors is None or not len(self._vector_ids):
            return [], 0, False
        scores = self._vector_scores(request, cache_id)
        # 取远多于 limit 的候选再做过滤：向量通道无法把 SQL 过滤下推到矩阵乘法里，
        # 过滤只能在拿到 id 之后做，取窄了会让过滤后不足 limit 条。
        pool = min(len(scores), max(request.limit * 20, 200) + offset)
        order = np.argpartition(-scores, pool - 1)[:pool]
        order = order[np.argsort(-scores[order])]
        ranked = [(self._vector_ids[index], float(scores[index])) for index in order]

        rows: list[dict[str, Any]] = []
        for start in range(0, len(ranked), 400):
            batch = ranked[start : start + 400]
            fetched = self._chunks_by_id([item[0] for item in batch], request.filters)
            by_id = {row["chunk_id"]: row for row in fetched}
            for chunk_id, score in batch:
                row = by_id.get(chunk_id)
                if row is None:
                    continue
                rows.append({**row, "score": score})
            if len(rows) >= offset + request.limit:
                break
        page = rows[offset : offset + request.limit]
        return page, min(len(rows), TOTAL_COUNT_CAP), len(rows) > TOTAL_COUNT_CAP

    def _vector_scores(self, request: CandidateRequest, cache_id: str | None) -> Any:
        """返回本条游标链路的全量相似度，只在首个向量页执行点积。"""
        now = time.monotonic()
        binding = self._binding(request)
        if cache_id is not None:
            with self._vector_cache_lock:
                self._expire_vector_score_cache(now)
                entry = self._vector_score_cache.pop(cache_id, None)
                if entry is not None and entry.binding == binding:
                    self._vector_score_cache[cache_id] = _VectorScoreCacheEntry(
                        binding=entry.binding,
                        scores=entry.scores,
                        touched_at=now,
                    )
                    return entry.scores

        query_vector = self._embedder.embed([request.query])[0]
        scores = self._vectors @ query_vector
        if cache_id is not None:
            stored_at = time.monotonic()
            with self._vector_cache_lock:
                self._expire_vector_score_cache(stored_at)
                self._vector_score_cache[cache_id] = _VectorScoreCacheEntry(
                    binding=binding,
                    scores=scores,
                    touched_at=stored_at,
                )
                self._vector_score_cache.move_to_end(cache_id)
                while len(self._vector_score_cache) > _VECTOR_CURSOR_CACHE_MAX_ENTRIES:
                    self._vector_score_cache.popitem(last=False)
        return scores

    def _expire_vector_score_cache(self, now: float) -> None:
        expired = [
            cache_id
            for cache_id, entry in self._vector_score_cache.items()
            if now - entry.touched_at >= _VECTOR_CURSOR_CACHE_TTL_SECONDS
        ]
        for cache_id in expired:
            self._vector_score_cache.pop(cache_id, None)

    def _discard_vector_score_cache(self, cache_id: str) -> None:
        with self._vector_cache_lock:
            self._vector_score_cache.pop(cache_id, None)

    def _load_vectors(self) -> None:
        if self._vectors is not None or not self._vector_assets_ready():
            return
        import numpy as np

        vectors_path, ids_path = vector_asset_paths(self._release_dir or "")
        self._vectors = np.load(vectors_path, mmap_mode="r")
        with open(ids_path, encoding="utf-8") as handle:
            self._vector_ids = list(json.load(handle)["ids"])
        if len(self._vector_ids) != self._vectors.shape[0]:
            raise ConfigurationError(
                f"向量资产不一致：{self._vectors.shape[0]} 行向量对应 "
                f"{len(self._vector_ids)} 个标识。行序错位会让每条结果都指向别的切片"
            )

    def _chunks_by_id(
        self, chunk_ids: Sequence[str], filters: Sequence[FilterExpression]
    ) -> list[dict[str, Any]]:
        if not chunk_ids:
            return []
        clauses, params = self._conditions(filters, _CHUNK_FILTER_COLUMNS)
        facet_join = self._facet_join("'chunk'", "c.chunk_id")
        facet_select = f", {_FACET_SELECT.strip()}" if self._has_facets else ""
        placeholders = ",".join("?" * len(chunk_ids))
        where = " AND ".join([f"c.chunk_id IN ({placeholders})", *clauses])
        return self._fetch(
            f"SELECT {_CHUNK_COLUMNS.strip()}{facet_select}"
            f" FROM chunks c JOIN documents d ON c.document_id = d.document_id{facet_join}"
            f" WHERE {where}",
            (*chunk_ids, *params),
        )

    # -- 过滤下推（SEA-004）---------------------------------------------

    @staticmethod
    def _conditions(
        filters: Sequence[FilterExpression], columns: Mapping[str, _Column]
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for expression in filters:
            column = columns.get(expression.field)
            if column is None:
                raise ConfigurationError(
                    f"{expression.field} 过滤在 {SqliteSearchBackend.backend_id} 后端上不可用；"
                    "支持的维度见 index.backends.sqlite 的过滤登记表"
                )
            clause, values = _clause_for(expression, column)
            if expression.include_unknown:
                clause = f"({clause} OR {column.unknown_expr})"
            clauses.append(clause)
            params.extend(values)
        return clauses, params

    # -- 候选装配 -------------------------------------------------------

    def _chunk_candidate(
        self, row: Mapping[str, Any], *, channel: str = RECALL_KEYWORD
    ) -> ChunkCandidate:
        semantics = (
            SCORE_HIGHER_IS_BETTER if channel == RECALL_VECTOR else SCORE_LOWER_IS_BETTER
        )
        return ChunkCandidate(
            document_id=row["document_id"],
            revision_id=row["revision_id"],
            chunk_id=row["chunk_id"],
            recall_channels=(channel,),
            channel_scores=(ChannelScore(channel, float(row["score"]), semantics),),
            title=row.get("title"),
            section_path=row.get("heading_path"),
            snippet=row.get("snippet"),
            locator=Locator(
                page=row.get("page_start"),
                printed_page=row.get("printed_page_start"),
                line_start=row.get("line_start"),
                line_end=row.get("line_end"),
            ),
            source_id=row.get("facet_source_id"),
            source_kind=row.get("facet_source_kind"),
            repo_path=row.get("repo_path"),
            file_path=row.get("file_path"),
            manual_revision=row.get("facet_manual_revision"),
            authority_level=row.get("authority_level"),
            lifecycle_state=row.get("lifecycle_state"),
            license_status=row.get("license_status"),
            platforms=decode_platforms(row.get("facet_platforms")) or None,
            api_level_range=row.get("api_levels"),
            arkts_language_version=row.get("arkts_language_version"),
            sdk_version=row.get("facet_sdk_version"),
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
            match_text=row.get("embed_text"),
        )

    def _symbol_candidate(self, row: Mapping[str, Any]) -> SymbolCandidate:
        api_level = row.get("api_level")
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
            recall_channels=(RECALL_SYMBOL,),
            channel_scores=(
                ChannelScore(RECALL_SYMBOL, float(row["match_rank"]), SCORE_LOWER_IS_BETTER),
            ),
            title=row.get("qualified_name") or row.get("name"),
            section_path=row.get("qualified_name"),
            snippet=row.get("signature") or row.get("description"),
            locator=Locator(line_start=row.get("line_start"), line_end=row.get("line_end")),
            source_id=row.get("facet_source_id"),
            source_kind=row.get("facet_source_kind"),
            repo_path=row.get("repo_path"),
            file_path=row.get("file_path"),
            manual_revision=row.get("facet_manual_revision"),
            authority_level=row.get("authority_level"),
            lifecycle_state=row.get("lifecycle_state"),
            license_status=row.get("license_status"),
            platforms=decode_platforms(row.get("facet_platforms")) or None,
            api_level_range=str(api_level) if api_level is not None else None,
            arkts_language_version=row.get("arkts_language_version"),
            sdk_version=row.get("facet_sdk_version"),
            corpus_dialect=row.get("corpus_dialect"),
            version_status=row.get("version_status"),
            arkts_language_version_evidence=row.get("arkts_language_version_evidence"),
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
            # 符号召回匹配的是名称与限定名，判定就必须在同一批文本上做（SEA-016）。
            match_text=" ".join(
                part
                for part in (
                    row.get("name"),
                    row.get("qualified_name"),
                    row.get("signature"),
                    row.get("description"),
                )
                if part
            )
            or None,
        )

    # -- 执行 -----------------------------------------------------------

    def _fetch(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        with self._lock:
            cursor = self._conn.execute(sql, params)
            columns = [item[0] for item in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def _scalar(self, sql: str, params: tuple[Any, ...]) -> int:
        with self._lock:
            return int(self._conn.execute(sql, params).fetchone()[0])


def _read_only_uri(path: str) -> str:
    return f"file:{path.replace('?', '%3f').replace('#', '%23')}?mode=ro"


def _clause_for(expression: FilterExpression, column: _Column) -> tuple[str, list[Any]]:
    if expression.operator == OP_RANGE:
        parts: list[str] = []
        values: list[Any] = []
        if expression.lower is not None:
            parts.append(f"{column.value_expr} >= ?")
            values.append(expression.lower)
        if expression.upper is not None:
            parts.append(f"{column.value_expr} <= ?")
            values.append(expression.upper)
        return "(" + " AND ".join(parts) + ")", values
    if expression.operator == OP_ANY_OF and column.multi_value:
        parts = [f"{column.value_expr} LIKE ?" for _ in expression.values]
        return (
            "(" + " OR ".join(parts) + ")",
            [
                f"%{PLATFORM_SEPARATOR}{value}{PLATFORM_SEPARATOR}%"
                for value in expression.values
            ],
        )
    placeholders = ",".join("?" * len(expression.values))
    return f"{column.value_expr} IN ({placeholders})", list(expression.values)


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    return bool(value)
