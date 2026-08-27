"""知识读取服务（L5）：文档阅读、符号详情与 SEA-013 链接定位。"""

from __future__ import annotations

import json

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.library import LibraryService, UrlResolution


@pytest.fixture()
def store(tmp_path):
    with SqliteKnowledgeStore(str(tmp_path / "k.db")) as handle:
        handle.upsert(
            "repositories",
            [
                {
                    "repo_path": "official/openharmony_gitcode/docs",
                    "remote": "https://gitcode.com/openharmony/docs.git",
                    "source_type": "git",
                    "authority_level": "A",
                },
                # 故意留一个未登记远程的仓库：它对 SEA-013 不可用，且必须看得出来
                {"repo_path": "official/no_remote", "source_type": "git"},
            ],
        )
        handle.upsert(
            "documents",
            [
                {
                    "document_id": "d-zh",
                    "revision_id": "r-zh",
                    "repo_path": "official/openharmony_gitcode/docs",
                    "file_path": "zh-cn/application-dev/ui/layout.md",
                    "title": "线性布局",
                    "language": "zh-cn",
                    "translation_key": "application-dev/ui/layout.md",
                    "doc_type": "howto",
                    "authority_level": "A",
                    "lifecycle_state": "published",
                    "snapshot_url": "/doc/d-zh@r-zh",
                    "upstream_url": None,
                    "upstream_url_status": "missing",
                    "api_levels": json.dumps([12, 18]),
                    "dedup_cluster_id": "cl-1",
                    "is_primary": 1,
                    "chunk_count": 2,
                },
                {
                    "document_id": "d-en",
                    "revision_id": "r-en",
                    "repo_path": "official/openharmony_gitcode/docs",
                    "file_path": "en/application-dev/ui/layout.md",
                    "title": "Linear Layout",
                    "language": "en",
                    "translation_key": "application-dev/ui/layout.md",
                    "lifecycle_state": "published",
                    "snapshot_url": "/doc/d-en@r-en",
                    "upstream_url": (
                        "https://gitcode.com/openharmony/docs/blob/abc123/"
                        "en/application-dev/ui/layout.md"
                    ),
                    "upstream_url_status": "resolved",
                },
                {
                    "document_id": "d-guide",
                    "revision_id": "r-guide",
                    "repo_path": "official/openharmony_gitcode/docs",
                    "file_path": "en/application-dev/ui/guide.md",
                    "title": "Guide",
                    "language": "en",
                    "lifecycle_state": "published",
                    "snapshot_url": "/doc/d-guide@r-guide",
                },
                {
                    "document_id": "d-parent",
                    "revision_id": "r-parent",
                    "repo_path": "official/openharmony_gitcode/docs",
                    "file_path": "en/application-dev/other.md",
                    "title": "Other",
                    "language": "en",
                    "lifecycle_state": "published",
                    "snapshot_url": "/doc/d-parent@r-parent",
                },
                {
                    "document_id": "d-duplicate-a",
                    "revision_id": "r-duplicate-a",
                    "repo_path": "official/openharmony_gitcode/docs",
                    "file_path": "en/application-dev/ui/duplicate.md",
                    "title": "Duplicate A",
                    "language": "en",
                    "lifecycle_state": "published",
                    "snapshot_url": "/doc/d-duplicate-a@r-duplicate-a",
                },
                {
                    "document_id": "d-duplicate-b",
                    "revision_id": "r-duplicate-b",
                    "repo_path": "official/openharmony_gitcode/docs",
                    "file_path": "en/application-dev/ui/duplicate.md",
                    "title": "Duplicate B",
                    "language": "en",
                    "lifecycle_state": "published",
                    "snapshot_url": "/doc/d-duplicate-b@r-duplicate-b",
                },
            ],
        )
        handle.upsert(
            "document_revisions",
            [
                {
                    "revision_id": "r-zh",
                    "document_id": "d-zh",
                    "source_commit": "abc123",
                    "observed_at": "2026-08-01T00:00:00+08:00",
                }
            ],
        )
        handle.upsert(
            "sections",
            [
                {
                    "section_id": "s1",
                    "document_id": "d-zh",
                    "heading_path": json.dumps(["线性布局", "概述"]),
                    "title": "概述",
                    "level": 2,
                    "line_start": 1,
                },
                {
                    "section_id": "s2",
                    "document_id": "d-zh",
                    "heading_path": json.dumps(["线性布局", "用法"]),
                    "title": "用法",
                    "level": 2,
                    "line_start": 40,
                },
            ],
        )
        handle.upsert(
            "chunks",
            [
                {
                    "chunk_id": "c1",
                    "document_id": "d-zh",
                    "revision_id": "r-zh",
                    "chunk_index": 0,
                    "heading_path": json.dumps(["线性布局", "概述"]),
                    "text": "Column 是纵向布局。",
                    "embed_text": "线性布局 > 概述\nColumn 是纵向布局。重叠部分",
                    "snapshot_url": "/doc/d-zh@r-zh#c1",
                },
                {
                    "chunk_id": "c2",
                    "document_id": "d-zh",
                    "revision_id": "r-zh",
                    "chunk_index": 1,
                    "heading_path": json.dumps(["线性布局", "用法"]),
                    "text": "Row 是横向布局。",
                    "embed_text": "重叠部分\n线性布局 > 用法\nRow 是横向布局。",
                    "snapshot_url": "/doc/d-zh@r-zh#c2",
                },
            ],
        )
        handle.upsert(
            "dedup_clusters",
            [{"cluster_id": "cl-1", "kind": "mirror", "primary_document_id": "d-zh", "member_count": 2}],
        )
        # dedup_members 是复合主键，走存储的专用写入方法
        handle.upsert_dedup_members(
            [
                {"cluster_id": "cl-1", "document_id": "d-zh", "is_primary": 1, "similarity": 1.0},
                {"cluster_id": "cl-1", "document_id": "d-en", "is_primary": 0, "similarity": 0.9},
            ]
        )
        handle.upsert(
            "symbols",
            [
                {
                    "symbol_id": "sym-1",
                    "repo_path": "official/openharmony_gitcode/docs",
                    "file_path": "zh-cn/application-dev/ui/layout.md",
                    "name": "Column",
                    "qualified_name": "Column",
                    "kind": "annotation",
                    "signature": "Column(value?: {space?: string | number})",
                    "api_level": 18,
                    "arkts_language_version": "1.2",
                    "extraction_mode": "declaration",
                    "symbol_confidence": 1.0,
                    "snapshot_url": "/sym/sym-1",
                },
                {
                    "symbol_id": "sym-2",
                    "repo_path": "official/openharmony_gitcode/docs",
                    "file_path": "zh-cn/application-dev/ui/layout.md",
                    "name": "Column",
                    "qualified_name": "Column",
                    "kind": "annotation",
                    "signature": "Column()",
                    "api_level": 9,
                    "extraction_mode": "declaration",
                    "snapshot_url": "/sym/sym-2",
                },
            ],
        )
        handle.commit()
        yield handle


