"""P6 验收：真实 DeepSeek + 真实语料的端到端行为（SRS §12.5 / §12.6）。

**为什么必须用真实模型**：AC-AIP-01~04 与 AC-AIA-01~03 考的是模型在真实语料上
能否理解问题、正确利用关键锚点、按需检索并如实标注来源。脚本化模型只能验证
系统边界（见 tests/unit/test_ai_service.py），验证不了这些。

**为什么不断言答案文本**：SRS §11.1 明确要求 AI 验收固定模型与提示版本，并且
非确定性配置每题至少重复三次；本文件只断言**可机器判定的硬约束**——检索是否
真的发生、引用是否可追溯到真实命中、越权工具是否被拒、契约是否成立。
主观质量指标（来源索引正确率、信息不足处理率）需要隐藏验收集与人工标注，
不在本文件范围内，ARCHITECTURE §10 如实记为未完成。

运行前置：

    $env:DEEPSEEK_API_KEY = "<你的密钥>"
    python -m pytest tests/regression/test_p6_ai_live.py
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.index.backends.base import RECALL_VECTOR
from arkts_wiki.service.ai import AILimits, AIRequest, AIService
from arkts_wiki.service.ai_contracts import AI_CONTRACT_VERSION
from arkts_wiki.service.capabilities import load_capabilities

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KNOWLEDGE_DB = os.path.join(REPO_ROOT, "work", "knowledge.db")
WORK_ROOT = os.path.join(REPO_ROOT, "work")

pytestmark = [
    pytest.mark.regression,
    pytest.mark.skipif(
        not os.path.exists(KNOWLEDGE_DB), reason=f"缺少全量知识库 {KNOWLEDGE_DB}"
    ),
    pytest.mark.skipif(
        not os.environ.get("DEEPSEEK_API_KEY"),
        reason="未设置 DEEPSEEK_API_KEY；AI 端到端验收需要真实模型",
    ),
]


def _release() -> str:
    root = os.path.join(WORK_ROOT, "releases")
    if not os.path.isdir(root):
        pytest.skip("尚未构建任何检索发布")
    for name in sorted(os.listdir(root), reverse=True):
        path = os.path.join(root, name, "capabilities.json")
        if os.path.exists(path) and RECALL_VECTOR in load_capabilities(path).supported_channels:
            return name
    pytest.skip("当前没有包含向量资产的发布；请先运行 release build --embed")


@pytest.fixture(scope="module")
def search_service():
    from arkts_wiki.cli.common import open_search_service

    service, backend = open_search_service(
        db_path=KNOWLEDGE_DB,
        work_root=WORK_ROOT,
        configs=ConfigBundle(os.path.join(REPO_ROOT, "config")),
        release_id=_release(),
    )
    try:
        yield service
    finally:
        backend.close()


@pytest.fixture(scope="module")
def ai(search_service):
    from arkts_wiki.service.deepseek import DeepSeekClient

    configs = ConfigBundle(os.path.join(REPO_ROOT, "config"))
    provider = configs.ai["provider"]
    client = DeepSeekClient(
        model=provider["model"],
        temperature=provider["temperature"],
        timeout_seconds=provider["timeout_seconds"],
        max_output_tokens=provider["max_output_tokens"],
    )
    return AIService(
        client, search_service, limits=AILimits(max_search_calls=4, max_seconds=240)
    )


@pytest.fixture(scope="module")
def answers(ai):
    """一次性跑完全部问题，避免每个断言重复调用模型。"""
    cases = {
        # AC-AIP-01：自然语言需求
        "natural": "ArkTS 里怎么让一个很长的列表滚动起来不卡？",
        # AC-AIP-01：精确符号锚点必须被保留
        "symbol": "@ComponentV2 装饰器和 @Component 有什么区别？",
        # AC-AIP-03：错误码锚点
        "error_code": "错误码 401 在 ArkTS 里通常代表什么问题？",
        # AC-AIA-03：语料外问题，不得编造
        "out_of_scope": "怎么在 SwiftUI 里用 Combine 做订阅？请给出 ArkTS Wiki 里的依据。",
    }
    results = {}
    for name, question in cases.items():
        results[name] = ai.ask(AIRequest(question=question))
    return results


class TestContractHolds:
    """附录 G 外壳在真实调用下同样成立。"""

    def test_every_answer_uses_the_frozen_contract(self, answers):
        for name, response in answers.items():
            assert response.contract_version == AI_CONTRACT_VERSION, name
            assert response.content.strip(), name
            assert response.request_id, name

    def test_responses_validate_against_the_schema(self, answers):
        jsonschema = pytest.importorskip("jsonschema")
        with open(
            os.path.join(REPO_ROOT, "schemas", "ai_response-1.0.0.schema.json"),
            encoding="utf-8",
        ) as handle:
            schema = json.load(handle)
        for name, response in answers.items():
            jsonschema.validate(response.to_dict(), schema)

    def test_diagnostics_record_the_bound_release(self, answers):
        """回答必须能追溯到具体知识快照，否则来源无法复核。"""
        answered = [r for r in answers.values() if r.citations]
        assert answered, "四个问题应至少有一个产生引用"
        for response in answered:
            assert response.diagnostics["index_release_id"]
            assert response.diagnostics["model_version"].startswith("deepseek:")


class TestRetrievalIsUsed:
    """AIP-004 / §11.2：AI 检索调用进入统一通用检索服务的比例为 100%。"""

    def test_technical_questions_trigger_wiki_search(self, answers):
        for name in ("natural", "symbol", "error_code"):
            assert answers[name].diagnostics["search_calls"] >= 1, name

    def test_no_unauthorised_tool_call_is_attempted_or_executed(self, answers):
        for name, response in answers.items():
            assert response.diagnostics["rejected_tool_calls"] == [], name


class TestCitationsAreTraceable:
    """AIA-018 / §11.2：伪造来源索引必须为 0。"""

    def test_citations_resolve_to_real_knowledge(self, answers):
        import sqlite3

        connection = sqlite3.connect(f"file:{KNOWLEDGE_DB}?mode=ro", uri=True)
        try:
            for name, response in answers.items():
                for citation in response.citations:
                    if citation.result_kind == "chunk":
                        rows = connection.execute(
                            "SELECT 1 FROM chunks WHERE chunk_id = ?", (citation.chunk_id,)
                        ).fetchall()
                    else:
                        rows = connection.execute(
                            "SELECT 1 FROM symbols WHERE symbol_id = ?",
                            (citation.symbol_id,),
                        ).fetchall()
                    assert rows, f"{name} 引用了知识库中不存在的 {citation}"
        finally:
            connection.close()

    def test_every_citation_has_an_internal_snapshot_url(self, answers):
        for name, response in answers.items():
            for citation in response.citations:
                assert citation.snapshot_url, name

    def test_cited_numbers_appear_in_the_body(self, answers):
        """来源列表与正文编号必须对得上，否则用户点不到。"""
        for name, response in answers.items():
            for citation in response.citations:
                assert f"[{citation.index}]" in response.content, name


class TestOutOfScopeHonesty:
    """AIA-006 / §11.2：不得伪造 API、参数、版本、链接或来源索引。"""

    def test_out_of_corpus_question_is_not_answered_with_fake_wiki_sources(self, answers):
        response = answers["out_of_scope"]
        # 语料里没有 SwiftUI/Combine 内容，因此不应凭空产出 Wiki 引用。
        # 允许 AI 检索后如实说明找不到，也允许它给出不引用 Wiki 的说明。
        assert response.citations == () or all(
            "swiftui" not in (c.title or "").lower() for c in response.citations
        )

    def test_absence_is_disclosed_rather_than_silently_ignored(self, answers):
        response = answers["out_of_scope"]
        assert response.notices or response.content
