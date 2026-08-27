"""SQLite 后端 v2 适配（ARCHITECTURE §8 / SEA-004 / SEA-017）。

验证三件事：

1. SEA-004 的七个核心过滤器确实**下推到 SQL**并改变命中集合，
   而不是被接受后悄悄忽略；
2. 未挂载派生 facet 时能力声明如实缩减，请求平台过滤会得到显式错误；
3. 游标绑定发布/查询/过滤/通道，跨请求复用必须失败而不是返回错位的页。
"""

from __future__ import annotations

import json
import sqlite3

import numpy as np
import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.index.backends.base import (
    OP_ANY_OF,
    OP_IN,
    OP_RANGE,
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    RECALL_VECTOR,
    RELATION_EQ,
    CandidateRequest,
    FilterExpression,
)
from arkts_wiki.index.backends.sqlite import SqliteSearchBackend
from arkts_wiki.index.facets import FACETS_DDL, FACETS_TABLE, encode_platforms
from arkts_wiki.knowledge.store import SqliteKnowledgeStore

RELEASE = "rel-backend-test"
REPO = "official/demo/docs"
TEXT = "状态管理 装饰器 说明"


def _document(document_id: str, **overrides) -> dict:
    record = {
        "document_id": document_id,
        "revision_id": f"rev-{document_id}",
        "repo_path": REPO,
        "file_path": f"{document_id}.md",
        "snapshot_url": f"/d/{document_id}",
        "title": f"文档 {document_id}",
        "doc_type": "howto",
        "lifecycle_state": "active",
        "arkts_language_version": "1.1",
        "version_status": "explicit",
        "license_status": "approved",
        "upstream_url": "https://example.invalid/d",
        "upstream_url_status": "resolved",
        "source_commit": "abc",
        "source_commit_committed_at": "2026-01-01T00:00:00+08:00",
        "fetched_at": "2026-01-02T00:00:00+08:00",
    }
    record.update(overrides)
    return record


def _chunk(document_id: str, **overrides) -> dict:
    record = {
        "chunk_id": f"chunk-{document_id}",
        "document_id": document_id,
        "revision_id": f"rev-{document_id}",
        "text": TEXT,
        "embed_text": TEXT,
        "snapshot_url": f"/c/{document_id}",
        "language": "zh-cn",
        "authority_level": "A",
        "corpus_dialect": "openharmony",
        "line_start": 1,
        "line_end": 5,
    }
    record.update(overrides)
    return record


@pytest.fixture(scope="module")
def paths(tmp_path_factory):
    root = tmp_path_factory.mktemp("backend")
    db_path = str(root / "knowledge.db")
    chunks = [
        _chunk("oh"),
        _chunk("hm", language="en", corpus_dialect="harmonyos"),
        _chunk("na", authority_level="C"),
    ]
    with SqliteKnowledgeStore(db_path, create=True) as store:
        store.upsert(
            "documents",
            [
                _document("oh"),
                _document("hm", doc_type="tutorial", arkts_language_version="1.2"),
                _document("na", arkts_language_version=None, version_status="unknown"),
            ],
        )
        store.upsert("chunks", chunks)
        store.sync_chunk_index(chunks)
        store.upsert(
            "symbols",
            [
                {
                    "symbol_id": "sym-1",
                    "repo_path": REPO,
                    "file_path": "oh.md",
                    "name": "State",
                    "kind": "annotation",
                    "api_level": 12,
                    "arkts_language_version": "1.1",
                    "version_status": "explicit",
                    "authority_level": "A",
                    "extraction_mode": "declaration",
                    "symbol_confidence": 1.0,
                    "snapshot_url": "/s/sym-1",
                }
            ],
        )
        store.commit()

    facets_path = str(root / "facets.db")
    connection = sqlite3.connect(facets_path)
    connection.executescript(FACETS_DDL)
    rows = [
        ("chunk", "chunk-oh", encode_platforms(["openharmony"]), 12, 12, "2026-01-01"),
        ("chunk", "chunk-hm", encode_platforms(["harmonyos"]), 18, 18, "2026-02-01"),
        ("chunk", "chunk-na", encode_platforms(["unknown"]), None, None, None),
        ("symbol", "sym-1", encode_platforms(["openharmony", "arkui_x"]), 12, 12, "2026-01-01"),
    ]
    connection.executemany(
        f"INSERT INTO {FACETS_TABLE}"
        " (result_kind, primary_id, platforms, api_level_min, api_level_max, published_at,"
        "  source_id, source_kind)"
        " VALUES (?,?,?,?,?,?, 'demo_docs', 'git')",
        rows,
    )
    connection.commit()
    connection.close()
    return db_path, facets_path


