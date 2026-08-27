"""OpenSearch 后端契约（ARCHITECTURE §8 / SEA-015 / SEA-017）。

用**假客户端**验证查询构造与候选装配：这些是后端自己的逻辑，与集群是否可用无关。
真实集群上的双后端分数对比属于回归资产，见
``tests/regression/test_p5_dual_backend.py``（集群不可用时跳过）。
"""

from __future__ import annotations

from typing import Any

import pytest

from arkts_wiki.analysis import default_analyzer
from arkts_wiki.errors import ConfigurationError
from arkts_wiki.index.backends.base import (
    EXECUTION_NATIVE_HYBRID,
    OP_ANY_OF,
    OP_IN,
    OP_RANGE,
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    RECALL_VECTOR,
    CandidateRequest,
    FilterExpression,
)
from arkts_wiki.index.backends.opensearch import (
    NATIVE_FUSION_PROFILE,
    OPENSEARCH_ANALYZER,
    OpenSearchSearchBackend,
    chunk_index_mapping,
    symbol_index_mapping,
)

RELEASE = "rel-os-test"


class FakeClient:
    """记录收到的查询体，并按索引返回预置命中。"""

    def __init__(self, hits: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.hits = hits or {}
        self.requests: list[tuple[str, dict[str, Any], Any]] = []

    def search(self, *, index: str, body: dict[str, Any], params: Any = None):
        self.requests.append((index, body, params))
        found = self.hits.get(index, [])
        return {"hits": {"total": {"value": len(found)}, "hits": found}}


class FakeEmbedder:
    model_id = "fake-embedder"
    dimension = 4

    def embed(self, texts):
        import numpy as np

        return np.ones((len(texts), self.dimension), dtype="float32") / 2.0

    def profile(self):
        return {"embedding_model": self.model_id, "dimension": self.dimension}


def _chunk_hit(chunk_id: str, score: float = 1.5) -> dict[str, Any]:
    return {
        "_id": chunk_id,
        "_score": score,
        "_source": {
            "chunk_id": chunk_id,
            "document_id": f"doc-{chunk_id}",
            "revision_id": f"rev-{chunk_id}",
            "title": f"标题 {chunk_id}",
            "snapshot_url": f"/c/{chunk_id}",
            "platforms": ["openharmony"],
            "authority_level": "A",
            "line_start": 1,
            "line_end": 5,
            "embed_text": "状态管理 说明",
            "source_kind": "git",
        },
    }


def _symbol_hit(symbol_id: str) -> dict[str, Any]:
    return {
        "_id": symbol_id,
        "_score": 9.0,
        "_source": {
            "symbol_id": symbol_id,
            "name": "Column",
            "kind": "component",
            "extraction_mode": "declaration",
            "symbol_confidence": 1.0,
            "snapshot_url": f"/s/{symbol_id}",
            "authority_level": "A",
            "source_kind": "git",
        },
    }


def _backend(client: FakeClient, **kwargs) -> OpenSearchSearchBackend:
    return OpenSearchSearchBackend(
        client,
        chunk_index="chunks",
        symbol_index="symbols",
        release_id=RELEASE,
        analyzer=default_analyzer("config"),
        **kwargs,
    )


def _request(**overrides) -> CandidateRequest:
    payload = {
        "index_release_id": RELEASE,
        "query": "状态管理 说明",
        "channels": (RECALL_KEYWORD,),
        "limit": 10,
    }
    payload.update(overrides)
    return CandidateRequest(**payload)


class TestMapping:
    def test_tokens_field_is_not_re_analysed(self):
        """集群侧再分词一次会打碎 SEA-015 要求整体保留的 token。"""
        properties = chunk_index_mapping()["mappings"]["properties"]
        assert properties["tokens"]["analyzer"] == OPENSEARCH_ANALYZER
        assert symbol_index_mapping()["mappings"]["properties"]["tokens"]["analyzer"] == (
            OPENSEARCH_ANALYZER
        )

    def test_vector_field_only_exists_when_dimension_is_known(self):
        assert "vector" not in chunk_index_mapping()["mappings"]["properties"]
        mapping = chunk_index_mapping(512)["mappings"]["properties"]["vector"]
        assert mapping["dimension"] == 512
        # 向量已 L2 归一化，内积即余弦；改成 l2 会与 higher_is_better 的声明矛盾
        assert mapping["method"]["space_type"] == "innerproduct"

    def test_filter_fields_are_keyword_typed(self):
        properties = chunk_index_mapping()["mappings"]["properties"]
        for field in ("platforms", "doc_type", "authority_level", "lifecycle_state"):
            assert properties[field]["type"] == "keyword", field


class TestCapabilities:
    def test_vector_channel_requires_an_embedder(self):
        assert RECALL_VECTOR not in _backend(FakeClient()).capabilities().supported_channels
        with_vectors = _backend(FakeClient(), embedder=FakeEmbedder())
        assert RECALL_VECTOR in with_vectors.capabilities().supported_channels

    def test_native_fusion_profile_is_declared_only_when_enabled(self):
        assert _backend(FakeClient()).capabilities().native_fusion_profiles == ()
        hybrid = _backend(
            FakeClient(), native_hybrid=True, search_pipeline="hybrid-pipeline"
        )
        assert hybrid.capabilities().native_fusion_profiles == (NATIVE_FUSION_PROFILE,)

    def test_native_hybrid_without_pipeline_is_rejected(self):
        """融合的归一化方式属于集群配置，不写进清单就无法解释分数。"""
        with pytest.raises(ConfigurationError, match="search pipeline"):
            _backend(FakeClient(), native_hybrid=True)

    def test_scores_are_higher_is_better(self):
        semantics = _backend(FakeClient()).capabilities().score_semantics_by_channel
        assert semantics[RECALL_KEYWORD] == "higher_is_better"


class TestQueryConstruction:
    def test_query_is_analysed_before_being_sent(self):
        """查询词由 Python 侧分析器切好；集群只做 whitespace 切分（SEA-015）。"""
        client = FakeClient()
        _backend(client).search(_request())
        _, body, _ = client.requests[0]
        tokens = body["query"]["match"]["tokens"]["query"].split()
        assert "状态管理" in tokens

    def test_exact_anchors_are_boosted_on_the_symbol_channel(self):
        client = FakeClient()
        _backend(client).search(_request(query="Column", channels=(RECALL_SYMBOL,)))
        _, body, _ = client.requests[0]
        should = body["query"]["bool"]["should"]
        assert should[0]["terms"]["name"] == ["Column"]
        assert should[0]["terms"]["boost"] > should[1]["terms"]["boost"]

    def test_filters_become_a_bool_filter_clause(self):
        client = FakeClient()
        _backend(client).search(
            _request(filters=(FilterExpression("platform", OP_ANY_OF, ("harmonyos",)),))
        )
        _, body, _ = client.requests[0]
        assert body["query"]["bool"]["filter"] == [{"terms": {"platforms": ["harmonyos"]}}]

    def test_range_filter_maps_to_range_query(self):
        client = FakeClient()
        _backend(client).search(
            _request(filters=(FilterExpression("api_level", OP_RANGE, lower=12, upper=20),))
        )
        _, body, _ = client.requests[0]
        # api_level 属于版本过滤，因此外层还包着 §9.2 的未解析状态排除
        clause = body["query"]["bool"]["filter"][0]["bool"]
        assert clause["must"][0]["range"]["api_level_min"] == {"gte": 12, "lte": 20}

    def test_non_version_range_filter_is_not_wrapped(self):
        client = FakeClient()
        _backend(client).search(
            _request(filters=(FilterExpression("published_at", OP_RANGE, lower="2026-01"),))
        )
        _, body, _ = client.requests[0]
        assert body["query"]["bool"]["filter"][0]["range"]["published_at"] == {
            "gte": "2026-01"
        }

    def test_strict_version_filter_excludes_unresolved_statuses(self):
        """§9.2：严格版本过滤默认排除 explicit_unparsed / unknown。"""
        client = FakeClient()
        _backend(client).search(
            _request(
                filters=(FilterExpression("arkts_language_version", OP_IN, ("1.2",)),)
            )
        )
        _, body, _ = client.requests[0]
        clause = body["query"]["bool"]["filter"][0]["bool"]
        assert clause["must_not"][0]["terms"]["version_status"] == [
            "explicit_unparsed",
            "unknown",
        ]

    def test_include_unknown_widens_instead_of_excluding(self):
        client = FakeClient()
        _backend(client).search(
            _request(
                filters=(
                    FilterExpression(
                        "arkts_language_version", OP_IN, ("1.2",), include_unknown=True
                    ),
                )
            )
        )
        _, body, _ = client.requests[0]
        should = body["query"]["bool"]["filter"][0]["bool"]["should"]
        assert any("must_not" in str(item) for item in should)

    def test_vector_channel_sends_a_knn_query(self):
        client = FakeClient()
        _backend(client, embedder=FakeEmbedder()).search(
            _request(channels=(RECALL_VECTOR,))
        )
        _, body, _ = client.requests[0]
        assert body["query"]["knn"]["vector"]["vector"] == [0.5, 0.5, 0.5, 0.5]


class TestCandidateAssembly:
    def test_chunk_candidate_carries_contract_fields(self):
        client = FakeClient({"chunks": [_chunk_hit("c1")]})
        page = _backend(client).search(_request())
        candidate = page.candidates[0]
        assert candidate.result_kind == "chunk"
        assert candidate.primary_id == "c1"
        assert candidate.platforms == ("openharmony",)
        assert candidate.recall_channels == (RECALL_KEYWORD,)

    def test_symbol_candidate_carries_extraction_facts(self):
        client = FakeClient({"symbols": [_symbol_hit("s1")]})
        page = _backend(client).search(_request(channels=(RECALL_SYMBOL,)))
        candidate = page.candidates[0]
        assert candidate.symbol_name == "Column"
        assert candidate.extraction_mode == "declaration"

    def test_native_hybrid_marks_the_fusion_profile(self):
        """原生混合分数不得伪装成某一单通道原始分（ARCHITECTURE §8）。"""
        client = FakeClient({"chunks": [_chunk_hit("c1")]})
        backend = _backend(
            client,
            embedder=FakeEmbedder(),
            native_hybrid=True,
            search_pipeline="hybrid-pipeline",
        )
        page = backend.search(
            _request(
                channels=(RECALL_KEYWORD, RECALL_VECTOR),
                execution_mode=EXECUTION_NATIVE_HYBRID,
            )
        )
        candidate = page.candidates[0]
        assert candidate.native_fusion_profile == NATIVE_FUSION_PROFILE
        assert set(candidate.recall_channels) == {RECALL_KEYWORD, RECALL_VECTOR}

    def test_native_hybrid_is_refused_when_not_configured(self):
        with pytest.raises(ConfigurationError, match="原生混合"):
            _backend(FakeClient()).search(
                _request(execution_mode=EXECUTION_NATIVE_HYBRID)
            )

    def test_unsupported_channel_is_refused(self):
        with pytest.raises(ConfigurationError, match="vector"):
            _backend(FakeClient()).search(_request(channels=(RECALL_VECTOR,)))
