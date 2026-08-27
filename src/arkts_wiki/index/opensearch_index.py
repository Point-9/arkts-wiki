"""把发布资产推送到 OpenSearch（DEC-009 / SEA-015）。

**索引的是发布 sidecar 里已经分析好的词项**，不是原文：分词必须只发生在一处，
否则 Python 侧的查询分析与集群侧的索引分析只能「尽量对齐」，而对不齐时没有任何告警。
详见 ``index/backends/opensearch.py`` 的模块说明。

派生索引与 SQLite sidecar 出自同一次构建、同一个 ``index_release_id``，
因此两个后端跑同一份评测集时比较的是同一批事实，分数才有可比性。
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Iterator, Mapping

from ..errors import ConfigurationError
from ..logging_setup import StageLogger
from .backends.opensearch import (
    chunk_document,
    chunk_index_mapping,
    symbol_document,
    symbol_index_mapping,
)
from .facets import (
    CHUNK_TERMS_TABLE,
    FACETS_TABLE,
    SYMBOL_TERMS_TABLE,
    decode_platforms,
    has_vector_assets,
    vector_asset_paths,
)

__all__ = ["OPENSEARCH_INDEXER_VERSION", "index_names", "push_release"]

OPENSEARCH_INDEXER_VERSION = "opensearch-indexer-1.0.0"

_BULK_BATCH = 500

_CHUNK_SQL = f"""
    SELECT c.chunk_id, c.document_id, c.revision_id, c.heading_path,
           c.line_start, c.line_end, c.page_start, c.printed_page_start,
           c.language, c.authority_level, c.corpus_dialect,
           c.snapshot_url, c.embed_text,
           substr(c.text, 1, 160) AS snippet,
           d.title, d.doc_type, d.file_path, d.repo_path, d.upstream_url,
           d.upstream_url_status, d.source_commit, d.source_commit_committed_at,
           d.version_status, d.api_levels AS api_level_range,
           d.arkts_language_version, d.is_primary,
           d.dedup_cluster_id, d.lifecycle_state, d.translation_of, d.license_status,
           d.fetched_at, d.indexed_at, d.edited_at, d.last_checked_at,
           f.platforms AS platforms_raw, f.source_id, f.source_kind,
           f.manual_revision, f.sdk_version, f.published_at,
           f.api_level_min, f.api_level_max,
           t.tokens
    FROM chunks c
    JOIN documents d ON c.document_id = d.document_id
    JOIN facetsdb.{CHUNK_TERMS_TABLE} t ON t.chunk_id = c.chunk_id
    LEFT JOIN facetsdb.{FACETS_TABLE} f
           ON f.result_kind = 'chunk' AND f.primary_id = c.chunk_id
"""

_SYMBOL_SQL = f"""
    SELECT s.symbol_id, s.name, s.qualified_name, s.kind, s.signature, s.description,
           s.api_level AS api_level_range, s.runtime_flavor, s.arkts_language_version,
           s.arkts_language_version_evidence, s.version_status, s.extraction_mode,
           s.symbol_confidence, s.authority_level, s.corpus_dialect,
           s.repo_path, s.file_path, s.line_start, s.line_end,
           s.snapshot_url, s.upstream_url,
           d.document_id, d.revision_id, d.doc_type, d.lifecycle_state,
           d.license_status, d.dedup_cluster_id, d.is_primary, d.source_commit,
           d.source_commit_committed_at, d.upstream_url_status,
           d.fetched_at, d.indexed_at, d.edited_at, d.last_checked_at,
           f.platforms AS platforms_raw, f.source_id, f.source_kind,
           f.manual_revision, f.sdk_version, f.published_at,
           f.api_level_min, f.api_level_max,
           t.tokens
    FROM symbols s
    JOIN facetsdb.{SYMBOL_TERMS_TABLE} t ON t.symbol_id = s.symbol_id
    LEFT JOIN documents d
           ON d.repo_path = s.repo_path AND d.file_path = s.file_path
    LEFT JOIN facetsdb.{FACETS_TABLE} f
           ON f.result_kind = 'symbol' AND f.primary_id = s.symbol_id