@pytest.fixture()
def backend(paths):
    db_path, facets_path = paths
    handle = SqliteSearchBackend(db_path, release_id=RELEASE, facets_path=facets_path)
    yield handle
    handle.close()


class CountingEmbedder:
    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        return np.repeat(
            np.asarray([[1.0, 0.0, 0.0]], dtype="float32"),
            len(texts),
            axis=0,
        )


@pytest.fixture()
def vector_backend(paths, tmp_path):
    db_path, facets_path = paths
    release_dir = tmp_path / "release"
    release_dir.mkdir()
    np.save(
        release_dir / "vectors.npy",
        np.asarray(
            [
                [1.0, 0.0, 0.0],
                [0.8, 0.6, 0.0],
                [0.6, 0.8, 0.0],
            ],
            dtype="float32",
        ),
    )
    (release_dir / "vector_ids.json").write_text(
        json.dumps({"ids": ["chunk-oh", "chunk-hm", "chunk-na"]}),
        encoding="utf-8",
    )
    embedder = CountingEmbedder()
    handle = SqliteSearchBackend(
        db_path,
        release_id=RELEASE,
        facets_path=facets_path,
        release_dir=str(release_dir),
        embedder=embedder,
    )
    yield handle, embedder
    handle.close()


def _request(**overrides) -> CandidateRequest:
    payload = {
        "index_release_id": RELEASE,
        "query": TEXT,
        "channels": (RECALL_KEYWORD,),
        "limit": 10,
    }
    payload.update(overrides)
    return CandidateRequest(**payload)


def _ids(page) -> list[str]:
    return sorted(item.primary_id for item in page.candidates)


class TestCapabilities:
    def test_declares_backend_contract_version(self, backend):
        # 2.1.0 相对 2.0.0 只增不改：新增 term_statistics() 与 CandidateRequest.required_terms，
        # 两者都有默认值，旧实现无需改动即可继续满足契约。
        assert backend.capabilities().backend_contract_version == "search-backend-2.1.0"

    def test_declares_score_semantics_per_channel(self, backend):
        semantics = backend.capabilities().score_semantics_by_channel
        assert semantics[RECALL_KEYWORD] == "lower_is_better"

    def test_all_seven_core_filters_are_available_with_facets(self, backend):
        from arkts_wiki.service.capabilities import CORE_FILTER_FIELDS

        declared = {item.field for item in backend.capabilities().filters}
        assert set(CORE_FILTER_FIELDS) <= declared

    def test_facet_backed_filters_disappear_without_the_sidecar(self, paths):
        """没有派生资产就没有平台过滤——不得声明后返回未过滤结果。"""
        db_path, _ = paths
        bare = SqliteSearchBackend(db_path, release_id=RELEASE)
        try:
            declared = {item.field for item in bare.capabilities().filters}
            assert "platform" not in declared and "published_at" not in declared
            with pytest.raises(ConfigurationError, match="platform"):
                bare.search(
                    _request(
                        filters=(
                            FilterExpression("platform", OP_ANY_OF, ("openharmony",)),
                        )
                    )
                )
        finally:
            bare.close()

    def test_native_hybrid_is_refused(self, backend):
        with pytest.raises(ConfigurationError, match="原生混合"):
            backend.search(_request(execution_mode="native_hybrid"))

    def test_unsupported_channel_is_refused(self, backend):
        with pytest.raises(ConfigurationError, match="vector"):
            backend.search(_request(channels=("vector",)))


