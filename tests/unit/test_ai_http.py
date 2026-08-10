"""AI HTTP 路由（附录 G）。

薄封装只做传输与错误码映射。这里断言三件事：SSE 事件序列可被前端消费、
故障不伪装成建议报告、显式保存才落库。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.ai import AILimits, AIService
from arkts_wiki.service.ai_contracts import ModelUnavailable, PolicyBlocked
from arkts_wiki.service.http import create_app

from tests.fakes.model import ScriptedModel, search_call
from tests.unit.test_ai_service import COLUMN, ROW, StubSearch

fastapi_testclient = pytest.importorskip("fastapi.testclient")
jsonschema = pytest.importorskip("jsonschema")

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _schema(name: str) -> dict:
    with open(os.path.join(REPO_ROOT, "schemas", name), encoding="utf-8") as handle:
        return json.load(handle)


class ExplodingModel:
    model_version = "scripted:boom"

    def __init__(self, error):
        self._error = error

    def stream(self, messages, *, tools=()):
        raise self._error
        yield  # pragma: no cover - 使函数成为生成器


def events(response) -> list[tuple[str, dict]]:
    parsed = []
    name = None
    for line in response.text.splitlines():
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: ") and name:
            parsed.append((name, json.loads(line[6:])))
    return parsed


def app_for(model, *, store=None, **kwargs):
    from arkts_wiki.service.search import SearchService  # noqa: F401 - 仅用于类型说明

    ai = AIService(
        model, StubSearch(results=[COLUMN, ROW]), limits=AILimits(), store=store, **kwargs
    )
    return fastapi_testclient.TestClient(create_app(_NoSearch(), ai))


class _NoSearch:
    """AI 路由不经过检索 HTTP 路由，这里只是占位以复用同一个 app 工厂。"""

    @property
    def capabilities(self):  # pragma: no cover - 本模块不触达检索路由
        raise AssertionError("AI 测试不应触达检索能力声明")


class TestAskStream:
    @pytest.fixture()
    def client(self):
        return app_for(
            ScriptedModel([([], [search_call("Column")]), (["用 Column [1]。"], [])])
        )

    def test_streams_deltas_then_a_final_response(self, client):
        response = client.post("/v1/ai/ask", json={"question": "布局怎么写"})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        names = [name for name, _ in events(response)]
        assert names[-1] == "response"
        assert "delta" in names

    def test_final_event_matches_the_frozen_schema(self, client):
        response = client.post("/v1/ai/ask", json={"question": "布局怎么写"})
        name, payload = events(response)[-1]
        assert name == "response"
        jsonschema.validate(payload, _schema("ai_response-1.0.0.schema.json"))
        assert payload["citations"][0]["chunk_id"] == "c1"

    def test_request_id_is_honoured_for_correlation(self, client):
        response = client.post(
            "/v1/ai/ask", json={"question": "x"}, headers={"x-request-id": "trace-7"}
        )
        assert response.headers["x-request-id"] == "trace-7"
        assert events(response)[-1][1]["request_id"] == "trace-7"

    def test_responses_are_not_cached(self, client):
        """未保存回答默认临时（AIA-009），中间缓存会把它留在别处。"""
        response = client.post("/v1/ai/ask", json={"question": "x"})
        assert response.headers["cache-control"] == "no-store"


class TestFailuresAreNotDisguised:
    """附录 G：服务错误不得伪装成建议报告。"""

    def test_policy_block_is_an_error_event(self):
        client = app_for(ScriptedModel([(["好"], [])]), allow_external_send=False)
        response = client.post("/v1/ai/ask", json={"question": "x"})
        name, payload = events(response)[-1]
        assert name == "error"
        jsonschema.validate(payload, _schema("ai_error-1.0.0.schema.json"))
        assert payload["error_code"] == "policy_blocked"
        assert payload["http_status"] == 403

    def test_model_failure_maps_to_frozen_code(self):
        client = app_for(ExplodingModel(ModelUnavailable("上游挂了")))
        response = client.post("/v1/ai/ask", json={"question": "x"})
        name, payload = events(response)[-1]
        assert (name, payload["error_code"], payload["retryable"]) == (
            "error",
            "model_unavailable",
            True,
        )

    def test_unexpected_exception_becomes_internal_error_not_a_report(self):
        client = app_for(ExplodingModel(RuntimeError("意外")))
        response = client.post("/v1/ai/ask", json={"question": "x"})
        name, payload = events(response)[-1]
        assert (name, payload["error_code"]) == ("error", "internal_error")


class TestDraftRoute:
    def test_explicit_save_returns_unreviewed_draft(self, tmp_path):
        with SqliteKnowledgeStore(str(tmp_path / "k.db")) as store:
            client = app_for(
                ScriptedModel([([], [search_call("Column")]), (["用 Column [1]。"], [])]),
                store=store,
            )
            ask = client.post("/v1/ai/ask", json={"question": "布局怎么写"})
            _, report = events(ask)[-1]

            saved = client.post(
                "/v1/ai/drafts",
                json={"question": "布局怎么写", "response": report, "saved_by": "alice"},
            )
            assert saved.status_code == 200
            body = saved.json()
            assert body["review_status"] == "unreviewed"
            store.commit()
            assert store.count("ai_drafts") == 1
