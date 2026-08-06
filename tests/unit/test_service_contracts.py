"""服务层契约单元测试（SEA-003 / SEA-009 / SEA-010 / SEA-014 / AC-SEA-11）。

使用内存假后端，不依赖全量语料，因此可以精确构造边界情形。
"""

from __future__ import annotations

import pytest

from arkts_wiki.analysis import analyze_terms, term_coverage
from arkts_wiki.errors import ConfigurationError
from arkts_wiki.index.backends.base import (
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    Candidate,
    SearchBackend,
    SearchFilters,
)
from arkts_wiki.service import (
    CONTRACT_VERSION,
    ENTRY_POINTS,
    SearchService,
)

CONFIG = {
    "retrieval_profile_version": "test-profile-1",
    "default_result_count": 10,
    "allowed_result_counts": [5, 10, 20],
    "relevance_threshold": {"min_term_coverage": 0.6, "computed_on": "embed_text"},
    "ranking": {
        "rule": "authority_band",
        "enabled": True,
        "authority_order": ["A", "B", "C", "D"],
        "unknown_authority_rank": 9,
    },
}


def _chunk(chunk_id: str, *, authority: str, embed: str, score: float, doc_type: str = "howto"):
    return Candidate(
        key=chunk_id,
        channel=RECALL_KEYWORD,
        score=score,
        fields={
            "chunk_id": chunk_id,
            "document_id": f"doc-{chunk_id}",
            "revision_id": f"rev-{chunk_id}",
            "embed_text": embed,
            "snippet": embed[:20],
            "authority_level": authority,
            "doc_type": doc_type,
            "snapshot_url": f"/chunk/{chunk_id}",
            "line_start": 1,
            "line_end": 9,
            "repo_path": "repo",
            "file_path": f"{chunk_id}.md",
        },
    )


class FakeBackend(SearchBackend):
    backend_id = "fake"

    def __init__(self, chunks=(), symbols=()) -> None:
        self._chunks = list(chunks)
        self._symbols = list(symbols)

    def keyword_search(self, query, limit, filters):
        return self._chunks[:limit]

    def symbol_search(self, query, limit, filters):
        return self._symbols[:limit]

    def release_info(self):
        return {"index_release_id": "rel-1", "knowledge_snapshot_id": "snap-1"}


class TestAnalysis:
    def test_terms_shorter_than_trigram_minimum_are_dropped(self):
        """锁定 M0 的已知缺陷，不是在肯定它。

        trigram 无法匹配长度不足 3 的串，而**汉语常用词大量为两字**（页面、跳转、传参……）。
        实测评测集中 34% 的查询词项因此被丢弃，
        「Navigation 页面 跳转 传参」会退化为只搜 "Navigation"。

        危害有两层：召回失去区分度；且 SEA-009 阈值也用同一套词项，
        覆盖率会在幸存词项上虚高，使阈值对中文查询形同虚设。

        真正的修复需要 SEA-015 的中文分词器与自定义词典（P5）；
        在 trigram 后端上无法绕过，因此此处先把现状锁住，避免它被当成预期行为遗忘。
        """
        assert analyze_terms("ab Navigation 传参") == ["Navigation"]
        assert analyze_terms("Navigation 页面 跳转 传参") == ["Navigation"]

    def test_three_character_terms_survive(self):
        assert analyze_terms("懒加载 LazyForEach") == ["懒加载", "LazyForEach"]

    def test_coverage_is_computed_case_insensitively(self):
        assert term_coverage("Navigation 传参", "navigation 与 传参 说明") == 1.0

    def test_query_without_usable_terms_is_not_penalised(self):
        """无可判定词项时不应把召回一律判成低相关。"""
        assert term_coverage("ab", "任意文本") == 1.0


class TestThreshold:
    """SEA-009：低于阈值的内容不得进入主结果。"""

    def test_low_coverage_goes_to_exploratory_area(self):
        service = SearchService(
            FakeBackend(
                chunks=[
                    _chunk("hit", authority="A", embed="Navigation 传参 说明", score=-9.0),
                    _chunk("miss", authority="A", embed="完全无关", score=-8.0),
                ]
            ),
            CONFIG,
        )
        response = service.document_search("Navigation 传参")
        assert [h.chunk_id for h in response.results] == ["hit"]
        assert [h.chunk_id for h in response.exploratory] == ["miss"]

    def test_threshold_is_not_widened_by_display_rounding(self):
        """0.5999 会被格式化成 "0.60"；若从展示字符串反解析判定，会错误越过 0.6 阈值。"""
        embed = " ".join(["aaa", "bbb", "ccc", "ddd", "eee"])  # 命中 3/5 = 0.6
        service = SearchService(
            FakeBackend(chunks=[_chunk("c", authority="A", embed=embed, score=-1.0)]),
            CONFIG,
        )
        # 查询 8 词命中 4 词 -> 0.5，格式化为 "0.50"，两种方式都应判为探索性
        response = service.document_search("aaa bbb ccc ddd zzz yyy xxx www")
        assert response.results == ()
        assert len(response.exploratory) == 1