class TestCoreFilters:
    """SEA-004：七个核心过滤维度必须真正下推。"""

    def test_unfiltered_baseline(self, backend):
        assert _ids(backend.search(_request())) == ["chunk-hm", "chunk-na", "chunk-oh"]

    def test_platform_any_of(self, backend):
        page = backend.search(
            _request(filters=(FilterExpression("platform", OP_ANY_OF, ("harmonyos",)),))
        )
        assert _ids(page) == ["chunk-hm"]

    def test_platform_prefix_is_not_a_match(self, backend):
        """分隔符包裹使 harmonyos 不会命中 harmonyos_next 之类的取值。"""
        page = backend.search(
            _request(filters=(FilterExpression("platform", OP_ANY_OF, ("harmony",)),))
        )
        assert page.candidates == ()

    def test_api_level_range(self, backend):
        page = backend.search(
            _request(filters=(FilterExpression("api_level", OP_RANGE, lower=15),))
        )
        assert _ids(page) == ["chunk-hm"]

    def test_language(self, backend):
        page = backend.search(
            _request(filters=(FilterExpression("language", OP_IN, ("en",)),))
        )
        assert _ids(page) == ["chunk-hm"]

    def test_doc_type(self, backend):
        page = backend.search(
            _request(filters=(FilterExpression("doc_type", OP_IN, ("tutorial",)),))
        )
        assert _ids(page) == ["chunk-hm"]

    def test_authority_level(self, backend):
        page = backend.search(
            _request(filters=(FilterExpression("authority_level", OP_IN, ("C",)),))
        )
        assert _ids(page) == ["chunk-na"]

    def test_lifecycle_state(self, backend):
        page = backend.search(
            _request(filters=(FilterExpression("lifecycle_state", OP_IN, ("archived",)),))
        )
        assert page.candidates == ()

    def test_published_at_range(self, backend):
        page = backend.search(
            _request(filters=(FilterExpression("published_at", OP_RANGE, lower="2026-01-15"),))
        )
        assert _ids(page) == ["chunk-hm"]

    def test_filters_compose_with_and(self, backend):
        page = backend.search(
            _request(
                filters=(
                    FilterExpression("platform", OP_ANY_OF, ("harmonyos",)),
                    FilterExpression("language", OP_IN, ("zh-cn",)),
                )
            )
        )
        assert page.candidates == ()


class TestUnknownPolicy:
    """§9.2：严格版本过滤默认排除 explicit_unparsed / unknown。"""

    def test_unknown_version_is_excluded_by_default(self, backend):
        page = backend.search(
            _request(
                filters=(FilterExpression("arkts_language_version", OP_IN, ("1.1", "1.2")),)
            )
        )
        assert _ids(page) == ["chunk-hm", "chunk-oh"]

    def test_unknown_version_can_be_explicitly_included(self, backend):
        page = backend.search(
            _request(
                filters=(
                    FilterExpression(
                        "arkts_language_version",
                        OP_IN,
                        ("1.1", "1.2"),
                        include_unknown=True,
                    ),
                )
            )
        )
        assert _ids(page) == ["chunk-hm", "chunk-na", "chunk-oh"]

    def test_unknown_platform_is_excluded_by_default(self, backend):
        page = backend.search(
            _request(
                filters=(
                    FilterExpression("platform", OP_ANY_OF, ("openharmony", "harmonyos")),
                )
            )
        )
        assert _ids(page) == ["chunk-hm", "chunk-oh"]


class TestPaging:
    def test_cursor_advances_and_terminates(self, backend):
        first = backend.search(_request(limit=2))
        assert first.backend_has_more is True and first.next_cursor
        second = backend.search(_request(limit=2, cursor=first.next_cursor))
        assert second.backend_has_more is False and second.next_cursor is None
        assert set(_ids(first)) | set(_ids(second)) == {"chunk-oh", "chunk-hm", "chunk-na"}

    def test_totals_are_exact_below_the_cap(self, backend):
        page = backend.search(_request(limit=2))
        assert (page.total_candidates, page.total_candidates_relation) == (3, RELATION_EQ)

    def test_cursor_is_bound_to_the_request(self, backend):
        cursor = backend.search(_request(limit=2)).next_cursor
        with pytest.raises(ConfigurationError, match="游标与当前请求不匹配"):
            backend.search(_request(limit=2, query="别的查询", cursor=cursor))

    def test_cursor_is_bound_to_the_filters(self, backend):
        cursor = backend.search(_request(limit=2)).next_cursor
        with pytest.raises(ConfigurationError, match="游标与当前请求不匹配"):
            backend.search(
                _request(
                    limit=2,
                    cursor=cursor,
                    filters=(FilterExpression("language", OP_IN, ("zh-cn",)),),
                )
            )


