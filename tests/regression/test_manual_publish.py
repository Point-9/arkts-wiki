"""人工文档发布后的可检索性与发布闸门（MAN-007、MAN-010、§9.2）。

上传链路的单测证明了状态与校验；这里证明**发布出来的东西真的能被检索到**，
并且能通过 §9.2 的条件必填矩阵。两者是不同的失败模式：状态机全对但索引没接上，
用户看到的仍然是"发布成功却搜不到"。
"""

from __future__ import annotations

import json
import os
import time

import pytest

from arkts_wiki.analysis import default_analyzer
from arkts_wiki.config import ConfigBundle
from arkts_wiki.index.builder import IndexBuilder
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.admin import AdminService
from arkts_wiki.service.manual import ManualDocumentService

pytestmark = pytest.mark.regression

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

BODY = """# 内部性能基线

## 长列表

内部约定：超过一屏的列表必须使用 LazyForEach 承载，并设置 cachedCount。

## 度量口径

首帧构建时间以冷启动第一次进入页面为准，连续测量五次取中位数。
不要在测量时开启调试构建，调试构建会引入额外的校验开销。

## 例外

嵌入式卡片场景条目数固定且不超过二十条时，可以使用 ForEach。
"""


def metadata(**overrides) -> dict:
    payload = {
        "title": "内部性能基线",
        "source_kind": "manual_internal",
        "author": "alice",
        "platforms": ["openharmony"],
        "api_levels": [18],
        "language": "zh-CN",
        "doc_type": "explanation",
        "authorization": "approved",
        "edited_at": "2026-08-10T10:00:00+08:00",
        "authority_level": "B",
        "corpus_dialect": "openharmony",
    }
    payload.update(overrides)
    return payload


@pytest.fixture(scope="module")
def configs() -> ConfigBundle:
    return ConfigBundle(os.path.join(REPO_ROOT, "config"))


@pytest.fixture()
def published(tmp_path, configs):
    """上传 → 提交 → 发布，返回 (store, db_path, manual_id, elapsed)。"""
    db_path = str(tmp_path / "k.db")
    store = SqliteKnowledgeStore(db_path)
    manual = ManualDocumentService(
        store, configs.chunking.data, work_root=str(tmp_path), admin=AdminService(store)
    )
    started = time.perf_counter()
    draft = manual.upload(
        space="internal",
        path="perf/baseline.md",
        content=BODY.encode("utf-8"),
        metadata=metadata(),
        uploaded_by="alice",
    )
    manual_id = draft.manual_document_id
    manual.submit_for_review(manual_id, actor="alice")
    manual.publish(manual_id, actor="bob")
    elapsed = time.perf_counter() - started
    try:
        yield store, db_path, manual_id, elapsed
    finally:
        store.close()


class TestSearchableAfterPublish:
    def test_published_content_is_in_the_full_text_index(self, published):
        """MAN-010 的前半段：切片必须真的进了 FTS，而不只是写了主表。"""
        store, _, _, _ = published
        rows = store.fetch(
            "SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH ?", ('"lazyforeach"',)
        )
        assert rows, "发布后应能通过全文索引命中"

    def test_publish_itself_is_far_under_the_60s_budget(self, published):
        """MAN-010 给的是 60 秒。上传到写库这一段应远小于它，

        剩余预算留给派生索引重建——那一段目前是瓶颈，见 test_release_gate 的说明。
        """
        _, _, _, elapsed = published
        assert elapsed < 10, f"上传到发布耗时 {elapsed:.1f}s"

    def test_document_carries_the_manual_source_facts(self, published):
        store, _, _, _ = published
        row = store.fetch(
            "SELECT repo_path, lifecycle_state, review_status, license_status,"
            " upstream_url_status, edited_at FROM documents"
        )[0]
        assert row[0] == "manual/internal"
        assert row[1] == "published"
        assert row[2] == "approved"
        assert row[3] == "approved"
        # 内部原创允许外部 URL 为空，但必须显式标记而不是留 NULL（§9.2）
        assert row[4] == "not_applicable"
        assert row[5] is not None