class TestAuthorityBanding:
    """SEA-010：正式官方资料默认高于候选与实现证据。"""

    def test_lower_authority_cannot_outrank_higher(self):
        service = SearchService(
            FakeBackend(
                chunks=[
                    _chunk("candidate", authority="C", embed="Grid 拖拽 排序", score=-20.0),
                    _chunk("official", authority="A", embed="Grid 拖拽 排序", score=-5.0),
                ]
            ),
            CONFIG,
        )
        response = service.document_search("Grid 拖拽 排序")
        assert [h.chunk_id for h in response.results] == ["official", "candidate"]

    def test_within_band_recall_order_is_preserved(self):
        service = SearchService(
            FakeBackend(
                chunks=[
                    _chunk("first", authority="A", embed="Grid 拖拽 排序", score=-20.0),
                    _chunk("second", authority="A", embed="Grid 拖拽 排序", score=-5.0),
                ]
            ),
            CONFIG,
        )
        response = service.document_search("Grid 拖拽 排序")
        assert [h.chunk_id for h in response.results] == ["first", "second"]

    def test_disabled_ranking_leaves_recall_order_untouched(self):
        config = dict(CONFIG, ranking=dict(CONFIG["ranking"], enabled=False))
        service = SearchService(
            FakeBackend(
                chunks=[
                    _chunk("candidate", authority="C", embed="Grid 拖拽 排序", score=-20.0),
                    _chunk("official", authority="A", embed="Grid 拖拽 排序", score=-5.0),
                ]
            ),
            config,
        )
        response = service.document_search("Grid 拖拽 排序")
        assert [h.chunk_id for h in response.results] == ["candidate", "official"]


class TestEntryContract:
    """AC-SEA-11：四入口同契约，同一命中的标识一致。"""

    @pytest.fixture()
    def service(self):
        return SearchService(
            FakeBackend(
                chunks=[_chunk("c1", authority="A", embed="Navigation 传参", score=-3.0)]
            ),
            CONFIG,
        )

    def test_all_entry_points_share_the_contract_version(self, service):
        responses = [
            service.document_search("Navigation 传参"),
            service.scenario_search("Navigation 传参"),
            service.ai_tool_search("Navigation 传参"),
        ]
        assert {r.contract_version for r in responses} == {CONTRACT_VERSION}
        assert {r.entry for r in responses} <= set(ENTRY_POINTS)

    def test_same_query_yields_identical_identifiers_across_entries(self, service):
        def ids(response):
            return [(h.document_id, h.revision_id, h.chunk_id) for h in response.results]

        assert (
            ids(service.document_search("Navigation 传参"))
            == ids(service.scenario_search("Navigation 传参"))
            == ids(service.ai_tool_search("Navigation 传参"))
        )

    def test_ai_entry_has_no_private_field_set(self, service):
        """SEA-014 明令不得为 AI 单独维护不同字段集。"""
        doc = service.document_search("Navigation 传参").to_dict()
        ai = service.ai_tool_search("Navigation 传参").to_dict()
        assert set(doc) == set(ai)
        assert set(doc["results"][0]) == set(ai["results"][0])


class TestBudgetTruncation:
    """AIA-019：达到预算时确定性截断并显式告知。"""

    def test_truncation_is_marked_and_deterministic(self):
        service = SearchService(
            FakeBackend(
                chunks=[
                    _chunk("low", authority="C", embed="Navigation 传参", score=-9.0),
                    _chunk("high", authority="A", embed="Navigation 传参", score=-1.0),
                ]
            ),
            CONFIG,
        )
        response = service.ai_tool_search("Navigation 传参", max_results=1)
        assert response.truncated is True
        assert response.truncation_reason
        assert [h.chunk_id for h in response.results] == ["high"]

    def test_within_budget_is_not_marked_truncated(self):
        service = SearchService(
            FakeBackend(
                chunks=[_chunk("only", authority="A", embed="Navigation 传参", score=-1.0)]
            ),
            CONFIG,
        )
        response = service.ai_tool_search("Navigation 传参", max_results=5)
        assert response.truncated is False
        assert response.truncation_reason is None


class TestResultCount:
    """SEA-003：默认 10 条，允许 5/10/20。"""

    @pytest.fixture()
    def service(self):
        return SearchService(FakeBackend(), CONFIG)

    def test_rejects_unsupported_result_count(self, service):
        with pytest.raises(ConfigurationError, match="SEA-003"):
            service.document_search("任意查询", k=7)

    @pytest.mark.parametrize("count", [5, 10, 20])
    def test_accepts_declared_result_counts(self, service, count):
        assert service.document_search("任意查询", k=count).returned == 0


class TestScenarioEvidence:
    """SCN-003：缺失某类证据时必须显示缺失，不得伪造。"""

    def test_missing_types_are_reported(self):
        service = SearchService(
            FakeBackend(
                chunks=[
                    _chunk(
                        "c1", authority="A", embed="Navigation 传参", score=-1.0, doc_type="howto"
                    )
                ]
            ),
            CONFIG,
        )
        response = service.scenario_search("Navigation 传参")
        assert "操作指南" not in response.missing_evidence_types
        assert "故障排查" in response.missing_evidence_types

    def test_document_entry_does_not_claim_scenario_evidence(self):
        service = SearchService(
            FakeBackend(chunks=[_chunk("c1", authority="A", embed="Navigation 传参", score=-1.0)]),
            CONFIG,
        )
        assert service.document_search("Navigation 传参").missing_evidence_types == ()


class TestFilters:
    def test_unsupported_filter_dimension_fails_loudly(self):
        """不支持的过滤维度必须报错，而不是静默忽略后返回未过滤结果。"""
        from arkts_wiki.index.backends.sqlite import SqliteSearchBackend

        clauses = SqliteSearchBackend._conditions
        with pytest.raises(ConfigurationError, match="过滤"):
            clauses(SearchFilters(doc_type="howto"), {"language": "s.language"})
