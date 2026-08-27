"""总览（L5）：严格两层结构——大类别 → 具体文档。

这一层的价值全在"数得准"上：类别页写着多少篇，翻完就应该正好是多少篇，
一篇不多一篇不少。因此这里的断言集中在三件事——
折叠口径唯一、计数与列表同源、翻页确定。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.library import (
    DOC_TYPE_ORDER,
    DOC_TYPE_TITLES,
    MAX_CATEGORY_PAGE,
    OVERVIEW_GROUPING,
    UNCATEGORIZED,
    LibraryService,
)

_REPO = "official/openharmony_gitcode/docs"


def _doc(document_id, *, title, language, doc_type, translation_key=None, **extra):
    return {
        "document_id": document_id,
        "repo_path": _REPO,
        "file_path": f"{language}/{document_id}.md",
        "title": title,
        "language": language,
        "translation_key": translation_key,
        "doc_type": doc_type,
        "authority_level": "A",
        "lifecycle_state": "published",
        "snapshot_url": f"/doc/{document_id}",
        "upstream_url": None,
        "upstream_url_status": "missing",
        "chunk_count": 1,
        **extra,
    }


@pytest.fixture()
def store(tmp_path):
    with SqliteKnowledgeStore(str(tmp_path / "k.db")) as handle:
        handle.upsert(
            "documents",
            [
                # 一组完整的中英对照
                _doc("d-zh", title="线性布局", language="zh-CN", doc_type="howto", translation_key="ui/layout"),
                _doc("d-en", title="Linear Layout", language="en", doc_type="howto", translation_key="ui/layout"),
                # 只有英文版：代表必须回退，不能因为没有中文就整组消失
                _doc("d-en-only", title="Grid Layout", language="en", doc_type="howto", translation_key="ui/grid"),
                # 没有 translation_key 的独立文档
                _doc("d-solo", title="快速开始", language="zh-CN", doc_type="tutorial", api_levels=json.dumps([12])),
                # 另一类别，用于验证类别隔离
                _doc("d-ref-zh", title="Column", language="zh-CN", doc_type="reference", translation_key="ref/column"),
                _doc("d-ref-en", title="Column", language="en", doc_type="reference", translation_key="ref/column"),
            ],
        )
        yield handle


@pytest.fixture()
def service(store):
    return LibraryService(store)


class TestOverview:
    def test_grouping_is_doc_type(self, service):
        assert service.overview().grouping == OVERVIEW_GROUPING == "doc_type"

    def test_translations_collapse_into_one_entry(self, service):
        view = service.overview()
        counts = {item.category: item.document_count for item in view.categories}
        # 6 条记录折叠成 4 篇：howto 两组、tutorial 一篇、reference 一篇
        assert counts == {"tutorial": 1, "howto": 2, "reference": 1}
        assert view.document_count == 4
        assert view.record_count == 6

    def test_collapsed_count_is_reported_not_hidden(self, service):
        payload = service.overview().to_dict()
        assert payload["collapsed_translations"] == payload["record_count"] - payload["document_count"] == 2

    def test_category_counts_sum_to_total(self, service):
        view = service.overview()
        assert sum(item.document_count for item in view.categories) == view.document_count

    def test_categories_follow_declared_order(self, service):
        names = [item.category for item in service.overview().categories]
        assert names == sorted(names, key=DOC_TYPE_ORDER.index)

    def test_empty_categories_are_omitted(self, service):
        names = {item.category for item in service.overview().categories}
        assert "release_note" not in names

    def test_language_changes_representative_not_grouping(self, service):
        zh = service.overview(language="zh-CN")
        en = service.overview(language="en")
        assert [item.to_dict() for item in zh.categories] == [item.to_dict() for item in en.categories]

    def test_unknown_doc_type_is_listed_not_dropped(self, store, service):
        store.upsert("documents", [_doc("d-x", title="X", language="zh-CN", doc_type="fieldnote")])
        view = service.overview()
        assert ("fieldnote", 1) in [(item.category, item.document_count) for item in view.categories]
        assert view.document_count == 5

    def test_missing_doc_type_becomes_an_explicit_category(self, store, service):
        store.upsert("documents", [_doc("d-null", title="无类别", language="zh-CN", doc_type=None)])
        view = service.overview()
        entry = next(item for item in view.categories if item.category == UNCATEGORIZED)
        assert (entry.title, entry.document_count) == ("未分类", 1)
        # 空类别不能凭空变成字符串 "None"，也不能整批消失
        assert "None" not in {item.category for item in view.categories}
        assert view.document_count == 5
        assert service.category(UNCATEGORIZED).total == 1


class TestCategoryPage:
    def test_second_level_lists_documents(self, service):
        page = service.category("howto")
        assert page.category == "howto"
        assert page.title == DOC_TYPE_TITLES["howto"]
        assert page.total == 2
        assert {item["document_id"] for item in page.documents} == {"d-zh", "d-en-only"}

    def test_documents_are_flat_no_third_level(self, service):
        for item in service.category("howto").documents:
            assert not any(isinstance(value, dict) for value in item.values())

    def test_representative_prefers_requested_language(self, service):
        zh = {item["document_id"] for item in service.category("howto", language="zh-CN").documents}
        en = {item["document_id"] for item in service.category("howto", language="en").documents}
        assert "d-zh" in zh and "d-en" not in zh
        assert "d-en" in en and "d-zh" not in en

    def test_representative_falls_back_when_language_missing(self, service):
        page = service.category("howto", language="zh-CN")
        # 只有英文版的那组仍然出现，语言字段如实写 en
        entry = next(item for item in page.documents if item["document_id"] == "d-en-only")
        assert entry["language"] == "en"

    def test_total_matches_overview_count(self, service):
        counts = {item.category: item.document_count for item in service.overview().categories}
        for category, expected in counts.items():
            assert service.category(category).total == expected

    def test_collapsed_versions_remain_reachable(self, service):
        entry = next(
            item for item in service.category("howto").documents if item["document_id"] == "d-zh"
        )
        assert [sibling["document_id"] for sibling in entry["translations"]] == ["d-en"]

    def test_representative_is_not_listed_among_its_translations(self, service):
        for item in service.category("howto").documents:
            assert item["document_id"] not in {s["document_id"] for s in item["translations"]}

    def test_null_upstream_url_is_present_not_omitted(self, service):
        entry = service.category("tutorial").documents[0]
        # MAN-006 下 upstream_url 全为空。省略字段会让前端以为这份资料本来就没有外部来源。
        assert entry["upstream_url"] is None
        assert entry["upstream_url_status"] == "missing"

    def test_api_levels_decoded(self, service):
        assert service.category("tutorial").documents[0]["api_levels"] == [12]

    def test_unknown_category_rejected(self, service):
        with pytest.raises(ConfigurationError, match="不存在"):
            service.category("no_such_category")

    def test_limit_bounds_enforced(self, service):
        with pytest.raises(ConfigurationError):
            service.category("howto", limit=0)
        with pytest.raises(ConfigurationError):
            service.category("howto", limit=MAX_CATEGORY_PAGE + 1)
        with pytest.raises(ConfigurationError):
            service.category("howto", offset=-1)


class TestPagination:
    @pytest.fixture()
    def wide(self, tmp_path):
        with SqliteKnowledgeStore(str(tmp_path / "w.db")) as handle:
            rows = []
            for i in range(40):
                # 标题刻意重复：仅按标题排序会让翻页重复或漏项
                rows.append(
                    _doc(f"d-{i:03d}", title="同名文档", language="zh-CN", doc_type="reference")
                )
            handle.upsert("documents", rows)
            yield LibraryService(handle)

    def test_paging_covers_every_document_exactly_once(self, wide):
        seen = []
        for offset in range(0, 40, 7):
            page = wide.category("reference", limit=7, offset=offset)
            seen += [item["document_id"] for item in page.documents]
        assert len(seen) == len(set(seen)) == 40

    def test_page_size_does_not_change_order(self, wide):
        def walk(size):
            out = []
            for offset in range(0, 40, size):
                out += [i["document_id"] for i in wide.category("reference", limit=size, offset=offset).documents]
            return out

        assert walk(7) == walk(13) == walk(40)

    def test_offset_beyond_total_returns_empty_page(self, wide):
        page = wide.category("reference", limit=10, offset=100)
        assert page.documents == () and page.total == 40


def test_declared_order_matches_document_schema():
    """类别顺序必须与 Schema 的 enum 一致。

    分成两处写就会漂移：Schema 加了新的 doc_type 而这里没加，那批文档会掉进
    "未声明"分支排到列表最后，看起来像是分类出了问题。
    """
    path = os.path.join("schemas", "document.schema.json")
    with open(path, encoding="utf-8") as handle:
        schema = json.load(handle)
    assert list(DOC_TYPE_ORDER) == schema["properties"]["doc_type"]["enum"]


def test_every_declared_category_has_a_title():
    assert set(DOC_TYPE_TITLES) == set(DOC_TYPE_ORDER)
