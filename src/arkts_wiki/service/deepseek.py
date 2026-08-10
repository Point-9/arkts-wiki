"""DeepSeek 客户端（本期唯一模型提供方）。

**刻意不做通用多模型框架**：抽象层要靠两个以上真实实现才能验证，只有一个实现
时它只会把 DeepSeek 的形状固化成"通用"接口，将来换模型照样要重写。这里直接
贴着 DeepSeek 的 chat completions 协议写，换模型时替换本文件。

本模块只负责传输、流式解析与**错误映射**，不含任何 AI 业务规则。错误一律映射到
附录 G 的冻结错误码：调用方拿到的永远是契约异常，而不是 httpx 或 JSON 解析异常。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, Sequence

from .ai_contracts import (
    AuthenticationFailed,
    InternalError,
    ModelTimeout,
    ModelUnavailable,
    QuotaExceeded,
)

__all__ = [
    "DEEPSEEK_CLIENT_VERSION",
    "DEFAULT_BASE_URL",
    "API_KEY_ENV",
    "ToolCall",
    "ModelChunk",
    "DeepSeekClient",
]

DEEPSEEK_CLIENT_VERSION = "deepseek-client-1.0.0"
DEFAULT_BASE_URL = "https://api.deepseek.com"
API_KEY_ENV = "DEEPSEEK_API_KEY"
BASE_URL_ENV = "DEEPSEEK_BASE_URL"


@dataclass(frozen=True, slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments: Mapping[str, Any]


@dataclass(slots=True)
class ModelChunk:
    """一次流式增量。

    ``text`` 是可以立刻推给用户的正文；``tool_calls`` 只在本轮结束且模型要求
    调用工具时出现。两者不会同时携带有效载荷。
    """

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str | None = None
    usage: Mapping[str, Any] | None = None


class DeepSeekClient:
    """DeepSeek chat completions 的最小封装。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str = "deepseek-chat",
        temperature: float = 0.0,
        timeout_seconds: float = 120.0,
        max_output_tokens: int = 4096,
    ) -> None:
        self._api_key = api_key or os.environ.get(API_KEY_ENV, "")
        if not self._api_key:
            raise AuthenticationFailed(
                f"未配置 DeepSeek 凭据：请设置环境变量 {API_KEY_ENV}"
            )
        self._base_url = (base_url or os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")
        self.model = model
        self.temperature = temperature
        self._timeout = timeout_seconds
        self._max_output_tokens = max_output_tokens

    @property
    def model_version(self) -> str:
        """写入草稿的模型标识（AIA-010）。"""
        return f"deepseek:{self.model}"

    def stream(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] = (),
    ) -> Iterator[ModelChunk]:
        import httpx

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "stream": True,
            "temperature": self.temperature,
            "max_tokens": self._max_output_tokens,
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = list(tools)

        try:
            with httpx.Client(timeout=self._timeout) as client:
                with client.stream(
                    "POST",
                    f"{self._base_url}/chat/completions",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                ) as response:
                    if response.status_code >= 400:
                        response.read()
                        raise _map_status(response)
                    yield from _parse_stream(response.iter_lines())
        except httpx.TimeoutException as exc:
            raise ModelTimeout(f"模型服务超时: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ModelUnavailable(f"模型服务不可达: {exc}") from exc


def _map_status(response: Any) -> Exception:
    """HTTP 状态 -> 附录 G 冻结错误码。

    ``message`` 只回传上游给出的简短说明，不透出请求体：请求体里可能带着用户
    粘贴的日志或代码（AIA-011 要求隔离），把它写进错误消息等于绕过隔离。
    """
    status = response.status_code
    detail = _brief(response)
    if status in (401, 403):
        return AuthenticationFailed(f"模型服务拒绝凭据（HTTP {status}）：{detail}")
    if status == 429:
        return QuotaExceeded(
            f"模型服务配额受限（HTTP 429）：{detail}",
            retry_after=_retry_after(response.headers),
        )
    if status in (408, 504):
        return ModelTimeout(f"模型服务超时（HTTP {status}）：{detail}")
    if status >= 500 or status == 503:
        return ModelUnavailable(f"模型服务不可用（HTTP {status}）：{detail}")
    return InternalError(f"模型服务返回意外状态 HTTP {status}：{detail}")


def _brief(response: Any) -> str:
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - 上游未必返回 JSON
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, Mapping):
        return str(error.get("message") or error.get("type") or "")
    return ""


def _retry_after(headers: Mapping[str, str]) -> str | int | None:
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return value


def _parse_stream(lines: Iterator[str]) -> Iterator[ModelChunk]:
    """解析 SSE 流并把分片的 tool_call 参数拼回完整 JSON。

    工具调用的 ``arguments`` 是**逐字符流式下发**的，必须按 ``index`` 累积后
    再解析；边收边 ``json.loads`` 只会在每个分片上抛异常。
    """
    pending: dict[int, dict[str, Any]] = {}
    for line in lines:
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            break
        try:
            event = json.loads(data)
        except json.JSONDecodeError as exc:
            raise InternalError(f"模型流式响应不是合法 JSON: {exc}") from exc

        usage = event.get("usage")
        choices = event.get("choices") or []
        if not choices:
            if usage:
                yield ModelChunk(usage=usage)
            continue

        choice = choices[0]
        delta = choice.get("delta") or {}
        text = delta.get("content") or ""
        for item in delta.get("tool_calls") or []:
            slot = pending.setdefault(
                int(item.get("index", 0)), {"id": "", "name": "", "arguments": ""}
            )
            if item.get("id"):
                slot["id"] = item["id"]
            function = item.get("function") or {}
            if function.get("name"):
                slot["name"] = function["name"]
            if function.get("arguments"):
                slot["arguments"] += function["arguments"]

        finish = choice.get("finish_reason")
        if text:
            yield ModelChunk(text=text)
        if finish:
            yield ModelChunk(
                tool_calls=_finalize(pending) if pending else (),
                finish_reason=finish,
                usage=usage,
            )
            pending = {}


def _finalize(pending: Mapping[int, Mapping[str, Any]]) -> tuple[ToolCall, ...]:
    calls: list[ToolCall] = []
    for index in sorted(pending):
        slot = pending[index]
        raw = slot["arguments"] or "{}"
        try:
            arguments = json.loads(raw)
        except json.JSONDecodeError:
            # 参数拼不出合法 JSON 时不能猜：交给上层按"工具调用失败"处理，
            # 猜一个空参数会让模型以为检索过了却什么也没搜到。
            arguments = {"__malformed__": raw}
        calls.append(
            ToolCall(call_id=slot["id"] or f"call_{index}", name=slot["name"], arguments=arguments)
        )
    return tuple(calls)
