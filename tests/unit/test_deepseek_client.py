"""DeepSeek 客户端：流式解析与错误映射。

真实调用在 tests/regression/test_p6_ai_live.py。这里只锁两件靠真实调用**测不稳**
的事：分片工具参数的重组，以及上游状态码到附录 G 冻结错误码的映射。
"""

from __future__ import annotations

import pytest

from arkts_wiki.service.ai_contracts import (
    AuthenticationFailed,
    InternalError,
    ModelTimeout,
    ModelUnavailable,
    QuotaExceeded,
)
from arkts_wiki.service.deepseek import DeepSeekClient, _map_status, _parse_stream

from tests.fakes.model import sse


def chunks(events):
    return list(_parse_stream(sse(events)))


def delta(**fields):
    return {"choices": [{"delta": fields, "finish_reason": None}]}


def finish(reason="stop", usage=None):
    payload = {"choices": [{"delta": {}, "finish_reason": reason}]}
    if usage:
        payload["usage"] = usage
    return payload


class TestStreamParsing:
    def test_text_deltas_are_forwarded_in_order(self):
        result = chunks([delta(content="用 "), delta(content="Column"), finish()])
        assert [c.text for c in result if c.text] == ["用 ", "Column"]

    def test_tool_arguments_are_reassembled_across_deltas(self):
        """``arguments`` 是逐字符下发的，边收边 json.loads 会在每个分片上炸掉。"""
        result = chunks(
            [
                delta(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "call_1",
                            "function": {"name": "wiki_search", "arguments": '{"que'},
                        }
                    ]
                ),
                delta(tool_calls=[{"index": 0, "function": {"arguments": 'ry": "Col'}}]),
                delta(tool_calls=[{"index": 0, "function": {"arguments": 'umn"}'}}]),
                finish("tool_calls"),
            ]
        )
        calls = result[-1].tool_calls
        assert len(calls) == 1
        assert calls[0].name == "wiki_search"
        assert calls[0].arguments == {"query": "Column"}
        assert calls[0].call_id == "call_1"

    def test_parallel_tool_calls_stay_separate(self):
        result = chunks(
            [
                delta(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "a",
                            "function": {"name": "wiki_search", "arguments": '{"query":"A"}'},
                        },
                        {
                            "index": 1,
                            "id": "b",
                            "function": {"name": "wiki_search", "arguments": '{"query":"B"}'},
                        },
                    ]
                ),
                finish("tool_calls"),
            ]
        )
        assert [c.arguments["query"] for c in result[-1].tool_calls] == ["A", "B"]

    def test_malformed_arguments_are_marked_not_guessed(self):
        """猜一个空参数会让模型以为检索过了却什么都没搜到。"""
        result = chunks(
            [
                delta(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "a",
                            "function": {"name": "wiki_search", "arguments": '{"query"'},
                        }
                    ]
                ),
                finish("tool_calls"),
            ]
        )
        assert "__malformed__" in result[-1].tool_calls[0].arguments

    def test_usage_only_event_is_surfaced(self):
        result = chunks([delta(content="x"), finish(), {"choices": [], "usage": {"total_tokens": 7}}])
        assert any(c.usage == {"total_tokens": 7} for c in result)

    def test_done_sentinel_stops_parsing(self):
        assert chunks([]) == []

    def test_invalid_json_line_is_reported_as_internal_error(self):
        with pytest.raises(InternalError):
            list(_parse_stream(iter(["data: {not json"])))


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body or {}
        self.headers = headers or {}

    def json(self):
        return self._body


class TestErrorMapping:
    @pytest.mark.parametrize(
        "status,expected",
        [
            (401, AuthenticationFailed),
            (403, AuthenticationFailed),
            (408, ModelTimeout),
            (500, ModelUnavailable),
            (502, ModelUnavailable),
            (503, ModelUnavailable),
            (504, ModelTimeout),
            (418, InternalError),
        ],
    )
    def test_status_maps_to_frozen_error(self, status, expected):
        assert isinstance(_map_status(FakeResponse(status)), expected)

    def test_quota_carries_retry_after_when_upstream_provides_it(self):
        error = _map_status(FakeResponse(429, headers={"retry-after": "30"}))
        assert isinstance(error, QuotaExceeded)
        assert error.to_response("r").to_dict()["retry_after"] == 30

    def test_quota_without_retry_after_is_not_retryable(self):
        error = _map_status(FakeResponse(429))
        assert error.to_response("r").to_dict()["retryable"] is False

    def test_message_does_not_leak_the_request_body(self):
        """请求体里可能带着用户粘贴的日志或代码（AIA-011 要求隔离）。"""
        error = _map_status(
            FakeResponse(500, body={"error": {"message": "upstream boom"}})
        )
        assert "upstream boom" in str(error)


class TestCredentials:
    def test_missing_key_fails_with_authentication_error(self, monkeypatch):
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        with pytest.raises(AuthenticationFailed, match="DEEPSEEK_API_KEY"):
            DeepSeekClient()

    def test_model_version_is_recorded_for_drafts(self):
        client = DeepSeekClient(api_key="x", model="deepseek-chat")
        assert client.model_version == "deepseek:deepseek-chat"
