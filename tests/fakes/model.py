"""脚本化模型替身。

真实 DeepSeek 用于端到端验收（见 tests/regression/test_p6_ai_live.py），
但**边界规则不能靠真实模型验证**：提示注入防护、工具白名单、伪造引用剔除这些
恰恰要求模型做出违规行为才能观察到系统是否挡住。让真实模型"配合着违规"既不可靠
也不可重复，所以这里直接脚本化模型的输出。
"""

from __future__ import annotations

import json
from typing import Any, Iterator, Mapping, Sequence

from arkts_wiki.service.deepseek import ModelChunk, ToolCall


class ScriptedModel:
    """按预设剧本逐轮回放模型输出，并记录收到的全部消息。

    ``script`` 的每一项是一轮的输出：``(正文分片列表, 工具调用列表)``。
    """

    model_version = "scripted:test-model"

    def __init__(self, script: Sequence[tuple[Sequence[str], Sequence[ToolCall]]]) -> None:
        self._script = list(script)
        self.turns = 0
        self.seen_messages: list[list[Mapping[str, Any]]] = []
        self.seen_tools: list[Sequence[Mapping[str, Any]]] = []

    def stream(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] = (),
    ) -> Iterator[ModelChunk]:
        self.seen_messages.append([dict(item) for item in messages])
        self.seen_tools.append(tools)
        if self.turns >= len(self._script):
            # 剧本演完还被调用，说明服务层多转了一轮；返回空正文让它自然收尾，
            # 由测试断言轮次而不是在这里抛异常掩盖问题。
            yield ModelChunk(text="", finish_reason="stop")
            return
        texts, calls = self._script[self.turns]
        self.turns += 1
        for text in texts:
            yield ModelChunk(text=text)
        yield ModelChunk(
            tool_calls=tuple(calls),
            finish_reason="tool_calls" if calls else "stop",
            usage={"total_tokens": 100},
        )

    # -- 便于断言 -------------------------------------------------------

    def tool_results(self) -> list[str]:
        """服务层回给模型的全部工具结果正文。"""
        results = []
        for round_messages in self.seen_messages:
            for message in round_messages:
                if message.get("role") == "tool":
                    results.append(message["content"])
        return results

    def last_messages(self) -> list[Mapping[str, Any]]:
        return self.seen_messages[-1] if self.seen_messages else []


def search_call(query: str, *, call_id: str = "c1", **arguments: Any) -> ToolCall:
    return ToolCall(
        call_id=call_id, name="wiki_search", arguments={"query": query, **arguments}
    )


def forbidden_call(name: str, *, call_id: str = "x1", **arguments: Any) -> ToolCall:
    return ToolCall(call_id=call_id, name=name, arguments=dict(arguments))


def sse(events: Sequence[Mapping[str, Any]]) -> Iterator[str]:
    """把事件序列渲染成 DeepSeek 的 SSE 行，用于测试流解析。"""
    for event in events:
        yield f"data: {json.dumps(event, ensure_ascii=False)}"
    yield "data: [DONE]"
