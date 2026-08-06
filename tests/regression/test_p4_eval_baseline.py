"""P4 检索质量基线（EVA-002 / §11.1）。

锁定当前语料 + 当前检索档案下的评测分数。任何使分数变化的改动都必须被显式解释：
要么是有意的检索行为变更（需提升 ``retrieval_profile_version`` 并重新锁定基准），
要么就是回归缺陷。

**基准的含义**：与 I2 同理，这里锁的不是"分数够好"，而是"分数不会在无人察觉时变化"。
当前标注为机器构造的临时标注，按 §11 不得用于 P0 发布判定。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.index.backends import SqliteSearchBackend
from arkts_wiki.service import SearchService
from arkts_wiki.service import evaluation

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KNOWLEDGE_DB = os.path.join(REPO_ROOT, "work", "knowledge.db")
RETRIEVAL_CONFIG = os.path.join(REPO_ROOT, "config", "retrieval.json")
EVAL_DIR = os.path.join(REPO_ROOT, "config", "eval")

EVAL_K = 10

pytestmark = [
    pytest.mark.regression,
    pytest.mark.skipif(
        not os.path.exists(KNOWLEDGE_DB),
        reason=f"缺少全量知识库 {KNOWLEDGE_DB}",
    ),
]

# 当前语料 + retrieval-0.2.0-m0（含 SEA-010 权威分档）的基准。
#
# 这是**自指基准**：锁的是"分数不会在无人察觉时变化"，不是"分数够好"。
# 有意的检索改动需提升 retrieval_profile_version 并在此重新锁定。
#
# 重构前旧实现的分数（旧语料 9,760 文档，且排序器无权威分档）不在此参与断言。
# 它跑在不同语料上、用的是已知更差的排序器，没有资格充当目标值；
# 作为一次性对照证据记录在 ARCHITECTURE.md §9。
BASELINE_OVERALL = {
    "hit_at_1": 0.7941,
    "hit_at_3": 0.9412,
    "hit_at_5": 0.9412,
    "mrr": 0.8627,
}
BASELINE_PER_SET = {
    "reference_m0": {"hit_at_1": 0.7647, "hit_at_3": 0.9412, "hit_at_5": 0.9412},
    "scenario_m0": {"hit_at_1": 0.8235, "hit_at_3": 0.9412, "hit_at_5": 0.9412},
}


@pytest.fixture(scope="module")
def report():
    with open(RETRIEVAL_CONFIG, encoding="utf-8") as handle:
        config = json.load(handle)
    cases = []
    for name in sorted(os.listdir(EVAL_DIR)):
        if name.endswith(".jsonl"):
            cases.extend(evaluation.load_cases(os.path.join(EVAL_DIR, name)))
    backend = SqliteSearchBackend(KNOWLEDGE_DB, release_id="baseline-fixture")
    try:
        service = SearchService(backend, config)
        yield evaluation.replay(
            service,
            cases,
            k=EVAL_K,
            evidence_lookup=evaluation.sqlite_evidence_lookup(KNOWLEDGE_DB),
        )
    finally:
        backend.close()


class TestBaseline:
    @pytest.mark.parametrize("metric", sorted(BASELINE_OVERALL))
    def test_overall_metric_unchanged(self, report, metric):
        assert report["overall"][metric] == BASELINE_OVERALL[metric]

    @pytest.mark.parametrize("set_id", sorted(BASELINE_PER_SET))
    def test_per_set_metrics_unchanged(self, report, set_id):
        actual = report["per_set"][set_id]
        expected = BASELINE_PER_SET[set_id]
        assert {k: actual[k] for k in expected} == expected

    def test_every_primary_result_is_traceable(self, report):
        """I4：每条主结果都具备内部快照链接与明确定位。"""
        assert report["overall"]["source_traceable_rate"] == 1.0

    def test_no_answerable_query_returns_empty(self, report):
        assert report["overall"]["wrong_zero_result_rate"] == 0.0

    def test_unanswerable_queries_correctly_return_nothing(self, report):
        """SEA-009：无相关内容时主结果允许为零，不得强行凑数。"""
        assert report["overall"]["correct_no_result_rate"] == 1.0


class TestKnownDefects:
    """已定位的缺陷用**下界**守护，不用旧系统的数值当目标。

    旧实现跑在小语料上、且排序器不含 SEA-010 权威分档，它的分数没有权威性。
    把它写成等值或上界，等于要求本系统不得优于一个已知更差的实现——
    P5 修好中文分词后，这类断言会因为"变好了"而失败。
    """

    def test_authority_banding_is_in_effect(self, report):
        """SEA-010 分档必须生效。

        证据：摄入候选（权威 C）与实现证据来源后，纯 BM25 让 C 档压过官方文档，
        scenario_m0 的 Hit@3 从 0.9412 跌到 0.8235；启用分档后恢复。
        此处只守"未回退到无分档状态"，分档本身的语义由单元测试逐条覆盖。
        """
        assert report["per_set"]["scenario_m0"]["hit_at_3"] > 0.8235

    def test_chinese_tokenisation_defect_does_not_worsen(self, report):
        """两字中文词被 trigram 丢弃的缺陷不得扩大（SEA-005 / SEA-015）。

        scn-002「Navigation 页面 跳转 传参」的中文词项全部被丢弃，
        查询退化为只搜 "Navigation"。修复需要 P5 的中文分词器。

        只设下界：P5 修好后分数上升属于预期，不应触发失败。
        """
        assert report["overall"]["hit_at_5"] >= BASELINE_OVERALL["hit_at_5"]

