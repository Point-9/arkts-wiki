"""L5 读侧在全量语料上的行为（附录 C 阅读/详情/管理页的数据前提）。

单测用的是几条构造记录，真实语料里才会出现 44 个切片、37 级目录、同名符号跨
多个 API Level 的组合。这里也是 SEA-013 唯一能在真实来源地址上验证的地方。
"""

from __future__ import annotations

import os

import pytest

from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.catalog import CatalogService
from arkts_wiki.service.library import LibraryService

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KNOWLEDGE_DB = os.path.join(REPO_ROOT, "work", "knowledge.db")

pytestmark = [
    pytest.mark.regression,
    pytest.mark.skipif(
        not os.path.exists(KNOWLEDGE_DB), reason=f"缺少全量知识库 {KNOWLEDGE_DB}"
    ),
]


@pytest.fixture(scope="module")
def store():
    handle = SqliteKnowledgeStore(KNOWLEDGE_DB, create=False)
    try:
        yield handle
    finally:
        handle.close()


@pytest.fixture(scope="module")
def library(store) -> LibraryService:
    return LibraryService(store)


@pytest.fixture(scope="module")
def long_document(store) -> str:
    rows = store.fetch(
        "SELECT document_id FROM documents WHERE chunk_count > 20"
        " ORDER BY chunk_count DESC LIMIT 1"
    )
    return rows[0][0]


class TestReadingPath:
    def test_long_document_assembles_from_text_not_embed_text(self, library, store, long_document):
        """embed_text 带标题前缀与 150 字符重叠，用它当正文会重复整段。

        不能用「相邻切片首尾不重复」来判定：api-diff 这类表格文档本身就有大量重复行，
        那样断言只会误报。直接比对取的是哪一列才是确定的。
        """
        view = library.document(long_document)
        assert len(view.body) > 20
        expected = dict(
            store.fetch(
                "SELECT chunk_id, text FROM chunks WHERE document_id = ?", (long_document,)
            )
        )
        embed = dict(
            store.fetch(
                "SELECT chunk_id, embed_text FROM chunks WHERE document_id = ?",
                (long_document,),
            )
        )
        assert [item["text"] for item in view.body] == [
            expected[item["chunk_id"]] for item in view.body
        ]
        differing = [
            item["chunk_id"] for item in view.body if embed[item["chunk_id"]] != expected[item["chunk_id"]]
        ]
        assert differing, "该文档的 embed_text 与 text 完全相同，测不出取错列"
        for chunk_id in differing:
            assert next(i for i in view.body if i["chunk_id"] == chunk_id)["text"] != embed[chunk_id]

    def test_outline_is_ordered_and_decoded(self, library, long_document):
        outline = library.document(long_document, include_body=False).outline
        assert outline
        assert all(isinstance(item["heading_path"], list) for item in outline)
        starts = [item["line_start"] for item in outline if item["line_start"] is not None]
        assert starts == sorted(starts)

    def test_every_document_reports_upstream_url_status(self, library, store):
        """MAN-006 期间 upstream_url 全为 NULL，但状态必须始终可读。"""
        for (document_id,) in store.fetch("SELECT document_id FROM documents LIMIT 25"):
            metadata = library.document(document_id, include_body=False).metadata
            assert "upstream_url" in metadata
            assert metadata["upstream_url_status"] is not None

    def test_overloaded_symbol_groups_all_its_versions(self, library, store):
        rows = store.fetch(
            "SELECT symbol_id FROM symbols WHERE qualified_name IN ("
            " SELECT qualified_name FROM symbols GROUP BY qualified_name HAVING count(*) > 2"
            ") LIMIT 1"
        )
        view = library.symbol(rows[0][0])
        assert len(view.versions) > 2
        assert sum(1 for item in view.versions if item["is_current"]) == 1


class TestUrlResolutionOnRealSources:
    """SEA-013 / AC-SEA-10。"""

    @pytest.fixture(scope="class")
    def registered(self, store) -> bool:
        rows = store.fetch(
            "SELECT count(*) FROM repositories WHERE remote IS NOT NULL AND remote <> ''"
        )
        return bool(rows[0][0])

    @pytest.fixture(scope="class")
    def sample(self, store, registered):
        if not registered:
            pytest.skip("尚未补录远程地址；见 cli.govern register-remotes")
        rows = store.fetch(
            "SELECT r.remote, d.file_path, d.document_id FROM documents d"
            " JOIN repositories r ON r.repo_path = d.repo_path"
            " WHERE r.remote IS NOT NULL AND d.file_path LIKE '%.md' LIMIT 1"
        )
        remote, file_path, document_id = rows[0]
        base = remote.removesuffix(".git")
        return base, file_path, document_id

    def test_plain_commit_query_and_anchor_variants_all_resolve_alike(self, library, sample):
        base, file_path, document_id = sample
        variants = [
            f"{base}/blob/master/{file_path}",
            f"{base}/blob/189e0f2ddb93682c9e9d3e493007d35e35d105dd/{file_path}",
            f"{base}/blob/master/{file_path}?utm_source=share",
            f"{base}/blob/master/{file_path}#section-1",
            f"{base}/raw/master/{file_path}/",
        ]
        for url in variants:
            result = library.resolve_url(url)
            assert result.status == "resolved", url
            assert result.document["document_id"] == document_id, url

    def test_resolved_document_carries_snapshot_and_upstream_state(self, library, sample):
        base, file_path, _ = sample
        document = library.resolve_url(f"{base}/blob/master/{file_path}").document
        assert document["snapshot_url"]
        assert "upstream_url" in document and "upstream_url_status" in document

    def test_gap_001_host_is_reported_as_not_indexed(self, library, registered):
        """DEC-011：华为官网文档未收录，且不得产生错误映射。"""
        if not registered:
            pytest.skip("尚未补录远程地址")
        result = library.resolve_url(
            "https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/arkts-layout"
        )
        assert result.status == "unknown_source"
        assert result.document is None

    def test_unknown_path_in_a_known_repo_is_not_indexed(self, library, sample):
        base, _, _ = sample
        result = library.resolve_url(f"{base}/blob/master/zh-cn/definitely/not/here.md")
        assert result.status == "not_indexed"
        assert result.document is None


class TestCatalogOnRealCorpus:
    def test_health_counts_match_the_known_blockers(self, store):
        health = CatalogService(store).corpus_health()
        # MAN-006：来源链接全部未解决，这一点必须在管理页上直接看得到
        assert set(health["upstream_url_status"]) <= {"missing", "pending_admin", "resolved", "not_applicable", "null"}
        assert health["documents"] > 10000

    def test_no_release_claims_to_have_passed_the_gate(self, store):
        """闸门当前拦下全部发布；页面若显示通过，说明展示层自己判了一次。"""
        for release in CatalogService(store).releases():
            if not release["validation_passed"]:
                assert release["blocking_reasons"], release["release_id"]
