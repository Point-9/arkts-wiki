"""契约与 Schema 的三方一致性（SRS 附录 F / ARCHITECTURE §3.5）。

附录 F 是**规范语义源**，Python 数据类是可执行表示，`schemas/` 里的 JSON Schema
是对外发布表示。三者只要有一处漏字段，破坏性变更就会在无人察觉的情况下发生。
因此把附录 F 的字段清单在此固化为常量，并逐字段比对另外两处。

注意这不是重复劳动：字段清单写在测试里，改契约就必须同时改这份清单，
而改清单的动作会强制作者回去确认附录 F 是否也改了。
"""

from __future__ import annotations

import json
import os
from dataclasses import fields

import pytest

from arkts_wiki.index.backends.base import RECALL_KEYWORD, RECALL_SYMBOL
from arkts_wiki.service import SearchService
from arkts_wiki.service.capabilities import FilterCapability, SearchCapabilities
from arkts_wiki.service.contracts import SOURCE_KINDS, SearchHit, SearchResponse
from arkts_wiki.service.search_errors import SearchErrorResponse
from tests.fakes.backends import KeywordBackend, SymbolBackend, chunk, symbol
from tests.fakes.capabilities import fake_capabilities

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCHEMA_DIR = os.path.join(REPO_ROOT, "schemas")

# 附录 F：search-contract-2.1.0 响应字段（含正式纳入的 exploratory[]）。
APPENDIX_F_RESPONSE_FIELDS = {
    "contract_version",
    "query_id",
    "capabilities_version",
    "knowledge_snapshot_id",
    "index_release_id",
    "threshold_version",
    "requested_limit",
    "returned",
    "results",
    "exploratory",
    "observed_candidates",
    "eligible_observed",
    "total_candidates",
    "total_candidates_relation",
    "has_more",
    "gap_notices",
    "degradation_notices",
    "service_truncated",
    "service_truncation_reason",
}

APPENDIX_F_HIT_FIELDS = {
    "result_kind",
    "document_id",
    "revision_id",
    "chunk_id",
    "document_match_count",
    "symbol_id",
    "title",
    "section_path",
    "snippet",
    "highlights",
    "locator",
    "source_id",
    "source_kind",
    "repo_path",
    "file_path",
    "manual_revision",
    "symbol_name",
    "symbol_kind",
    "signature",
    "runtime_flavor",
    "score",
    "rerank_score",
    "recall_channels",
    "match_reason",
    "authority_level",
    "lifecycle_state",
    "license_status",
    "platforms",
    "api_level_range",
    "arkts_language_version",
    "sdk_version",
    "corpus_dialect",
    "version_status",
    "version_evidence",
    "arkts_language_version_evidence",
    "doc_type",
    "language",
    "translation_of",
    "dedup_cluster_id",
    "is_primary",
    "snapshot_url",
    "upstream_url",
    "upstream_url_status",
    "source_commit",
    "source_commit_committed_at",
    "timestamps",
    "extraction_mode",
    "symbol_confidence",
}

APPENDIX_F_CAPABILITY_FIELDS = {
    "contract_version",
    "index_release_id",
    "supported_channels",
    "filters",
    "max_limit",
    "rerank_enabled",
}

APPENDIX_F_FILTER_FIELDS = {
    "field",
    "operators",
    "unknown_policy",
    "applicability_rule_version",
    "covered_count",
    "applicable_count",
    "measured_coverage",
    "coverage_threshold",
    "enabled",
}

APPENDIX_F_ERROR_FIELDS = {
    "contract_version",
    "error_code",
    "http_status",
    "message",
    "unsupported_capabilities",
    "request_id",
}


def _schema(name: str) -> dict:
    with open(os.path.join(SCHEMA_DIR, name), encoding="utf-8") as handle:
        return json.load(handle)


def _names(dataclass_type) -> set[str]:
    return {item.name for item in fields(dataclass_type)}


