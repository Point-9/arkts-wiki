"""跨通道融合与版本化重排（SEA-001 / SEA-010 / AC-SEA-05）。"""

from __future__ import annotations

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.index.backends.base import RECALL_KEYWORD, RECALL_SYMBOL, RECALL_VECTOR
from arkts_wiki.service.contracts import RESULT_KIND_CHUNK, SearchHit
from arkts_wiki.service.fusion import RRF_K, FusionProfile, reciprocal_rank_fusion
from arkts_wiki.service.rerank import (
    DEFAULT_FEATURE_WEIGHTS,
    RERANK_PROFILE_VERSION,
    FeatureReranker,
)


def _hit(chunk_id: str, **overrides) -> SearchHit:
    payload = {
        "result_kind": RESULT_KIND_CHUNK,
        "document_id": f"doc-{chunk_id}",
        "revision_id": f"rev-{chunk_id}",
        "chunk_id": chunk_id,
        "document_match_count": 1,
        "recall_channels": (RECALL_KEYWORD,),
        "authority_level": "A",
        "lifecycle_state": "active",
        "version_status": "explicit",
        "title": f"标题 {chunk_id}",
    }
    payload.update(overrides)
    return SearchHit(**payload)


class TestReciprocalRankFusion:
    def test_single_channel_follows_rank_order(self):
        scores = reciprocal_rank_fusion({RECALL_KEYWORD: ["a", "b", "c"]})
        assert scores["a"] > scores["b"] > scores["c"]

    def test_multi_channel_agreement_outranks_single_channel_lead(self):
        """两条通道都认可的结果应压过只有一条通道排第一的结果——这正是融合的意义。"""
        scores = reciprocal_rank_fusion(
            {
                RECALL_KEYWORD: ["only_keyword", "shared"],
                RECALL_VECTOR: ["shared", "only_vector"],
            }
        )
        assert scores["shared"] > scores["only_keyword"] > scores["only_vector"]

    def test_scores_never_use_raw_channel_scores(self):
        """RRF 只看名次：同一名次的结果得分相同，与后端量纲无关。"""
        first = reciprocal_rank_fusion({RECALL_KEYWORD: ["x"]})
        second = reciprocal_rank_fusion({RECALL_VECTOR: ["y"]})
        assert first["x"] == second["y"] == pytest.approx(1 / (RRF_K + 1))

    def test_profile_declares_the_constant(self):
        profile = FusionProfile().to_dict()
        assert profile["method"] == "reciprocal_rank_fusion"
        assert profile["k"] == 60
        assert "标定" in profile["rationale"]


class TestFeatureReranker:
    @pytest.fixture()
    def reranker(self) -> FeatureReranker:
        return FeatureReranker()

    def test_score_is_normalised(self, reranker):
        score = reranker.score(_hit("c1"), fusion_score=1.0, anchors=("标题 c1",))
        assert score == pytest.approx(1.0)
        floor = reranker.score(
            _hit("c2", authority_level=None, lifecycle_state="archived",
                 version_status="unknown", title=None),
            fusion_score=0.0,
            anchors=(),
        )
        assert 0.0 <= floor < 1.0

    def test_exact_anchor_dominates_every_lower_feature(self):
        """次序编码：16 > 8+4+2+1，上位特征的满级差异不可能被下位特征之和抵消。"""
        reranker = FeatureReranker()
        anchored = reranker.score(
            _hit("a", authority_level="D", lifecycle_state="archived",
                 version_status="unknown", title="Column"),
            fusion_score=0.0,
            anchors=("Column",),
        )
        unanchored = reranker.score(_hit("b"), fusion_score=1.0, anchors=("Column",))
        assert anchored > unanchored

    def test_symbol_name_counts_as_an_anchor(self, reranker):
        hit = SearchHit(
            result_kind="symbol",
            document_id=None,
            revision_id=None,
            chunk_id=None,
            document_match_count=None,
            symbol_id="s1",
            symbol_name="Column",
            symbol_kind="component",
            extraction_mode="declaration",
            symbol_confidence=1.0,
            recall_channels=(RECALL_SYMBOL,),
            authority_level="A",
        )
        assert reranker.score(hit, fusion_score=0.0, anchors=("column",)) > reranker.score(
            hit, fusion_score=0.0, anchors=("其他",)
        )

    def test_fusion_only_breaks_ties(self, reranker):
        high = reranker.score(_hit("a"), fusion_score=1.0, anchors=())
        low = reranker.score(_hit("b"), fusion_score=0.0, anchors=())
        assert high > low
        # 但它压不过版本适用性
        stale = reranker.score(
            _hit("c", version_status="unknown"), fusion_score=1.0, anchors=()
        )
        assert low > stale

    def test_missing_feature_is_rejected(self):
        """缺项会让该维度静默失效，必须显式置 0 而不是省略。"""
        weights = {k: v for k, v in DEFAULT_FEATURE_WEIGHTS.items() if k != "fusion"}
        with pytest.raises(ConfigurationError, match="缺少特征"):
            FeatureReranker(weights=weights)

    def test_unknown_feature_is_rejected(self):
        with pytest.raises(ConfigurationError, match="未知重排特征"):
            FeatureReranker(weights={**DEFAULT_FEATURE_WEIGHTS, "popularity": 1})

    def test_profile_declares_weights_are_ordinal(self):
        profile = FeatureReranker().profile.to_dict()
        assert profile["rerank_profile_version"] == RERANK_PROFILE_VERSION
        assert profile["weights"] == dict(DEFAULT_FEATURE_WEIGHTS)
        assert "次序编码" in profile["weight_semantics"]
        assert any("SEA-010" in item for item in profile["hard_constraints"])
