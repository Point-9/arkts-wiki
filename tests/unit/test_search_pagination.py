"""分页、K+1 探测与后端可替换性（附录 F / ARCHITECTURE §8）。

三类断言：

1. **K+1 探测**：``has_more`` 必须由「已证明存在第 K+1 条不同簇主结果」或
   「已证明候选耗尽」得出，不得靠本页条数猜。
2. **截断语义**：普通 Top-K 限制绝不能置 ``service_truncated``；
   只有服务限制导致结果不完整时才置真，且此时 ``has_more`` 必须诚实地变成 null。
3. **后端可替换**：关键词、符号、仅向量、原生混合四种后端下，
   SearchService 的控制流完全相同——替换实现只改变装配与配置。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

import pytest

from arkts_wiki.index.backends.base import (
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    RECALL_VECTOR,
    RELATION_EQ,
    RELATION_GTE,
    CandidatePage,
    CandidateRequest,
)
from arkts_wiki.service import SearchRequest, SearchService
from tests.fakes.backends import (
    KeywordBackend,
    NativeHybridBackend,
    RecordingBackend,
    SymbolBackend,
    VectorOnlyBackend,
    chunk,
    symbol,
)
from tests.fakes.capabilities import fake_capabilities

CONFIG = {
    "retrieval_profile_version": "test-profile-1",
    "default_result_count": 10,
    "allowed_result_counts": [5, 10, 20],
    "relevance_threshold": {"min_term_coverage": 0.6, "computed_on": "embed_text"},
    "ranking": {"enabled": True, "authority_order": ["A", "B", "C", "D"]},
}

MATCH = "Navigation 传参"


def _pages(count: int, per_page: int = 2) -> list[list]:
    items = [
        chunk(f"c{index}", match_text=f"{MATCH} 第{index}段", score=-float(index))
        for index in range(count)
    ]
    return [items[start : start + per_page] for start in range(0, count, per_page)] or [[]]


def _service(backend, **kwargs) -> SearchService:
    return SearchService(backend, CONFIG, capabilities=fake_capabilities(**kwargs))


class TestKPlusOneProbing:
    def test_pages_until_the_k_plus_first_result_is_proven(self):
        backend = KeywordBackend(_pages(10, per_page=2))
        response = _service(backend).document_search(MATCH, limit=5)
        assert response.returned == 5
        assert response.has_more is True
        # 5 条主结果 + 至少 1 条证明 -> 3 页 6 条即可停，不必翻完 5 页
        assert len(backend.requests) == 3
        assert response.eligible_observed == 6

    def test_exhausted_candidates_yield_has_more_false(self):
        backend = KeywordBackend(_pages(3, per_page=2))
        response = _service(backend).document_search(MATCH, limit=5)
        assert response.returned == 3
        assert response.has_more is False
        assert response.eligible_observed == 3

    def test_same_document_chunks_do_not_false_positive_k_plus_one(self):
        items = [
            replace(
                chunk(f"same-{index}", match_text=f"{MATCH} 说明"),
                document_id="doc-shared",
                revision_id="rev-shared",
            )
            for index in range(6)
        ]
        items.extend(
            chunk(f"distinct-{index}", match_text=f"{MATCH} 说明")
            for index in range(5)
        )
        pages = [items[start : start + 2] for start in range(0, len(items), 2)]

        response = _service(KeywordBackend(pages)).document_search(MATCH, limit=5)

        assert response.returned == 5
        assert response.eligible_observed == 6
        assert response.has_more is True
        assert response.results[0].document_match_count == 6

    def test_document_folding_can_probe_beyond_the_old_eight_page_guard(self):
        """文档级 K+1 证明不能沿用仅适合切片级结果的 8 页预算。"""
        same_document = [
            replace(
                chunk(f"same-{index}", match_text=f"{MATCH} 说明"),
                document_id="doc-shared",
                revision_id="rev-shared",
            )
            for index in range(18)
        ]
        distinct = [
            chunk(f"distinct-{index}", match_text=f"{MATCH} 说明")
            for index in range(5)
        ]
        items = [*same_document, *distinct]
        pages = [items[start : start + 2] for start in range(0, len(items), 2)]

        response = _service(KeywordBackend(pages)).document_search(MATCH, limit=5)

        assert response.returned == 5
        assert response.eligible_observed == 6
        assert response.has_more is True
        assert response.service_truncated is False
        assert response.results[0].document_match_count == 18

    def test_ai_chunk_results_stop_after_k_plus_one_without_document_probing(self):
        items = [
            replace(
                chunk(f"same-{index}", match_text=f"{MATCH} 说明"),
                document_id="doc-shared",
                revision_id="rev-shared",
            )
            for index in range(20)
        ]
        backend = KeywordBackend(
            [items[start : start + 2] for start in range(0, len(items), 2)]
        )

        response = _service(backend).ai_search(MATCH, limit=5)

        assert response.returned == 5
        assert response.eligible_observed == 6
        assert response.has_more is True
        assert len(backend.requests) == 3
        assert all(hit.document_match_count == 6 for hit in response.results)

    def test_cursor_is_forwarded_unchanged(self):
        backend = KeywordBackend(_pages(6, per_page=2))
        _service(backend).document_search(MATCH, limit=5)
        assert [request.cursor for request in backend.requests] == [None, "1", "2"]

    def test_normal_top_k_is_not_reported_as_truncation(self):
        """普通返回量限制不构成服务截断（附录 F）。"""
        response = _service(KeywordBackend(_pages(20, per_page=5))).document_search(
            MATCH, limit=5
        )
        assert response.service_truncated is False
        assert response.service_truncation_reason is None
        assert response.has_more is True

    def test_exploratory_results_do_not_prove_k_plus_one(self):
        """低于阈值的内容不得用来证明「还有更多主结果」。"""
        pages = [
            [chunk("hit", match_text=f"{MATCH} 说明", score=-1.0)],
            [chunk("miss", match_text="完全无关", score=-2.0)],
        ]
        response = _service(KeywordBackend(pages)).document_search(MATCH, limit=5)
        assert response.returned == 1
        assert response.has_more is False
        assert [hit.chunk_id for hit in response.exploratory] == ["miss"]


class TestServiceTruncation:
    class _EndlessBackend(RecordingBackend):
        """永远声称还有候选，却不再给出新内容。"""

        backend_id = "fake-endless"

        def search(self, request: CandidateRequest) -> CandidatePage:
            self.requests.append(request)
            return CandidatePage(
                candidates=(),
                observed_candidates=0,
                total_candidates=999,
                total_candidates_relation=RELATION_GTE,
                backend_has_more=True,
                next_cursor="next",
            )

    class _UnprovableBackend(RecordingBackend):
        """后端无法证明是否还有候选（backend_has_more=None）。"""

        backend_id = "fake-unprovable"

        def search(self, request: CandidateRequest) -> CandidatePage:
            self.requests.append(request)
            return CandidatePage(
                candidates=(chunk("only", match_text=f"{MATCH} 说明", score=-1.0),),
                observed_candidates=1,
                total_candidates=None,
                total_candidates_relation="unknown",
                backend_has_more=None,
            )

    def test_page_guard_marks_response_size_guard(self):
        response = _service(self._EndlessBackend()).document_search(MATCH, limit=5)
        assert response.service_truncated is True
        assert response.service_truncation_reason == "response_size_guard"
        assert response.has_more is None

    def test_unprovable_backend_never_claims_exhausted(self):
        """结果可能不完整时返回 null，绝不能返回 false。"""
        response = _service(self._UnprovableBackend()).document_search(MATCH, limit=5)
        assert response.service_truncated is True
        assert response.service_truncation_reason == "backend_hard_limit"
        assert response.has_more is None
        assert response.total_candidates is None
        assert response.total_candidates_relation == "unknown"


class TestCandidateTotals:
    def test_totals_are_not_accumulated_across_pages(self):
        """后端每页报的是同一查询的总数，累加会让翻页越多总数越大。"""
        response = _service(KeywordBackend(_pages(10, per_page=2))).document_search(
            MATCH, limit=5
        )
        assert response.total_candidates == 10
        assert response.total_candidates_relation == RELATION_EQ

    def test_counter_monotonicity_holds(self):
        """returned <= eligible_observed <= observed_candidates（附录 F）。"""
        pages = [
            [
                chunk("a", match_text=f"{MATCH} 说明", score=-1.0, cluster="cl"),
                chunk("b", match_text=f"{MATCH} 说明", score=-2.0, cluster="cl"),
                chunk("noise", match_text="完全无关", score=-3.0),
            ]
        ]
        response = _service(KeywordBackend(pages)).document_search(MATCH, limit=5)
        assert response.returned == 1
        assert response.eligible_observed == 1
        assert response.observed_candidates == 3


class TestBackendSubstitutability:
    """ARCHITECTURE §8：四种后端形态下 SearchService 控制流不变。"""

    CASES = {
        "keyword": (KeywordBackend, (RECALL_KEYWORD,)),
        "symbol": (SymbolBackend, (RECALL_SYMBOL,)),
        "vector": (VectorOnlyBackend, (RECALL_VECTOR,)),
        "native_hybrid": (
            NativeHybridBackend,
            (RECALL_KEYWORD, RECALL_SYMBOL, RECALL_VECTOR),
        ),
    }

    @staticmethod
    def _candidates(channels: Sequence[str]):
        if channels == (RECALL_SYMBOL,):
            return [[symbol("s1"), symbol("s2", name="Row")]]
        primary = channels[0]
        return [
            [
                chunk("c1", match_text=f"{MATCH} 说明", score=-1.0, channel=primary,
                      semantics="higher_is_better" if primary == RECALL_VECTOR else "lower_is_better"),
                chunk("c2", match_text=f"{MATCH} 详解", score=-2.0, channel=primary,
                      semantics="higher_is_better" if primary == RECALL_VECTOR else "lower_is_better"),
            ]
        ]

    @pytest.mark.parametrize("name", sorted(CASES))
    def test_same_control_flow_for_every_backend(self, name):
        factory, channels = self.CASES[name]
        backend = factory(self._candidates(channels))
        service = SearchService(
            backend, CONFIG, capabilities=fake_capabilities(channels=channels)
        )
        response = service.search(
            SearchRequest(query=MATCH, channels=channels, limit=5)
        )
        # 同一次调用 -> 恰好一轮后端调用，且请求参数只在通道上不同
        assert len(backend.requests) == 1
        request = backend.requests[0]
        assert (request.query, request.limit, request.filters) == (MATCH, 5, ())
        assert request.channels == channels
        assert request.execution_mode == "per_channel"
        # 装配结果的契约形状完全一致
        assert response.contract_version == "search-contract-2.1.0"
        assert response.returned == 2
        assert response.has_more is False
        assert all(hit.rerank_score is None for hit in response.results)

    @pytest.mark.parametrize("name", sorted(CASES))
    def test_response_field_set_is_identical(self, name):
        factory, channels = self.CASES[name]
        service = SearchService(
            factory(self._candidates(channels)),
            CONFIG,
            capabilities=fake_capabilities(channels=channels),
        )
        payload = service.search(
            SearchRequest(query=MATCH, channels=channels, limit=5)
        ).to_dict()
        reference = SearchService(
            KeywordBackend(self._candidates((RECALL_KEYWORD,))),
            CONFIG,
            capabilities=fake_capabilities(channels=(RECALL_KEYWORD,)),
        ).document_search(MATCH, limit=5).to_dict()
        assert set(payload) == set(reference)
        assert set(payload["results"][0]) == set(reference["results"][0])

    def test_recall_channels_reflect_the_actual_backend(self):
        backend = VectorOnlyBackend(self._candidates((RECALL_VECTOR,)))
        service = SearchService(
            backend, CONFIG, capabilities=fake_capabilities(channels=(RECALL_VECTOR,))
        )
        response = service.search(SearchRequest(query=MATCH, channels=(RECALL_VECTOR,)))
        assert all(hit.recall_channels == (RECALL_VECTOR,) for hit in response.results)
