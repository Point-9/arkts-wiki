"""摄取层基础设施单元测试：范围判定、缓存、解析器注册表。"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.errors import ContractViolation
from arkts_wiki.ingest import FileParser, ParserRegistry
from arkts_wiki.ingest.cache import CacheKey, NullParseCache, ParseCache
from arkts_wiki.ingest.contracts import ParseContext, ParseResult, SnapshotFile, SnapshotMeta
from arkts_wiki.ingest.scope import Matcher, ScopeRules, classify_entry, glob_to_regex, summarize

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


@pytest.fixture(scope="module")
def ingest_rules() -> dict:
    with open(os.path.join(REPO_ROOT, "config", "ingest_rules.json"), encoding="utf-8") as handle:
        return json.load(handle)


class TestGlobMatching:
    @pytest.mark.parametrize(
        "pattern,path,expected",
        [
            ("**/node_modules/**", "a/node_modules/b/c.js", True),
            ("**/node_modules/**", "node_modules/b.js", True),
            ("**/node_modules/**", "src/nodes/b.js", False),
            ("api/arkui/**", "api/arkui/component/x.d.ts", True),
            ("api/arkui/**", "api/other/x.d.ts", False),
            ("api/@ohos.arkui.*", "api/@ohos.arkui.UIContext.d.ts", True),
            ("api/@ohos.arkui.*", "api/@ohos.arkui/sub/x.d.ts", False),
            ("**/*.min.js", "dist/a.min.js", True),
            ("zh-cn/application-dev/ui/**", "zh-cn/application-dev/ui/a/b.md", True),
        ],
    )
    def test_pattern_semantics(self, pattern, path, expected):
        """`*` 不跨路径段而 `**` 可跨段，这一约定直接决定语料范围。"""
        assert bool(glob_to_regex(pattern).match(path)) is expected

    def test_matcher_returns_first_hit(self):
        matcher = Matcher(["a/**", "**/b.md"])
        assert matcher.match("a/b.md") == "a/**"

    def test_empty_matcher_is_falsy(self):
        assert not Matcher([])
        assert Matcher(["a"]).match("b") is None

    def test_special_characters_are_escaped(self):
        assert glob_to_regex("a+b.md").match("a+b.md")
        assert not glob_to_regex("a+b.md").match("aXb.md")


class TestClassifyEntry:
    def _classify(self, rules, path, **kwargs):
        defaults = dict(
            mode="100644",
            size=100,
            blob_oid="b" * 40,
            category="md",
            rules=rules,
            document_exclusions={},
            arkts_language_version=None,
        )
        defaults.update(kwargs)
        return classify_entry(path=path, **defaults)

    @pytest.fixture
    def rules(self, ingest_rules) -> ScopeRules:
        return ScopeRules(ingest_rules, ["docs/**"])

    def test_symlink_is_rejected_before_anything_else(self, rules):
        result = self._classify(rules, "docs/a.md", mode="120000")
        assert result.decision == "excluded" and result.reason == "symlink_not_followed"

    def test_submodule_is_not_recursed(self, rules):
        result = self._classify(rules, "docs/sub", mode="160000")
        assert result.reason == "submodule_not_recursed"

    def test_dependency_path_is_denied(self, rules):
        result = self._classify(rules, "docs/node_modules/x.md")
        assert result.rule == "deny_path_glob"

    def test_registered_exclusion_wins_over_scope(self, rules):
        result = self._classify(
            rules,
            "docs/a.md",
            document_exclusions={"docs/a.md": {"rule": "legacy_fa_js_docs", "reason": "fa_model_only", "exclusion_id": "x"}},
        )
        assert result.rule == "legacy_fa_js_docs" and result.exclusion_id == "x"

    def test_out_of_scope_is_excluded(self, rules):
        assert self._classify(rules, "other/a.md").reason == "out_of_configured_scope"

    def test_out_of_scope_category(self, rules):
        result = self._classify(rules, "docs/a.png", category="image")
        assert result.reason == "out_of_scope_category:image"

    def test_oversize_is_deferred_not_dropped(self, rules):
        """超限文件必须进入待处理而非静默丢弃（DAT-010）。"""
        result = self._classify(rules, "docs/a.md", size=rules.max_file_bytes + 1)
        assert result.decision == "deferred" and result.rule == "size_limit"

    def test_included_file_gets_role(self, rules):
        result = self._classify(rules, "docs/a.md")
        assert result.included and result.ingest_role == "document"

    def test_config_role_is_tagged(self, ingest_rules):
        rules = ScopeRules(ingest_rules, ["**"])
        known = classify_entry(
            path="entry/src/main/module.json5", mode="100644", size=10, blob_oid="b",
            category="json5", rules=rules, document_exclusions={}, arkts_language_version=None,
        )
        other = classify_entry(
            path="misc/random.json5", mode="100644", size=10, blob_oid="b",
            category="json5", rules=rules, document_exclusions={}, arkts_language_version=None,
        )
        assert known.config_role == "module.json5"
        assert other.config_role == "other"

    def test_summarize_counts(self, rules):
        files = [
            self._classify(rules, "docs/a.md"),
            self._classify(rules, "other/b.md"),
            self._classify(rules, "docs/c.md", size=rules.max_file_bytes + 1),
        ]
        stats = summarize(files)
        assert stats["included"] == 1 and stats["excluded"] == 1 and stats["deferred"] == 1
        assert stats["tree_entries"] == 3


class TestJsonLine:
    """产物落盘的序列化契约。"""

    def test_cjk_stays_readable(self):
        from arkts_wiki.ingest.text import json_line

        line = json_line({"title": "状态管理"})
        assert "状态管理".encode("utf-8") in line
        assert line.endswith(b"\n")

    def test_unpaired_surrogate_falls_back_to_escaping(self):
        """含未配对代理项的记录退回 ASCII 转义，而不是让整批落盘失败。"""
        from arkts_wiki.ingest.text import json_line

        line = json_line({"name": "\ud800"})
        assert b"\\ud800" in line
        assert json.loads(line.decode("ascii")) == {"name": "\ud800"}

    def test_fallback_is_per_record(self):
        """只有出问题的那条转义；其余记录保持可读。"""
        from arkts_wiki.ingest.text import json_line

        assert "中文".encode("utf-8") in json_line({"a": "中文"})
        assert b"\\ud800" in json_line({"a": "\ud800"})


class TestParseCache:
    def test_roundtrip(self, tmp_path):
        cache = ParseCache(str(tmp_path))
        key = CacheKey("markdown", "1.0.0", "profile", "blob1")
        assert cache.get(key) is None
        cache.put(key, {"documents": [{"a": 1}], "chunks": []})
        assert cache.get(key) == {"documents": [{"a": 1}], "chunks": []}
        assert cache.stats.hits == 1 and cache.stats.misses == 1

    def test_parser_version_change_invalidates(self, tmp_path):
        """解析器升级后必须重解析，否则会复用陈旧产物。"""
        cache = ParseCache(str(tmp_path))
        cache.put(CacheKey("markdown", "1.0.0", "p", "blob"), {"documents": []})
        assert cache.get(CacheKey("markdown", "1.1.0", "p", "blob")) is None

    def test_profile_change_invalidates(self, tmp_path):
        """切片规范变化必须重解析（GIT-005）。"""
        cache = ParseCache(str(tmp_path))
        cache.put(CacheKey("markdown", "1.0.0", "profile-a", "blob"), {"documents": []})
        assert cache.get(CacheKey("markdown", "1.0.0", "profile-b", "blob")) is None

    def test_corrupt_entry_is_treated_as_miss(self, tmp_path):
        cache = ParseCache(str(tmp_path))
        key = CacheKey("markdown", "1.0.0", "p", "blob")
        cache.put(key, {"documents": []})
        path = cache._path(key)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{ not json")
        assert cache.get(key) is None
        assert cache.stats.errors == 1

    def test_unpaired_surrogates_roundtrip_exactly(self, tmp_path):
        """含未配对代理项的记录必须原样往返。

        SDK 的 UTF-16 Char 内建声明里就有这类字符，普通 UTF-8 编不出来。
        缓存**不得**在此做净化：净化会让命中缓存与重新解析产生不同结果，
        使增量结果不再可信，也正是 DAT-023 要避免的 ID 碰撞来源。
        """
        cache = ParseCache(str(tmp_path))
        key = CacheKey("declaration", "1.0.0", "p", "blob-surrogate")
        payload = {"symbols": [{"name": "\ud800", "qualified_name": "Char.\udfff"}]}
        cache.put(key, payload)
        assert cache.get(key) == payload
        assert cache.stats.errors == 0

    def test_write_failure_does_not_abort_ingestion(self, tmp_path, monkeypatch):
        """缓存是优化手段，写不进去只应计入错误而不是中断整批摄取。"""
        cache = ParseCache(str(tmp_path))
        key = CacheKey("markdown", "1.0.0", "p", "blob")

        def boom(*args, **kwargs):
            raise OSError("磁盘写满")

        monkeypatch.setattr("arkts_wiki.ingest.cache.json.dump", boom)
        cache.put(key, {"documents": []})
        assert cache.stats.errors == 1
        assert cache.get(key) is None

    def test_same_content_different_path_must_not_share_entry(self):
        """内容相同但路径不同的文件不得共享缓存条目。

        git 中内容相同的文件共享同一 blob OID。若缓存只按 blob 作键，
        第二个文件会命中第一个的缓存，拿到**别人的记录**，
        而它自己的记录彻底消失——总数不变、内容错位，极难发现。
        """
        first = CacheKey.for_file(
            "markdown", "1.0.0", "p",
            blob_oid="same-blob", repo_path="repo", file_path="a.md", content_key="commit1",
        )
        second = CacheKey.for_file(
            "markdown", "1.0.0", "p",
            blob_oid="same-blob", repo_path="repo", file_path="b.md", content_key="commit1",
        )
        assert first.digest() != second.digest()

    def test_same_path_different_snapshot_must_not_share_entry(self):
        """产物嵌了快照元信息，换快照必须重解析。"""
        first = CacheKey.for_file(
            "markdown", "1.0.0", "p",
            blob_oid="same-blob", repo_path="repo", file_path="a.md", content_key="commit1",
        )
        second = CacheKey.for_file(
            "markdown", "1.0.0", "p",
            blob_oid="same-blob", repo_path="repo", file_path="a.md", content_key="commit2",
        )
        assert first.digest() != second.digest()

    def test_identical_inputs_share_entry(self):
        """完全相同的输入必须命中同一条目，否则重跑失去意义。"""
        args = dict(blob_oid="b", repo_path="repo", file_path="a.md", content_key="c")
        assert (
            CacheKey.for_file("markdown", "1.0.0", "p", **args).digest()
            == CacheKey.for_file("markdown", "1.0.0", "p", **args).digest()
        )

    def test_null_cache_never_hits(self, tmp_path):
        cache = NullParseCache()
        key = CacheKey("markdown", "1.0.0", "p", "blob")
        cache.put(key, {"documents": [{"a": 1}]})
        assert cache.get(key) is None

    def test_profile_key_is_stable_and_sensitive(self):
        assert ParseCache.profile_key("a", 1) == ParseCache.profile_key("a", 1)
        assert ParseCache.profile_key("a", 1) != ParseCache.profile_key("a", 2)


class _StubParser(FileParser):
    parser_id = "stub"
    parser_version = "1.0.0"
    accepts_categories = frozenset({"md"})
    accepts_roles = frozenset({"document"})

    def __init__(self, cache=None, fail_on: str | None = None) -> None:
        super().__init__(cache)
        self.calls: list[str] = []
        self.fail_on = fail_on

    def parse_file(self, ctx, file, abs_path):
        self.calls.append(file.path)
        if file.path == self.fail_on:
            raise ValueError("模拟解析失败")
        return {"documents": [{"file_path": file.path}], "chunks": []}


class _OtherParser(_StubParser):
    parser_id = "other"


def _file(path: str, category: str = "md", role: str = "document") -> SnapshotFile:
    return SnapshotFile(
        path=path, blob_oid=f"blob-{path}", mode="100644", size=10,
        category=category, decision="included", ingest_role=role,
    )


@pytest.fixture
def ctx() -> ParseContext:
    meta = SnapshotMeta(snapshot_id="s__abc", source_id="s", repo_path="repo", commit="c" * 40)
    return ParseContext(snapshot=meta, stage_dir="/nonexistent", profiles={})


class TestFileParser:
    def test_failure_is_isolated(self, ctx):
        parser = _StubParser(fail_on="b.md")
        result = parser.parse(ctx, [_file("a.md"), _file("b.md"), _file("c.md")])
        assert len(result.documents) == 2
        assert len(result.failures) == 1
        assert result.failures[0]["item_id"] == "b.md"
        assert result.failures[0]["retryable"] is True

    def test_cache_avoids_reparse(self, ctx, tmp_path):
        cache = ParseCache(str(tmp_path))
        first = _StubParser(cache)
        first.parse(ctx, [_file("a.md")])
        second = _StubParser(cache)
        result = second.parse(ctx, [_file("a.md")])
        assert second.calls == []
        assert len(result.documents) == 1
        assert result.report["cache_hits"] == 1

    def test_cached_and_fresh_results_match(self, ctx, tmp_path):
        cache = ParseCache(str(tmp_path))
        fresh = _StubParser(NullParseCache()).parse(ctx, [_file("a.md")])
        _StubParser(cache).parse(ctx, [_file("a.md")])
        cached = _StubParser(cache).parse(ctx, [_file("a.md")])
        assert fresh.documents == cached.documents

    def test_rejects_unknown_section(self, ctx):
        class BadParser(_StubParser):
            parser_id = "bad"

            def parse_file(self, ctx, file, abs_path):
                return {"unknown": [{}]}

        with pytest.raises(ContractViolation):
            BadParser().parse(ctx, [_file("a.md")])


class TestParserRegistry:
    def test_routes_by_category_and_role(self):
        registry = ParserRegistry([_StubParser()])
        routed = registry.route([_file("a.md"), _file("b.d.ts", category="d_ts", role="declaration")])
        assert routed == {"stub": [routed["stub"][0]]}
        assert routed["stub"][0].path == "a.md"

    def test_duplicate_parser_id_rejected(self):
        registry = ParserRegistry([_StubParser()])
        with pytest.raises(ContractViolation):
            registry.register(_StubParser())

    def test_ambiguous_routing_is_an_error(self):
        """多个解析器接受同一文件时必须报错，而非依赖注册顺序静默取首个。"""
        registry = ParserRegistry([_StubParser(), _OtherParser()])
        with pytest.raises(ContractViolation):
            registry.resolve(_file("a.md"))

    def test_unrouted_files_are_surfaced(self):
        registry = ParserRegistry([_StubParser()])
        unrouted = registry.unrouted([_file("a.md"), _file("b.pdf", category="pdf", role="document")])
        assert [f.path for f in unrouted] == ["b.pdf"]

    def test_excluded_files_are_never_routed(self):
        registry = ParserRegistry([_StubParser()])
        excluded = SnapshotFile(
            path="a.md", blob_oid="b", mode="100644", size=1,
            category="md", decision="excluded", rule="path_scope",
        )
        assert registry.resolve(excluded) is None
        assert registry.unrouted([excluded]) == []

    def test_parse_all_merges_and_reports(self, ctx):
        registry = ParserRegistry([_StubParser()])
        result = registry.parse_all(ctx, [_file("a.md"), _file("x.pdf", category="pdf")])
        assert len(result.documents) == 1
        assert result.report["unrouted_count"] == 1
        assert "stub" in result.report["parsers"]


class TestParseResult:
    def test_counts_and_merge(self):
        first = ParseResult("a", "1")
        first.documents.append({"x": 1})
        second = ParseResult("b", "1")
        second.chunks.append({"y": 2})
        merged = ParseResult.merge([first, second])
        assert merged.counts()["documents"] == 1
        assert merged.counts()["chunks"] == 1

    def test_unknown_section_rejected(self):
        with pytest.raises(KeyError):
            ParseResult("a", "1").records("nope")
