"""服务层契约单元测试（SEA-003 / SEA-008 / SEA-009 / SEA-010 / SEA-014 / SEA-017）。

使用内存伪后端，不依赖全量语料，因此可以精确构造边界情形。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from arkts_wiki.analysis import analyze_terms, term_coverage
from arkts_wiki.errors import ConfigurationError
from arkts_wiki.index.backends.base import (
    OP_ANY_OF,
    OP_IN,
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    RECALL_VECTOR,
    FilterExpression,
)
from arkts_wiki.service import (
    CALLER_AI_TOOL,
    CALLER_DOCUMENT_SEARCH,
    CALLER_REFERENCE_VIEW,
    CONTRACT_VERSION,
    RESULT_KIND_CHUNK,
    RESULT_KIND_SYMBOL,
    SearchHit,
    SearchRequest,
    SearchService,
    UnsupportedSearchCapability,
)
from tests.fakes.backends import KeywordBackend, SymbolBackend, chunk, symbol
from tests.fakes.capabilities import fake_capabilities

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


def service_for(backend, **kwargs) -> SearchService:
    return SearchService(
        backend, CONFIG, capabilities=fake_capabilities(**kwargs)
    )


class TestAnalysis:
    def test_two_character_chinese_terms_survive(self):
        """SEA-005/SEA-015 的 M0 缺陷已修复，此处锁住修复后的行为。

        trigram 无法匹配长度不足 3 的串，而**汉语常用词大量为两字**（页面、跳转……），
        实测评测集中 34% 的查询词项因此被丢弃，「Navigation 页面 跳转 传参」退化为
        只搜 "Navigation"。分析管线落地后，词项不再按长度丢弃。
        """
        terms = analyze_terms("Navigation 页面 跳转")
        assert "navigation" in terms
        assert "页面" in terms and "跳转" in terms

    def test_custom_dictionary_keeps_domain_terms_whole(self):
        """SEA-015 的自定义词典：领域复合词不得被基础词典切开。"""
        assert "状态管理" in analyze_terms("状态管理装饰器")
        assert "懒加载" in analyze_terms("列表懒加载")

    def test_identifier_keeps_original_form_and_pieces(self):
        """驼峰与下划线拆分且保留原形，使两种命名互相可检（M0 缺陷 ref-010）。"""
        assert set(analyze_terms("TextInput")) >= {"textinput", "text", "input"}
        assert set(analyze_terms("text_input")) >= {"text_input", "text", "input"}

    def test_decorator_and_package_names_are_kept_whole(self):
        terms = analyze_terms("@ohos.arkui.UIContext 与 @State")
        assert "@ohos.arkui.uicontext" in terms
        assert "@state" in terms

    def test_coverage_is_computed_case_insensitively(self):
        assert term_coverage("Navigation 传参", "navigation 与 传参 说明") == 1.0

    def test_coverage_uses_term_containment_not_substring(self):
        """子串匹配会让查询词「表」命中「表单」，把不相关内容判成相关。"""
        assert term_coverage("表", "表单提交说明") == 0.0

    def test_query_without_usable_terms_is_not_penalised(self):
        assert term_coverage("——！？", "任意文本") == 1.0


class TestThreshold:
    """SEA-009：低于阈值的内容不得进入主结果。"""

    def test_low_coverage_goes_to_exploratory_area(self):
        service = service_for(
            KeywordBackend(
                [
                    [
                        chunk("hit", match_text="Navigation 传参 说明", score=-9.0),
                        chunk("miss", match_text="完全无关", score=-8.0),
                    ]
                ]
            )
        )
        response = service.document_search("Navigation 传参")
        assert [h.chunk_id for h in response.results] == ["hit"]
        assert [h.chunk_id for h in response.exploratory] == ["miss"]

    def test_exploratory_is_excluded_from_the_main_result_counters(self):
        """探索性内容不得计入 returned / eligible_observed / has_more。"""
        service = service_for(
            KeywordBackend(
                [
                    [
                        chunk("hit", match_text="Navigation 传参 说明", score=-9.0),
                        chunk("miss", match_text="完全无关", score=-8.0),
                    ]
                ]
            )
        )
        response = service.document_search("Navigation 传参")
        assert (response.returned, response.eligible_observed) == (1, 1)
        assert response.observed_candidates == 2
        assert response.has_more is False

    def test_exploratory_chunks_are_folded_per_document_separately(self):
        first = replace(
            chunk("miss-a", match_text="完全无关", score=-9.0),
            document_id="doc-miss",
            revision_id="rev-miss",
        )
        second = replace(
            chunk("miss-b", match_text="仍然无关", score=-8.0),
            document_id="doc-miss",
            revision_id="rev-miss",
        )
        response = service_for(KeywordBackend([[first, second]])).document_search(
            "Navigation 传参"
        )

        assert response.results == ()
        assert [hit.chunk_id for hit in response.exploratory] == ["miss-a"]
        assert response.exploratory[0].document_match_count == 2
        assert response.returned == response.eligible_observed == 0

    def test_threshold_is_not_widened_by_display_rounding(self):
        """0.5999 会被格式化成 "0.60"；若从展示字符串反解析判定，会错误越过 0.6 阈值。"""
        embed = " ".join(["aaa", "bbb", "ccc", "ddd", "eee"])
        service = service_for(KeywordBackend([[chunk("c", match_text=embed, score=-1.0)]]))
        response = service.document_search("aaa bbb ccc ddd zzz yyy xxx www")
        assert response.results == ()
        assert len(response.exploratory) == 1

    def test_backend_without_index_text_is_rejected(self):
        """SEA-016：阈值必须在与索引一致的字段上算，缺该字段时不得静默按 0 处理。"""
        from arkts_wiki.index.backends.base import ChannelScore, ChunkCandidate

        broken = ChunkCandidate(
            document_id="d",
            revision_id="r",
            chunk_id="c",
            recall_channels=(RECALL_KEYWORD,),
            channel_scores=(ChannelScore(RECALL_KEYWORD, -1.0, "lower_is_better"),),
            snapshot_url="/c",
        )
        service = service_for(KeywordBackend([[broken]]))
        with pytest.raises(ConfigurationError, match="SEA-016"):
            service.document_search("任意查询")


class TestAuthorityBanding:
    """SEA-010：正式官方资料默认高于候选与实现证据。"""

    @staticmethod
    def _pages(first_authority: str, second_authority: str):
        return [
            [
                chunk("candidate", authority=first_authority, match_text="Grid 拖拽 排序", score=-20.0),
                chunk("official", authority=second_authority, match_text="Grid 拖拽 排序", score=-5.0),
            ]
        ]

    def test_lower_authority_cannot_outrank_higher(self):
        service = service_for(KeywordBackend(self._pages("C", "A")))
        response = service.document_search("Grid 拖拽 排序")
        assert [h.chunk_id for h in response.results] == ["official", "candidate"]

    def test_within_band_recall_order_is_preserved(self):
        service = service_for(KeywordBackend(self._pages("A", "A")))
        response = service.document_search("Grid 拖拽 排序")
        assert [h.chunk_id for h in response.results] == ["candidate", "official"]

    def test_disabled_ranking_leaves_recall_order_untouched(self):
        config = dict(CONFIG, ranking=dict(CONFIG["ranking"], enabled=False))
        service = SearchService(
            KeywordBackend(self._pages("C", "A")), config, capabilities=fake_capabilities()
        )
        response = service.document_search("Grid 拖拽 排序")
        assert [h.chunk_id for h in response.results] == ["candidate", "official"]

    def test_band_position_is_not_reported_as_a_rerank_score(self):
        """能力声明 rerank_enabled=false 时 rerank_score 必须为 null（附录 F）。"""
        service = service_for(KeywordBackend(self._pages("C", "A")))
        response = service.document_search("Grid 拖拽 排序")
        assert all(hit.rerank_score is None for hit in response.results)


class TestCallerContract:
    """AC-SEA-11：所有调用方同契约，同一命中的标识一致。"""

    @staticmethod
    def _backend():
        return KeywordBackend([[chunk("c1", match_text="Navigation 传参", score=-3.0)]])

    def test_identifiers_are_identical_across_callers(self):
        def ids(response):
            return [(h.document_id, h.revision_id, h.chunk_id) for h in response.results]

        first = service_for(self._backend()).document_search("Navigation 传参")
        second = service_for(self._backend()).ai_search("Navigation 传参")
        assert ids(first) == ids(second)
        # 两个入口共享命中契约与事实标识，但 AI 为保留多段证据使用切片粒度；
        # query_id 必须区分会产生不同结果集合的查询模式，才能准确回放。
        assert first.query_id != second.query_id

    def test_document_search_folds_chunks_but_ai_search_keeps_evidence(self):
        first = replace(
            chunk("first", match_text="Web 组件 嵌套 滚动"),
            document_id="doc-shared",
            revision_id="rev-shared",
        )
        second = replace(
            chunk("second", match_text="Web 组件 嵌套 滚动"),
            document_id="doc-shared",
            revision_id="rev-shared",
        )

        document = service_for(KeywordBackend([[first, second]])).document_search(
            "Web 组件 嵌套 滚动"
        )
        ai = service_for(KeywordBackend([[first, second]])).ai_search(
            "Web 组件 嵌套 滚动"
        )

        assert [hit.chunk_id for hit in document.results] == ["first"]
        assert [hit.document_match_count for hit in document.results] == [2]
        assert [hit.chunk_id for hit in ai.results] == ["first", "second"]
        assert [hit.document_match_count for hit in ai.results] == [2, 2]

    def test_ai_caller_has_no_private_field_set(self):
        """SEA-014 明令不得为 AI 单独维护不同字段集。"""
        doc = service_for(self._backend()).document_search("Navigation 传参").to_dict()
        ai = service_for(self._backend()).ai_search("Navigation 传参").to_dict()
        assert set(doc) == set(ai)
        assert set(doc["results"][0]) == set(ai["results"][0])

    def test_response_does_not_expose_the_caller(self):
        """调用方身份只作诊断留痕；进入响应会立刻招来按调用方裁剪字段的实现。"""
        payload = service_for(self._backend()).ai_search("Navigation 传参").to_dict()
        assert "entry" not in payload and "caller" not in payload

    def test_caller_is_recorded_for_diagnostics(self):
        recorded: list[dict] = []
        service = SearchService(
            self._backend(),
            CONFIG,
            capabilities=fake_capabilities(),
            query_log=recorded.append,
        )
        service.ai_search("Navigation 传参")
        assert recorded[0]["entry_type"] == CALLER_AI_TOOL
        assert "Navigation" not in str(recorded[0])

    @pytest.mark.parametrize(
        "caller", [CALLER_DOCUMENT_SEARCH, CALLER_REFERENCE_VIEW, CALLER_AI_TOOL]
    )
    def test_every_caller_shares_the_contract_version(self, caller):
        service = service_for(self._backend())
        response = service.search(
            SearchRequest(query="Navigation 传参", channels=(RECALL_KEYWORD,), caller=caller)
        )
        assert response.contract_version == CONTRACT_VERSION


class TestScenarioFacadeRemoved:
    """ADR-008：不得再存在独立场景检索路径。"""

    def test_scenario_entry_points_are_gone(self):
        service = service_for(KeywordBackend())
        assert not hasattr(service, "scenario_search")

    def test_missing_evidence_types_is_not_a_contract_field(self):
        response = service_for(KeywordBackend()).document_search("任意查询")
        assert "missing_evidence_types" not in response.to_dict()


class TestResultCount:
    """SEA-003：默认 10 条，允许 5/10/20。"""

    def test_rejects_unsupported_result_count(self):
        with pytest.raises(ConfigurationError, match="SEA-003"):
            service_for(KeywordBackend()).document_search("任意查询", limit=7)

    @pytest.mark.parametrize("count", [5, 10, 20])
    def test_accepts_declared_result_counts(self, count):
        response = service_for(KeywordBackend()).document_search("任意查询", limit=count)
        assert response.returned == 0
        assert response.requested_limit == count

    def test_limit_beyond_declared_max_is_rejected(self):
        service = service_for(KeywordBackend(), max_limit=5)
        with pytest.raises(ConfigurationError, match="max_limit"):
            service.document_search("任意查询", limit=10)


class TestDeduplication:
    """SEA-008：同一去重簇在 Top-K 默认最多展示一个主结果。"""

    def test_cluster_members_do_not_occupy_multiple_slots(self):
        service = service_for(
            KeywordBackend(
                [
                    [
                        chunk("mirror-a", match_text="Grid 拖拽 排序", score=-9.0, cluster="cl-1"),
                        chunk("mirror-b", match_text="Grid 拖拽 排序", score=-8.0, cluster="cl-1"),
                        chunk("other", match_text="Grid 拖拽 排序", score=-7.0),
                    ]
                ]
            )
        )
        response = service.document_search("Grid 拖拽 排序")
        assert [h.chunk_id for h in response.results] == ["mirror-a", "other"]
        assert response.eligible_observed == 2
        assert response.observed_candidates == 3

    def test_same_document_chunks_are_folded_and_counted(self):
        """同一文档只展示最高排名切片，命中数只计该文档自己的切片。"""
        first = replace(
            chunk("doc-a-first", match_text="Web 组件 嵌套 滚动", cluster="cl-1"),
            document_id="doc-a",
            revision_id="rev-a",
        )
        second = replace(
            chunk("doc-a-second", match_text="Web 组件 嵌套 滚动", cluster="cl-1"),
            document_id="doc-a",
            revision_id="rev-a",
        )
        mirror = replace(
            chunk("mirror", match_text="Web 组件 嵌套 滚动", cluster="cl-1"),
            document_id="doc-mirror",
            revision_id="rev-mirror",
        )
        other = chunk("other", match_text="Web 组件 嵌套 滚动")
        response = service_for(
            KeywordBackend([[first, second, mirror, other]])
        ).document_search("Web 组件 嵌套 滚动")

        assert [hit.chunk_id for hit in response.results] == ["doc-a-first", "other"]
        assert [hit.document_match_count for hit in response.results] == [2, 1]
        assert response.returned == response.eligible_observed == 2
        assert response.observed_candidates == 4

    def test_same_document_without_dedup_cluster_is_still_folded(self):
        first = replace(
            chunk("first", match_text="Web 组件 嵌套 滚动"),
            document_id="doc-shared",
            revision_id="rev-shared",
        )
        second = replace(
            chunk("second", match_text="Web 组件 嵌套 滚动"),
            document_id="doc-shared",
            revision_id="rev-shared",
        )
        response = service_for(
            KeywordBackend([[first, second]])
        ).document_search("Web 组件 嵌套 滚动")

        assert [hit.chunk_id for hit in response.results] == ["first"]
        assert response.results[0].document_match_count == 2
        assert response.returned == response.eligible_observed == 1

    def test_empty_clusters_are_not_merged_together(self):
        """dedup_cluster_id 为空时按类型主键视为独立簇。

        把所有空簇合并成一簇会让绝大多数结果只剩一条——最容易写出来也最难察觉。
        """
        service = service_for(
            KeywordBackend(
                [
                    [
                        chunk("a", match_text="Grid 拖拽 排序", score=-9.0),
                        chunk("b", match_text="Grid 拖拽 排序", score=-8.0),
                        chunk("c", match_text="Grid 拖拽 排序", score=-7.0),
                    ]
                ]
            )
        )
        response = service.document_search("Grid 拖拽 排序")
        assert [h.chunk_id for h in response.results] == ["a", "b", "c"]


class TestSymbolChannel:
    """REF-002 / REF-003：符号命中的条件必填字段。"""

    def test_symbol_hit_carries_extraction_facts(self):
        service = service_for(SymbolBackend([[symbol("s1", name="Column")]]))
        hit = service.reference_search("Column").results[0]
        assert hit.result_kind == RESULT_KIND_SYMBOL
        assert (hit.symbol_id, hit.symbol_name, hit.symbol_kind) == ("s1", "Column", "component")
        assert hit.extraction_mode == "declaration" and hit.symbol_confidence == 1.0
        assert hit.chunk_id is None

    def test_chunk_hit_must_not_carry_symbol_fields(self):
        with pytest.raises(ValueError, match="符号字段必须为 null"):
            SearchHit(
                result_kind=RESULT_KIND_CHUNK,
                document_id="d",
                revision_id="r",
                chunk_id="c",
                document_match_count=1,
                symbol_id="s",
                recall_channels=(RECALL_KEYWORD,),
            )

    def test_symbol_hit_requires_document_pair_or_neither(self):
        with pytest.raises(ValueError, match="同现同缺"):
            SearchHit(
                result_kind=RESULT_KIND_SYMBOL,
                document_id="d",
                revision_id=None,
                chunk_id=None,
                document_match_count=None,
                symbol_id="s",
                symbol_name="Column",
                symbol_kind="component",
                extraction_mode="declaration",
                symbol_confidence=1.0,
                recall_channels=(RECALL_SYMBOL,),
            )


class TestCapabilityEnforcement:
    """SEA-017：不支持的能力必须显式拒绝，不得静默忽略。"""

    def test_undeclared_channel_is_rejected(self):
        service = service_for(KeywordBackend())
        with pytest.raises(UnsupportedSearchCapability) as excinfo:
            service.search(SearchRequest(query="任意查询", channels=(RECALL_VECTOR,)))
        assert excinfo.value.capabilities == ("channel:vector",)
        assert excinfo.value.to_response("req-1").http_status == 422

    def test_disabled_conditional_filter_is_rejected(self):
        service = service_for(KeywordBackend())
        with pytest.raises(UnsupportedSearchCapability, match="sdk_version"):
            service.document_search(
                "任意查询",
                filters=(FilterExpression("sdk_version", OP_IN, ("5.0.5",)),),
            )

    def test_enabled_conditional_filter_passes(self):
        service = service_for(KeywordBackend(), enable_conditional=True)
        response = service.document_search(
            "任意查询", filters=(FilterExpression("sdk_version", OP_IN, ("5.0.5",)),)
        )
        assert response.degradation_notices == ()

    def test_unsupported_operator_is_rejected(self):
        service = service_for(KeywordBackend())
        with pytest.raises(UnsupportedSearchCapability, match="doc_type"):
            service.document_search(
                "任意查询",
                filters=(FilterExpression("doc_type", OP_ANY_OF, ("howto",)),),
            )

    def test_including_unknown_values_produces_an_auditable_notice(self):
        """§9.2：显式包含未知版本值是可安全降级的情形，必须留下警告而非静默放行。"""
        service = service_for(KeywordBackend())
        response = service.document_search(
            "任意查询",
            filters=(
                FilterExpression(
                    "arkts_language_version", OP_IN, ("1.2",), include_unknown=True
                ),
            ),
        )
        notice = response.degradation_notices[0]
        assert notice.code == "search_capability_degraded"
        assert notice.requested_capability == "filter:arkts_language_version:strict"
        assert "未知" in notice.impact

    def test_capabilities_are_intersected_with_the_backend(self):
        """冻结声明可能领先于当前后端；对外只能承诺两者都成立的部分。"""
        service = service_for(KeywordBackend())
        assert service.capabilities.supported_channels == (RECALL_KEYWORD,)

    def test_no_common_channel_fails_loudly(self):
        with pytest.raises(ConfigurationError, match="共同的召回通道"):
            SearchService(
                SymbolBackend(),
                CONFIG,
                capabilities=fake_capabilities(channels=(RECALL_KEYWORD,)),
            )
