"""HTTP 薄封装（ADR-004 / SEA-017 / 附录 F）。

薄封装只做传输与错误码映射。因此测试断言两件事：
响应体逐字段符合对外发布的 JSON Schema；不支持的能力返回冻结的 422 错误体，
且**不会**同时返回成功体。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.index.backends.base import RECALL_KEYWORD
from arkts_wiki.service import SearchService
from arkts_wiki.service.http import create_app

from tests.fakes.backends import KeywordBackend, chunk
from tests.fakes.capabilities import fake_capabilities

fastapi_testclient = pytest.importorskip("fastapi.testclient")
jsonschema = pytest.importorskip("jsonschema")

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

CONFIG = {
    "retrieval_profile_version": "test-profile-1",
    "default_result_count": 10,
    "allowed_result_counts": [5, 10, 20],
    "relevance_threshold": {"min_term_coverage": 0.6, "computed_on": "embed_text"},
    "ranking": {"enabled": True, "authority_order": ["A", "B", "C", "D"]},
}


def _schema(name: str) -> dict:
    with open(os.path.join(REPO_ROOT, "schemas", name), encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture()
def client():
    backend = KeywordBackend(
        [[chunk("c1", match_text="Navigation 传参 说明", score=-3.0)]]
    )
    service = SearchService(
        backend, CONFIG, capabilities=fake_capabilities(channels=(RECALL_KEYWORD,))
    )
    return fastapi_testclient.TestClient(create_app(service))


class TestSearchEndpoint:
    def test_successful_response_matches_the_published_schema(self, client):
        response = client.post("/v1/search", json={"query": "Navigation 传参"})
        assert response.status_code == 200
        jsonschema.validate(response.json(), _schema("search_response-2.1.0.schema.json"))

    def test_response_carries_the_capabilities_binding(self, client):
        body = client.post("/v1/search", json={"query": "Navigation 传参"}).json()
        assert body["capabilities_version"] == "search-capabilities-1.0.0"
        assert body["index_release_id"] == "rel-fake"

    def test_caller_is_not_echoed_back(self, client):
        body = client.post(
            "/v1/search", json={"query": "Navigation 传参", "caller": "ai_tool"}
        ).json()
        assert "caller" not in body and "entry" not in body


class TestCapabilitiesEndpoint:
    def test_declaration_matches_the_published_schema(self, client):
        response = client.get("/v1/capabilities")
        assert response.status_code == 200
        jsonschema.validate(response.json(), _schema("search_capabilities-1.0.0.schema.json"))

    def test_declaration_is_intersected_with_the_backend(self, client):
        assert client.get("/v1/capabilities").json()["supported_channels"] == ["keyword"]


class TestUnsupportedCapability:
    def test_undeclared_channel_returns_the_frozen_422_body(self, client):
        response = client.post(
            "/v1/search", json={"query": "任意查询", "channels": ["vector"]}
        )
        assert response.status_code == 422
        body = response.json()
        jsonschema.validate(body, _schema("search_error-1.0.0.schema.json"))
        assert body["unsupported_capabilities"] == ["channel:vector"]

    def test_disabled_filter_returns_422(self, client):
        response = client.post(
            "/v1/search",
            json={
                "query": "任意查询",
                "filters": [
                    {"field": "sdk_version", "operator": "in", "values": ["5.0.5"]}
                ],
            },
        )
        assert response.status_code == 422
        assert response.json()["error_code"] == "unsupported_search_capability"

    def test_error_body_is_not_mixed_with_a_success_body(self, client):
        body = client.post(
            "/v1/search", json={"query": "任意查询", "channels": ["vector"]}
        ).json()
        assert "results" not in body

    def test_request_id_follows_the_incoming_header(self, client):
        response = client.post(
            "/v1/search",
            json={"query": "任意查询", "channels": ["vector"]},
            headers={"x-request-id": "trace-42"},
        )
        assert response.json()["request_id"] == "trace-42"

    def test_malformed_filter_is_rejected_as_a_capability_error(self, client):
        response = client.post(
            "/v1/search",
            json={
                "query": "任意查询",
                "filters": [{"field": "doc_type", "operator": "in", "values": []}],
            },
        )
        assert response.status_code == 422
        assert response.json()["unsupported_capabilities"] == ["filter:malformed"]


class TestDegradation:
    def test_include_unknown_surfaces_as_a_notice_not_an_error(self, client):
        response = client.post(
            "/v1/search",
            json={
                "query": "Navigation 传参",
                "filters": [
                    {
                        "field": "arkts_language_version",
                        "operator": "in",
                        "values": ["1.2"],
                        "include_unknown": True,
                    }
                ],
            },
        )
        assert response.status_code == 200
        body = response.json()
        jsonschema.validate(body, _schema("search_response-2.1.0.schema.json"))
        assert body["degradation_notices"][0]["code"] == "search_capability_degraded"

    def test_absent_notices_are_empty_arrays_not_omitted(self, client):
        body = client.post("/v1/search", json={"query": "Navigation 传参"}).json()
        assert body["degradation_notices"] == []
        assert body["gap_notices"] == []