class TestFieldSets:
    def test_response_matches_appendix_f(self):
        assert _names(SearchResponse) == APPENDIX_F_RESPONSE_FIELDS

    def test_hit_matches_appendix_f(self):
        assert _names(SearchHit) == APPENDIX_F_HIT_FIELDS

    def test_capabilities_match_appendix_f(self):
        assert _names(SearchCapabilities) == APPENDIX_F_CAPABILITY_FIELDS
        assert _names(FilterCapability) == APPENDIX_F_FILTER_FIELDS

    def test_error_matches_appendix_f(self):
        assert _names(SearchErrorResponse) == APPENDIX_F_ERROR_FIELDS

    def test_removed_1_0_fields_are_really_gone(self):
        """2.0.0 是主版本升级：这些字段必须消失，不能只是「不再填写」。"""
        stale = {"entry", "query", "truncated", "truncation_reason",
                 "missing_evidence_types", "retrieval_profile_version"}
        assert stale & _names(SearchResponse) == set()
        assert {"recall_channel", "arkts_version"} & _names(SearchHit) == set()


class TestJsonSchemaMirrorsDataclass:
    @pytest.mark.parametrize(
        "name, expected",
        [
            ("search_response-2.1.0.schema.json", APPENDIX_F_RESPONSE_FIELDS),
            ("search_capabilities-1.0.0.schema.json", APPENDIX_F_CAPABILITY_FIELDS),
            ("search_error-1.0.0.schema.json", APPENDIX_F_ERROR_FIELDS),
        ],
    )
    def test_top_level_required_fields(self, name, expected):
        schema = _schema(name)
        assert set(schema["required"]) == expected
        assert set(schema["properties"]) == expected

    def test_hit_definition_matches(self):
        hit = _schema("search_response-2.1.0.schema.json")["$defs"]["hit"]
        assert set(hit["required"]) == APPENDIX_F_HIT_FIELDS
        assert set(hit["properties"]) == APPENDIX_F_HIT_FIELDS

    def test_filter_definition_matches(self):
        item = _schema("search_capabilities-1.0.0.schema.json")["properties"]["filters"]["items"]
        assert set(item["required"]) == APPENDIX_F_FILTER_FIELDS

    def test_source_kind_enum_matches_service_contract(self):
        """`file_external` 必须与服务契约同步，不得只修 Schema 一侧。"""
        enum = _schema("search_response-2.1.0.schema.json")["$defs"]["hit"][
            "properties"
        ]["source_kind"]["enum"]
        assert enum == [None, *SOURCE_KINDS]


class TestLiveResponseValidates:
    """真实响应必须通过对外发布的 Schema，而不只是通过数据类构造。"""

    CONFIG = {
        "retrieval_profile_version": "test-profile-1",
        "default_result_count": 10,
        "allowed_result_counts": [5, 10, 20],
        "relevance_threshold": {"min_term_coverage": 0.6, "computed_on": "embed_text"},
        "ranking": {"enabled": True, "authority_order": ["A", "B", "C", "D"]},
    }

    def _document_response(self):
        backend = KeywordBackend(
            [
                [
                    chunk("c1", match_text="Navigation 传参 说明", score=-3.0),
                    chunk("c2", match_text="完全无关", score=-2.0),
                ]
            ]
        )
        service = SearchService(
            backend, self.CONFIG, capabilities=fake_capabilities(channels=(RECALL_KEYWORD,))
        )
        return service.document_search("Navigation 传参")

    def test_response_validates_against_published_schema(self):
        jsonschema = pytest.importorskip("jsonschema")
        payload = json.loads(json.dumps(self._document_response().to_dict()))
        jsonschema.validate(payload, _schema("search_response-2.1.0.schema.json"))

    def test_capabilities_validate_against_published_schema(self):
        jsonschema = pytest.importorskip("jsonschema")
        payload = json.loads(json.dumps(fake_capabilities().to_dict()))
        jsonschema.validate(payload, _schema("search_capabilities-1.0.0.schema.json"))

    def test_symbol_hit_validates(self):
        jsonschema = pytest.importorskip("jsonschema")
        service = SearchService(
            SymbolBackend([[symbol("s1")]]),
            self.CONFIG,
            capabilities=fake_capabilities(channels=(RECALL_SYMBOL,)),
        )
        payload = json.loads(json.dumps(service.reference_search("Column").to_dict()))
        jsonschema.validate(payload, _schema("search_response-2.1.0.schema.json"))

    def test_error_body_validates(self):
        jsonschema = pytest.importorskip("jsonschema")
        body = SearchErrorResponse(
            error_code="unsupported_search_capability",
            message="未启用向量通道",
            unsupported_capabilities=("channel:vector",),
            request_id="req-1",
        ).to_dict()
        jsonschema.validate(json.loads(json.dumps(body)), _schema("search_error-1.0.0.schema.json"))