class TestReleaseGate:
    """§9.2 条件必填矩阵对 manual_internal 的判定。"""

    @pytest.fixture()
    def build(self, published, configs, tmp_path):
        store, db_path, _, _ = published
        store.commit()
        builder = IndexBuilder(
            configs.search_capabilities.data,
            {
                **configs.sources.data,
                "manual_spaces": configs.manual_spaces.data["spaces"],
            },
            rules_fingerprint=configs.rules_fingerprint,
            retrieval_profile_version=configs.retrieval.version,
            analyzer=default_analyzer(configs.config_dir),
        )
        return builder.build(db_path, str(tmp_path / "work"))

    def test_manual_space_is_a_registered_source(self, build):
        """未登记的话，整批人工文档会被判 source_not_registered 而拦下发布。"""
        codes = {issue["code"] for issue in build.blocking_issues}
        assert "source_not_registered" not in codes

    def test_manual_revision_is_present(self, build):
        """§9.2：人工来源必须记录人工修订号。"""
        codes = {issue["code"] for issue in build.blocking_issues}
        assert "missing_manual_revision" not in codes

    def test_internal_source_is_not_asked_for_an_upstream_url(self, build):
        """内部原创允许 upstream_url 为 null；要求它会逼出伪造的链接。"""
        codes = {issue["code"] for issue in build.blocking_issues}
        assert "missing_upstream_url" not in codes
        assert "upstream_url_unresolved" not in codes

    def test_a_manual_only_release_passes_the_gate(self, build):
        assert build.validation_passed, build.blocking_issues

    def test_facets_record_the_manual_source_kind(self, build):
        import sqlite3

        connection = sqlite3.connect(os.path.join(build.directory, "facets.db"))
        try:
            rows = connection.execute(
                "SELECT source_kind, manual_revision FROM search_facets"
                " WHERE result_kind = 'chunk'"
            ).fetchall()
        finally:
            connection.close()
        assert rows
        assert {row[0] for row in rows} == {"manual_internal"}
        assert {row[1] for row in rows} == {"r1"}


class TestExternalManualSource:
    def test_external_source_requires_a_resolvable_upstream_url(self, tmp_path, configs):
        """MAN-006 / §9.2：人工外部资料必须记录原始 URL 且状态为 resolved。"""
        store = SqliteKnowledgeStore(str(tmp_path / "k.db"))
        try:
            manual = ManualDocumentService(
                store, configs.chunking.data, work_root=str(tmp_path)
            )
            draft = manual.upload(
                space="external",
                path="vendor/note.md",
                content=BODY.encode("utf-8"),
                metadata=metadata(
                    source_kind="manual_external",
                    upstream_url="https://example.com/vendor/note",
                ),
                uploaded_by="alice",
            )
            manual.submit_for_review(draft.manual_document_id, actor="alice")
            manual.publish(draft.manual_document_id, actor="bob")
            store.commit()
            row = store.fetch(
                "SELECT upstream_url, upstream_url_status FROM documents"
            )[0]
            assert row == ("https://example.com/vendor/note", "resolved")
        finally:
            store.close()


class TestNamespaceCannotBeOverwritten:
    """MAN-007 / AC-MAN-04。"""

    def test_no_configured_source_uses_the_manual_prefix(self, configs):
        paths = [item["repo_path"] for item in configs.sources.data.get("git_sources", [])]
        paths += [item["root_path"] for item in configs.sources.data.get("file_sources", [])]
        assert not [path for path in paths if path.startswith("manual/")]

    def test_manual_spaces_all_live_under_the_prefix(self, configs):
        for space in configs.manual_spaces.data["spaces"]:
            assert space["repo_path"].startswith("manual/")