@pytest.fixture()
def library(store) -> LibraryService:
    return LibraryService(store)


class TestDocumentView:
    def test_body_uses_text_not_embed_text(self, library):
        """embed_text 带 150 字符重叠；用它拼正文会让段落边界重复一遍。"""
        view = library.document("d-zh")
        joined = "".join(item["text"] for item in view.body)
        assert joined == "Column 是纵向布局。Row 是横向布局。"
        assert "重叠部分" not in joined

    def test_body_is_ordered_by_chunk_index(self, library):
        view = library.document("d-zh")
        assert [item["chunk_index"] for item in view.body] == [0, 1]

    def test_outline_decodes_heading_path(self, library):
        view = library.document("d-zh")
        assert view.outline[0]["heading_path"] == ["线性布局", "概述"]

    def test_translations_come_from_structural_evidence(self, library):
        view = library.document("d-zh")
        assert [item["document_id"] for item in view.translations] == ["d-en"]
        assert view.translations[0]["language"] == "en"

    def test_dedup_cluster_members_are_expandable(self, library):
        """SEA-008：折叠后必须可展开查看镜像与历史版本。"""
        view = library.document("d-zh")
        assert view.cluster["member_count"] == 2
        assert {item["document_id"] for item in view.cluster["members"]} == {"d-zh", "d-en"}
        assert view.cluster["current_is_primary"] is True

    def test_missing_upstream_url_is_reported_not_omitted(self, library):
        """UI-001：省略字段会让前端以为这份资料本来就没有外部来源。"""
        metadata = library.document("d-zh").metadata
        assert "upstream_url" in metadata
        assert metadata["upstream_url"] is None
        assert metadata["upstream_url_status"] == "missing"

    def test_timestamps_are_grouped(self, library):
        metadata = library.document("d-zh").metadata
        assert set(metadata["timestamps"]) == {
            "source_commit_committed_at",
            "fetched_at",
            "indexed_at",
            "edited_at",
            "last_checked_at",
        }

    def test_body_can_be_skipped_for_listing(self, library):
        assert library.document("d-zh", include_body=False).body == ()

    def test_unknown_document_fails_loudly(self, library):
        with pytest.raises(ConfigurationError, match="不存在"):
            library.document("nope")