"""


def index_names(release_id: str) -> tuple[str, str]:
    """索引名带发布号：新旧发布共存才谈得上原子切换与回滚（§3.4）。"""
    slug = release_id.replace("_", "-").lower()
    return f"arkts-chunks-{slug}", f"arkts-symbols-{slug}"


def push_release(
    client: Any,
    *,
    db_path: str,
    release_dir: str,
    release_id: str,
    recreate: bool = True,
) -> dict[str, Any]:
    manifest = _manifest(release_dir)
    dimension = ((manifest.get("embedding_profile") or {}).get("dimension")) or None
    vectors, vector_index = _load_vectors(release_dir)
    if vectors is None:
        dimension = None

    chunk_index, symbol_index = index_names(release_id)
    if recreate:
        for name in (chunk_index, symbol_index):
            if client.indices.exists(index=name):
                client.indices.delete(index=name)
        client.indices.create(index=chunk_index, body=chunk_index_mapping(dimension))
        client.indices.create(index=symbol_index, body=symbol_index_mapping())

    log = StageLogger("index.opensearch")
    connection = _connect(db_path, release_dir)
    counts = {"chunks": 0, "symbols": 0}
    try:
        for batch in _batches(_rows(connection, _CHUNK_SQL)):
            actions: list[dict[str, Any]] = []
            for row in batch:
                vector = None
                if vectors is not None and row["chunk_id"] in vector_index:
                    # numpy 的 float32 不是 JSON 可序列化类型，必须转成 Python float。
                    vector = vectors[vector_index[row["chunk_id"]]].tolist()
                actions.append({"index": {"_index": chunk_index, "_id": row["chunk_id"]}})
                actions.append(chunk_document(_normalize(row), row["tokens"], vector))
            _bulk(client, actions)
            counts["chunks"] += len(batch)
            log.info("opensearch_chunks_indexed", indexed=counts["chunks"])
        for batch in _batches(_rows(connection, _SYMBOL_SQL)):
            actions = []
            for row in batch:
                actions.append({"index": {"_index": symbol_index, "_id": row["symbol_id"]}})
                actions.append(symbol_document(_normalize(row), row["tokens"]))
            _bulk(client, actions)
            counts["symbols"] += len(batch)
    finally:
        connection.close()

    for name in (chunk_index, symbol_index):
        client.indices.refresh(index=name)
    return {
        "indexer_version": OPENSEARCH_INDEXER_VERSION,
        "release_id": release_id,
        "chunk_index": chunk_index,
        "symbol_index": symbol_index,
        "dimension": dimension,
        "counts": counts,
    }


def _bulk(client: Any, actions: list[dict[str, Any]]) -> None:
    if not actions:
        return
    body = "\n".join(json.dumps(item, ensure_ascii=False) for item in actions) + "\n"
    response = client.bulk(body=body)
    if response.get("errors"):
        # 静默丢弃失败文档会让索引悄悄少一批内容，而计数看起来完全正常。
        failed = [
            item["index"]
            for item in response["items"]
            if item.get("index", {}).get("error")
        ]
        raise ConfigurationError(f"OpenSearch 批量写入失败 {len(failed)} 条: {failed[:3]}")


def _normalize(row: Mapping[str, Any]) -> dict[str, Any]:
    payload = dict(row)
    payload["platforms"] = list(decode_platforms(row.get("platforms_raw")))
    payload["is_primary"] = None if row.get("is_primary") is None else bool(row["is_primary"])
    level = row.get("api_level_range")
    payload["api_level_range"] = None if level is None else str(level)
    return payload


def _connect(db_path: str, release_dir: str) -> sqlite3.Connection:
    facets = os.path.join(release_dir, "facets.db")
    if not os.path.exists(facets):
        raise ConfigurationError(f"发布缺少派生索引资产: {facets}")
    connection = sqlite3.connect(_read_only_uri(os.path.abspath(db_path)), uri=True)
    connection.execute(
        "ATTACH DATABASE ? AS facetsdb", (_read_only_uri(os.path.abspath(facets)),)
    )
    return connection


def _rows(connection: sqlite3.Connection, sql: str) -> Iterator[dict[str, Any]]:
    cursor = connection.execute(sql)
    columns = [item[0] for item in cursor.description]
    for row in cursor:
        yield dict(zip(columns, row))


def _batches(rows: Iterator[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    batch: list[dict[str, Any]] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= _BULK_BATCH:
            yield batch
            batch = []
    if batch:
        yield batch


def _load_vectors(release_dir: str) -> tuple[Any, dict[str, int]]:
    if not has_vector_assets(release_dir):
        return None, {}
    import numpy as np

    vectors_path, ids_path = vector_asset_paths(release_dir)
    matrix = np.load(vectors_path, mmap_mode="r")
    with open(ids_path, encoding="utf-8") as handle:
        ids = json.load(handle)["ids"]
    return matrix, {chunk_id: index for index, chunk_id in enumerate(ids)}


def _manifest(release_dir: str) -> dict[str, Any]:
    path = os.path.join(release_dir, "manifest.json")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _read_only_uri(path: str) -> str:
    return f"file:{path.replace('?', '%3f').replace('#', '%23')}?mode=ro"
