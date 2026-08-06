"""SQLite + FTS5 检索后端（M0，ADR-003 / DEC-009）。

召回逻辑在重构时与重构前的实现逐字对齐（相同的 MATCH 构造、相同的 JOIN 结构、
相同的 ``ORDER BY``），差异仅限于 SELECT 出更多字段以满足附录 F 契约——
多取列不改变命中集合与顺序。等价性已在同一数据库上逐条验证并关闭，
结论见 ARCHITECTURE.md §9.3。

排序改动（SEA-010 权威分档）不在本层：后端只负责召回与打分，
排序与契约装配属于 L5，见 ``service/search.py``。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Mapping

from ...analysis import analyze_terms
from ...errors import ConfigurationError
from .base import RECALL_KEYWORD, RECALL_SYMBOL, Candidate, SearchBackend, SearchFilters

__all__ = ["SqliteSearchBackend", "build_fts_query"]

# 过滤维度 -> (表别名, 列名)。仅登记知识层确实存在的列。
_CHUNK_FILTER_COLUMNS: dict[str, str] = {
    "language": "c.language",
    "authority_level": "c.authority_level",
    "corpus_dialect": "c.corpus_dialect",
    "doc_type": "d.doc_type",
    "lifecycle_state": "d.lifecycle_state",
    "license_statuses": "d.license_status",
}

_SYMBOL_FILTER_COLUMNS: dict[str, str] = {
    "authority_level": "s.authority_level",
    "corpus_dialect": "s.corpus_dialect",
    "license_statuses": "d.license_status",
}

_CHUNK_COLUMNS = """
        c.chunk_id, c.document_id, c.revision_id, c.snapshot_id, c.heading_path,
        c.section_title, c.locator, c.printed_locator, c.line_start, c.line_end,
        c.page_start, c.page_end, c.printed_page_start, c.printed_page_end,
        c.language, c.authority_level, c.corpus_dialect, c.source_format,
        c.snapshot_url, c.chars, c.text AS text, c.embed_text AS embed_text,
        substr(c.text, 1, 160) AS snippet,
        d.title, d.doc_type, d.file_path, d.repo_path, d.upstream_url,
        d.upstream_url_status, d.source_commit, d.source_commit_committed_at,
        d.version_status, d.api_levels, d.arkts_language_version, d.is_primary,
        d.dedup_cluster_id, d.lifecycle_state, d.translation_of, d.license_status,
        d.fetched_at, d.indexed_at, d.edited_at, d.last_checked_at
"""

_SYMBOL_COLUMNS = """
        s.symbol_id, s.name, s.qualified_name, s.kind, s.signature, s.since,
        s.api_level, s.runtime_flavor, s.arkts_language_version, s.deprecated_since,
        s.arkts_language_version_evidence,
        s.use_instead, s.version_status, s.extraction_mode, s.symbol_confidence,
        s.authority_level, s.corpus_dialect, s.repo_path, s.file_path,
        s.line_start, s.line_end, s.snapshot_url, s.upstream_url, s.description,
        d.document_id, d.revision_id, d.title, d.doc_type, d.lifecycle_state,
        d.license_status, d.dedup_cluster_id, d.is_primary, d.source_commit,
        d.source_commit_committed_at, d.upstream_url_status, d.fetched_at,
        d.indexed_at, d.edited_at, d.last_checked_at