class TestSymbolView:
    def test_versions_aggregate_by_qualified_name(self, library):
        """重载与跨版本声明是不同的行；「有哪些版本」必须按名字重新聚合。"""
        view = library.symbol("sym-1")
        assert [item["api_level"] for item in view.versions] == [18, 9]
        assert [item["is_current"] for item in view.versions] == [True, False]

    def test_symbol_links_back_to_its_document(self, library):
        assert library.symbol("sym-1").document["document_id"] == "d-zh"

    def test_lookup_by_name_returns_all_overloads(self, library):
        assert len(library.symbols_by_name("Column")) == 2

    def test_unknown_symbol_fails_loudly(self, library):
        with pytest.raises(ConfigurationError, match="不存在"):
            library.symbol("nope")


class TestUrlResolution:
    """SEA-013 / AC-SEA-10。"""

    @pytest.mark.parametrize(
        "url",
        [
            "https://gitcode.com/openharmony/docs/blob/master/zh-cn/application-dev/ui/layout.md",
            "https://gitcode.com/openharmony/docs/blob/189e0f2/zh-cn/application-dev/ui/layout.md",
            "https://gitcode.com/openharmony/docs/blob/master/zh-cn/application-dev/ui/layout.md?utm=x",
            "https://gitcode.com/openharmony/docs/blob/master/zh-cn/application-dev/ui/layout.md#anchor",
            "https://GitCode.com/openharmony/docs/raw/master/zh-cn/application-dev/ui/layout.md/",
        ],
    )
    def test_variants_of_the_same_document_all_resolve(self, library, url):
        result = library.resolve_url(url)
        assert result.status == "resolved"
        assert result.document["document_id"] == "d-zh"
        assert result.document["snapshot_url"] == "/doc/d-zh@r-zh"

    def test_unindexed_path_in_a_known_repo_says_not_indexed(self, library):
        result = library.resolve_url(
            "https://gitcode.com/openharmony/docs/blob/master/zh-cn/never/seen.md"
        )
        assert result.status == "not_indexed"
        assert result.repo_path == "official/openharmony_gitcode/docs"
        assert result.document is None

    def test_foreign_host_is_not_mapped(self, library):
        result = library.resolve_url("https://developer.huawei.com/consumer/cn/doc/x")
        assert result.status == "unknown_source"
        assert result.document is None

    def test_never_falls_back_to_a_similar_document(self, library):
        """SEA-013：未建立映射时不得进行错误的语义映射。

        一个看似合理但错误的定位，比一句「未收录」有害得多。
        """
        for url in (
            "https://developer.huawei.com/线性布局",
            "https://gitcode.com/openharmony/docs/blob/master/zh-cn/application-dev/ui/other.md",
        ):
            assert library.resolve_url(url).document is None

    def test_garbage_input_is_reported_not_guessed(self, library):
        assert library.resolve_url("线性布局").status == "unparsable"
        assert library.resolve_url("").status == "unparsable"

    def test_missing_remote_registration_is_distinguishable(self, tmp_path):
        """远程地址全为 NULL 是当前语料的真实状态，必须与「未收录」区分开。"""
        with SqliteKnowledgeStore(str(tmp_path / "empty.db")) as handle:
            handle.upsert("repositories", [{"repo_path": "official/x", "source_type": "git"}])
            handle.commit()
            result = LibraryService(handle).resolve_url("https://gitcode.com/a/b/blob/m/c.md")
        assert result.status == "remote_not_registered"

    def test_resolution_cannot_carry_a_document_unless_resolved(self):
        with pytest.raises(ValueError, match="禁止在无法确定映射时给出近似结果"):
            UrlResolution(
                status="not_indexed", normalized_url="https://x/y", document={"document_id": "d"}
            )


