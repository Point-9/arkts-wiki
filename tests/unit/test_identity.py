"""标识规范单元测试。

重点覆盖两条经实测确认的强制规则（ARCHITECTURE.md §4.2）：
未配对代理项不得造成哈希碰撞；重复标识键必须获得独立标识。
"""

from __future__ import annotations

import pytest

from arkts_wiki import identity


class TestHashEscaping:
    def test_lone_surrogates_do_not_collide(self):
        """未配对代理项曾使不同符号得到相同标识并在入库时相互覆盖。"""
        first = identity.hash_parts("sym", "\ud800")
        second = identity.hash_parts("sym", "\ud801")
        third = identity.hash_parts("sym", "\ufffd")
        assert first != second
        assert first != third
        assert second != third

    def test_surrogate_input_does_not_raise(self):
        identity.hash_parts("\ud800\udfff 混合 ascii")

    def test_separator_is_unambiguous(self):
        """相邻组成部分的边界不得因拼接而混淆。"""
        assert identity.hash_parts("ab", "c") != identity.hash_parts("a", "bc")

    def test_none_and_empty_string_differ(self):
        assert identity.hash_parts(None) != identity.hash_parts("")

    def test_deterministic_across_calls(self):
        assert identity.hash_parts("x", 1, ["a", "b"]) == identity.hash_parts("x", 1, ["a", "b"])


class TestOccurrenceCounter:
    def test_first_occurrence_has_no_suffix(self):
        counter = identity.OccurrenceCounter()
        assert counter.next_suffix("AnimatorResult.reset", "method") == ""

    def test_repeated_key_gets_incrementing_suffix(self):
        """重载签名共享 qualified_name 与 kind，必须各自独立。"""
        counter = identity.OccurrenceCounter()
        suffixes = [counter.next_suffix("AnimatorResult.reset", "method") for _ in range(3)]
        assert suffixes == ["", "#1", "#2"]
        assert counter.duplicates() == 2

    def test_distinct_keys_are_independent(self):
        counter = identity.OccurrenceCounter()
        assert counter.next_suffix("A", "method") == ""
        assert counter.next_suffix("B", "method") == ""

    def test_scopes_are_isolated(self):
        first = identity.OccurrenceCounter()
        second = identity.OccurrenceCounter()
        first.next_suffix("build", "lifecycle")
        assert second.next_suffix("build", "lifecycle") == ""


class TestSymbolIdentity:
    def test_overloads_produce_distinct_ids(self):
        counter = identity.OccurrenceCounter()
        ids = [
            identity.symbol_id(
                "official/openharmony_gitcode/interface_sdk-js",
                "api/@ohos.animator.d.ts",
                "AnimatorResult",
                "reset",
                "method",
                counter.next_suffix("AnimatorResult.reset", "method"),
            )
            for _ in range(2)
        ]
        assert ids[0] != ids[1]

    def test_same_name_in_different_classes_differ(self):
        """同一文件内不同组件各自的 build 方法必须可区分。"""
        args = ("repo", "src/Page.ets")
        first = identity.symbol_id(*args, "Index", "build", "lifecycle")
        second = identity.symbol_id(*args, "Detail", "build", "lifecycle")
        assert first != second

    def test_same_symbol_in_different_files_differ(self):
        first = identity.symbol_id("repo", "a.d.ts", "X", "foo", "method")
        second = identity.symbol_id("repo", "b.d.ts", "X", "foo", "method")
        assert first != second

    def test_id_length_is_stable(self):
        value = identity.symbol_id("repo", "a.d.ts", None, "foo", "method")
        assert len(value) == 24


class TestDocumentIdentity:
    def test_path_change_produces_new_document_id(self):
        """文档身份由 repo_path + file_path 决定，路径变化必然产生新身份。"""
        first = identity.document_id("repo", "docs/a.md")
        second = identity.document_id("repo", "docs/moved/a.md")
        assert first != second

    def test_revision_tracks_content(self):
        doc = identity.document_id("repo", "docs/a.md")
        assert identity.revision_id(doc, "blob1") != identity.revision_id(doc, "blob2")

    def test_chunk_stable_when_content_unchanged(self):
        doc = identity.document_id("repo", "docs/a.md")
        first = identity.chunk_id(doc, ["章节", "小节"], 3, "hash-a")
        second = identity.chunk_id(doc, ["章节", "小节"], 3, "hash-a")
        assert first == second

    def test_chunk_changes_with_heading_path(self):
        doc = identity.document_id("repo", "docs/a.md")
        first = identity.chunk_id(doc, ["章节", "小节"], 3, "hash-a")
        second = identity.chunk_id(doc, ["章节"], 3, "hash-a")
        assert first != second


class TestUrls:
    def test_snapshot_urls_are_resolvable_shapes(self):
        doc, rev, chunk = "d" * 24, "r" * 24, "c" * 24
        assert identity.doc_snapshot_url(doc, rev) == f"/doc/{doc}@{rev}"
        assert identity.chunk_snapshot_url(doc, rev, chunk).endswith(f"#chunk-{chunk}")
        assert identity.symbol_snapshot_url("s" * 24).startswith("/symbol/")


class TestIdempotencyKey:
    def test_key_changes_with_rules_fingerprint(self):
        """规则集变化必须产生新任务身份，否则无变化短路会错误命中。"""
        first = identity.idempotency_key("repo", "HEAD", "fp-1")
        second = identity.idempotency_key("repo", "HEAD", "fp-2")
        assert first != second

    def test_key_stable_for_same_inputs(self):
        assert identity.idempotency_key("repo", "HEAD", "fp") == identity.idempotency_key("repo", "HEAD", "fp")


@pytest.mark.parametrize(
    "factory",
    [
        lambda: identity.document_id("r", "p"),
        lambda: identity.relation_id("k", "s", "t"),
        lambda: identity.cluster_id("exact", "hash"),
        lambda: identity.exclusion_id("document", "repo", "path"),
    ],
)
def test_all_ids_have_uniform_length(factory):
    assert len(factory()) == 24