"""


def build_fts_query(text: str) -> str | None:
    """构造 trigram 的 MATCH 表达式。

    trigram 把 MATCH 当作子串匹配，整句查询几乎不会命中；
    因此拆为多个短语并以 AND 组合，并丢弃长度不足的词项。
    """
    terms = analyze_terms(text)
    if not terms:
        # 整串本身够长时退化为单短语查询，避免无空格的长查询直接返回空。
        terms = [text] if len(text) >= 3 else []
    if not terms:
        return None
    return " AND ".join('"' + term.replace('"', '""') + '"' for term in terms)


class SqliteSearchBackend(SearchBackend):
    """只读打开知识库/发布库并执行召回。"""

    backend_id = "sqlite-fts5-trigram"

    def __init__(
        self,
        db_path: str,
        *,
        release_id: str | None = None,
        knowledge_snapshot_id: str | None = None,
    ) -> None:
        if not os.path.exists(db_path):
            raise ConfigurationError(f"检索库不存在: {db_path}")
        self._db_path = os.path.abspath(db_path)
        # 以只读方式连接：检索路径不得写库（NFR-SEC / §4.9 只读保证）。
        uri = f"file:{self._db_path.replace('?', '%3f').replace('#', '%23')}?mode=ro"
        self._conn = sqlite3.connect(uri, uri=True)
        self._release_id = release_id or os.path.basename(os.path.dirname(self._db_path))
        self._snapshot_id = knowledge_snapshot_id

    def close(self) -> None:
        self._conn.close()

    def release_info(self) -> Mapping[str, Any]:
        return {
            "backend_id": self.backend_id,
            "index_release_id": self._release_id,
            "knowledge_snapshot_id": self._snapshot_id,
            "db_path": self._db_path,
        }

    @staticmethod
    def _conditions(
        filters: SearchFilters, columns: Mapping[str, str]
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for name, value in filters.as_dict().items():
            column = columns.get(name)
            if column is None:
                raise ConfigurationError(
                    f"{name} 过滤在 {SqliteSearchBackend.backend_id} 后端上不可用；"
                    "支持的维度见 index.backends.sqlite 的过滤登记表"
                )
            clauses.append(f"{column} = ?")
            params.append(value)
        if filters.license_statuses is not None:
            column = columns.get("license_statuses")
            if column is None:
                raise ConfigurationError(
                    "授权闸门在当前通道上不可用；宁可报错也不能静默放行（LIC-002）"
                )
            if not filters.license_statuses:
                # 空白名单意为“任何内容都不允许”，必须归为恒假，
                # 不得因为 IN () 是非法 SQL 而退化成不过滤。
                clauses.append("1 = 0")
            else:
                placeholders = ",".join("?" * len(filters.license_statuses))
                clauses.append(f"{column} IN ({placeholders})")
                params.extend(filters.license_statuses)
        return clauses, params

    def keyword_search(
        self, query: str, limit: int, filters: SearchFilters
    ) -> list[Candidate]:
        match_query = build_fts_query(query)
        if match_query is None:
            return []
        clauses, params = self._conditions(filters, _CHUNK_FILTER_COLUMNS)
        join_on = " AND ".join(["c.chunk_id = f.chunk_id", *clauses])
        sql = f"""
            SELECT {_CHUNK_COLUMNS.strip()}, bm25(chunks_fts) AS score
            FROM chunks_fts f
            JOIN chunks c ON {join_on}
            JOIN documents d ON c.document_id = d.document_id
            WHERE chunks_fts MATCH ?
            ORDER BY score
            LIMIT ?
        """
        rows = self._fetch(sql, (*params, match_query, limit))
        return [
            Candidate(
                key=row["chunk_id"],
                channel=RECALL_KEYWORD,
                score=float(row["score"]),
                fields=row,
            )
            for row in rows
        ]

    def symbol_search(
        self, query: str, limit: int, filters: SearchFilters
    ) -> list[Candidate]:
        """符号召回。

        与文档表的 ``LEFT JOIN`` 不会改变命中条数：``document_id`` 由
        ``identity.document_id(repo_path, file_path)`` 生成，
        故 ``documents`` 在 ``(repo_path, file_path)`` 上天然唯一。
        这一点是等价性的前提——若该键可重复，连接会静默复制符号行并抬高命中率。
        """
        clauses, params = self._conditions(filters, _SYMBOL_FILTER_COLUMNS)
        where = " AND ".join(
            ["(s.name = ? OR s.qualified_name = ? OR s.name LIKE ?)", *clauses]
        )
        sql = f"""
            SELECT {_SYMBOL_COLUMNS.strip()},
                   CASE WHEN s.name = ? THEN 0
                        WHEN s.qualified_name = ? THEN 1
                        WHEN s.name LIKE ? THEN 2
                        ELSE 3 END AS match_rank
            FROM symbols s
            LEFT JOIN documents d
                   ON d.repo_path = s.repo_path AND d.file_path = s.file_path
            WHERE {where}            ORDER BY match_rank,
                     CASE s.authority_level WHEN 'A' THEN 0 WHEN 'B' THEN 1
                          WHEN 'C' THEN 2 WHEN 'D' THEN 3 ELSE 4 END,
                     s.symbol_confidence DESC,
                     COALESCE(s.api_level, 0) DESC
            LIMIT ?
        """
        like = f"{query}%"
        rows = self._fetch(sql, (query, query, like, query, query, like, *params, limit))
        return [
            Candidate(
                key=row["symbol_id"],
                channel=RECALL_SYMBOL,
                score=float(row["match_rank"]),
                fields=row,
            )
            for row in rows
        ]

    def _fetch(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        cursor = self._conn.execute(sql, params)
        columns = [item[0] for item in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