class TestDocumentLinkResolution:
    def test_relative_paths_are_resolved_exactly_and_keep_order(self, library):
        result = library.resolve_links(
            "d-en",
            ["guide.md?view=full#usage", "../other.md", "missing.md"],
        ).to_dict()

        assert result["document_id"] == "d-en"
        assert [item["source_href"] for item in result["links"]] == [
            "guide.md?view=full#usage",
            "../other.md",
            "missing.md",
        ]
        resolved, parent, missing = result["links"]
        assert resolved == {
            "source_href": "guide.md?view=full#usage",
            "kind": "relative",
            "status": "resolved",
            "resolved_href": "/documents/d-guide#usage",
            "target_document_id": "d-guide",
            "fragment": "usage",
            "fallback_href": (
                "https://gitcode.com/openharmony/docs/blob/abc123/"
                "en/application-dev/ui/guide.md?view=full#usage"
            ),
            "message": "目标文档已通过仓库路径精确解析。",
        }
        assert parent["target_document_id"] == "d-parent"
        assert missing["status"] == "target_missing"
        assert missing["resolved_href"] is None
        assert missing["fallback_href"].endswith(
            "/en/application-dev/ui/missing.md"
        )

    def test_ambiguous_relative_path_is_not_guessed(self, library):
        item = library.resolve_links("d-en", ["duplicate.md"]).links[0]
        assert item.status == "ambiguous"
        assert item.target_document_id is None
        assert item.resolved_href is None
        assert item.fallback_href.endswith("/en/application-dev/ui/duplicate.md")

    def test_registered_http_url_can_resolve_to_an_internal_document(self, library):
        url = (
            "https://gitcode.com/openharmony/docs/blob/main/"
            "en/application-dev/ui/guide.md#usage"
        )
        item = library.resolve_links("d-en", [url]).links[0]
        assert item.kind == "external"
        assert item.status == "resolved"
        assert item.resolved_href == "/documents/d-guide#usage"
        assert item.fallback_href == url

    def test_unknown_http_url_stays_external(self, library):
        url = "https://example.com/guide.md#usage"
        item = library.resolve_links("d-en", [url]).links[0]
        assert item.status == "external"
        assert item.resolved_href == url
        assert item.fallback_href == url
        assert item.target_document_id is None

    def test_fragment_only_link_stays_on_the_source_document(self, library):
        item = library.resolve_links("d-en", ["#basic-concepts"]).links[0]
        assert item.kind == "same_page"
        assert item.status == "same_page"
        assert item.resolved_href == "#basic-concepts"
        assert item.target_document_id == "d-en"
        assert item.fallback_href.endswith("layout.md#basic-concepts")

    @pytest.mark.parametrize(
        "href",
        [
            "javascript:alert(1)",
            "data:text/plain,hello",
            "//evil.example/x.md",
            "folder\\target.md",
            "../../../../escape.md",
            "bad\npath.md",
        ],
    )
    def test_unsafe_links_are_invalid(self, library, href):
        item = library.resolve_links("d-en", [href]).links[0]
        assert item.kind == "invalid"
        assert item.status == "invalid"
        assert item.resolved_href is None
        assert item.fallback_href is None

    def test_unknown_source_document_fails_loudly(self, library):
        with pytest.raises(ConfigurationError, match="不存在"):
            library.resolve_links("nope", ["guide.md"])