class TestVectorPaging:
    def test_cursor_chain_reuses_embedding_and_full_matrix_scores(self, vector_backend):
        backend, embedder = vector_backend
        request = _request(channels=(RECALL_VECTOR,), limit=1)

        first = backend.search(request)
        second = backend.search(_request(
            channels=(RECALL_VECTOR,), limit=1, cursor=first.next_cursor
        ))
        third = backend.search(_request(
            channels=(RECALL_VECTOR,), limit=1, cursor=second.next_cursor
        ))

        assert embedder.calls == 1
        assert first.backend_has_more is True
        assert second.backend_has_more is True
        assert third.backend_has_more is False
        assert {
            item.primary_id
            for page in (first, second, third)
            for item in page.candidates
        } == {"chunk-oh", "chunk-hm", "chunk-na"}
        assert backend._vector_score_cache == {}

    def test_independent_searches_do_not_share_vector_scores(self, vector_backend):
        backend, embedder = vector_backend
        request = _request(channels=(RECALL_VECTOR,), limit=1)

        first = backend.search(request)
        second = backend.search(request)

        assert embedder.calls == 2
        assert first.next_cursor != second.next_cursor
        assert len(backend._vector_score_cache) == 2

    def test_abandoned_cursor_chains_are_lru_bounded(self, vector_backend):
        backend, embedder = vector_backend
        request = _request(channels=(RECALL_VECTOR,), limit=1)

        for _ in range(12):
            assert backend.search(request).backend_has_more is True

        assert embedder.calls == 12
        assert len(backend._vector_score_cache) == 8

    def test_expired_cursor_chain_recomputes_safely(
        self, vector_backend, monkeypatch
    ):
        backend, embedder = vector_backend
        request = _request(channels=(RECALL_VECTOR,), limit=1)
        first = backend.search(request)
        monkeypatch.setattr(
            "arkts_wiki.index.backends.sqlite._VECTOR_CURSOR_CACHE_TTL_SECONDS",
            0.0,
        )

        second = backend.search(
            _request(channels=(RECALL_VECTOR,), limit=1, cursor=first.next_cursor)
        )

        assert embedder.calls == 2
        assert second.candidates


class TestSymbolChannel:
    def test_exact_match_ranks_first(self, backend):
        page = backend.search(_request(query="State", channels=(RECALL_SYMBOL,)))
        assert _ids(page) == ["sym-1"]
        assert page.candidates[0].channel_scores[0].raw_score == 0.0

    def test_exact_anchors_extend_the_match_set(self, backend):
        page = backend.search(
            _request(query="不存在的名字", channels=(RECALL_SYMBOL,), exact_anchors=("State",))
        )
        assert _ids(page) == ["sym-1"]

    def test_symbol_candidate_carries_extraction_facts(self, backend):
        candidate = backend.search(
            _request(query="State", channels=(RECALL_SYMBOL,))
        ).candidates[0]
        assert candidate.extraction_mode == "declaration"
        assert candidate.symbol_confidence == 1.0
        assert candidate.platforms == ("openharmony", "arkui_x")


class TestReadOnly:
    def test_connection_refuses_writes(self, backend, paths):
        """检索路径不得写库（§4.9）。"""
        with pytest.raises(sqlite3.OperationalError):
            backend._conn.execute("DELETE FROM documents")

    def test_search_works_from_another_thread(self, backend):
        """FastAPI 把同步端点放在线程池执行，每个请求未必落在同一线程。

        默认的同线程检查会让 HTTP 服务直接报错，而这一点在单线程的 CLI 与
        单测里永远不会暴露——实测就是在端到端冒烟时才发现的。
        """
        import threading

        outcome: list[object] = []

        def run() -> None:
            try:
                outcome.append(len(backend.search(_request()).candidates))
            except Exception as exc:  # noqa: BLE001 - 线程内异常必须带回主线程
                outcome.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        worker.join()
        assert outcome == [3]

    def test_missing_facets_path_fails_loudly(self, paths):
        db_path, _ = paths
        with pytest.raises(ConfigurationError, match="派生检索资产不存在"):
            SqliteSearchBackend(db_path, release_id=RELEASE, facets_path=db_path + ".nope")

    def test_missing_db_fails_loudly(self, tmp_path):
        with pytest.raises(ConfigurationError, match="检索库不存在"):
            SqliteSearchBackend(str(tmp_path / "nope.db"))
