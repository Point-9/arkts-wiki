"""P4 检索质量基线（EVA-002 / §11.1）。

锁定当前语料 + 当前检索档案下的评测分数。任何使分数变化的改动都必须被显式解释：
要么是有意的检索行为变更（需提升 ``retrieval_profile_version`` 并重新锁定基准），
要么就是回归缺陷。

**基准的含义**：与 I2 同理，这里锁的不是"分数够好"，而是"分数不会在无人察觉时变化"。
当前标注为机器构造的临时标注，按 §11 不得用于 P0 发布判定。

回放绑定一个**构建出来的发布**而不是裸库：能力声明、派生 facet 与知识库三者一致
才谈得上"这是哪个发布的分数"。发布未通过 §9.2 闸门时仍可按显式 release-id 回放
（诊断用途），但不得被激活——两者是不同的事。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.index.backends import SqliteSearchBackend
from arkts_wiki.index.builder import IndexBuilder
from arkts_wiki.service import SearchService, evaluation, load_capabilities

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KNOWLEDGE_DB = os.path.join(REPO_ROOT, "work", "knowledge.db")
EVAL_DIR = os.path.join(REPO_ROOT, "config", "eval")

EVAL_K = 10

pytestmark = [
    pytest.mark.regression,
    pytest.mark.skipif(
        not os.path.exists(KNOWLEDGE_DB),
        reason=f"缺少全量知识库 {KNOWLEDGE_DB}",
    ),
]

# 当前语料 + retrieval-0.4.0-m1（SEA-015 分析器、RRF 融合、特征重排、区分度必要条件）的基准。
#
# 相对 retrieval-0.3.0-m1 的逐题差异已在同一知识库上核对，全部可归因：
#   1. 中文分词落地（SEA-005 缺陷修复）：trigram 时代召不回的双字词查询开始有候选，
#      scenario_m0 Hit@1 从 0.8235 提升到 0.9412。
#   2. 特征重排：ref-008 / ref-009 / ref-014 由第 2 位升到第 1 位，无一条被降位。
#   3. 区分度必要条件下推到召回：ref-010 由第 3 升到第 2；ref-013 由第 4 降到第 5、
#      scn-006 由第 1 降到第 2（候选集合变化导致 RRF 名次重排，两者仍在 Top-5 内）。
#      代价换来的是 has_more 为 null 的用例从 7 个降到 **0** 个——每一条查询现在都能
#      证明是否还有更多结果，而不是翻满 8 页预算后交代不清。
# 可追溯率、错误零结果率、正确无结果率保持 1.0 / 0.0 / 1.0 不变。
#
# 历史基准（保留为归档证据，不再参与断言）：
#   retrieval-0.2.0-m0：overall 0.7941 / 0.9412 / 0.9412 / 0.8627
#   retrieval-0.3.0-m1：overall 0.7941 / 0.9412 / 0.9706 / 0.8701；
#                       reference_m0 0.7647 / 0.9412 / 0.9412；
#                       scenario_m0  0.8235 / 0.9412 / 1.0
BASELINE_OVERALL = {
    "hit_at_1": 0.9118,
    "hit_at_3": 0.9706,
    "hit_at_5": 1.0,
    "mrr": 0.9471,
}
BASELINE_PER_SET = {
    "reference_m0": {"hit_at_1": 0.8824, "hit_at_3": 0.9412, "hit_at_5": 1.0},
    "scenario_m0": {"hit_at_1": 0.9412, "hit_at_3": 1.0, "hit_at_5": 1.0},
}


@pytest.fixture(scope="module")
def release(tmp_path_factory):
    """在临时工作区构建一个与当前知识库绑定的发布。"""
    configs = ConfigBundle(os.path.join(REPO_ROOT, "config"))
    builder = IndexBuilder(
        configs.search_capabilities.data,
        configs.sources.data,
        rules_fingerprint=configs.rules_fingerprint,
        retrieval_profile_version=configs.retrieval.version,
    )
    work_root = str(tmp_path_factory.mktemp("release"))
    return configs, builder.build(KNOWLEDGE_DB, work_root)


@pytest.fixture(scope="module")
def report(release):
    configs, built = release
    cases = []
    for name in sorted(os.listdir(EVAL_DIR)):
        if name.endswith(".jsonl"):
            cases.extend(evaluation.load_cases(os.path.join(EVAL_DIR, name)))
    backend = SqliteSearchBackend(
        KNOWLEDGE_DB,
        release_id=built.release_id,
        facets_path=os.path.join(built.directory, "facets.db"),
    )
    try:
        service = SearchService(
            backend,
            configs.retrieval.data,
            capabilities=load_capabilities(
                os.path.join(built.directory, "capabilities.json")
            ),
        )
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


class TestContractInvariants:
    """附录 F 的计数与去重不变式必须在**全量语料**上也成立。

    单元测试用的是精心构造的几条候选；真实语料里存在空簇、跨通道重复主键、
    以及会触发翻页的长候选串，这些组合只有在这里才会出现。
    """

    def test_counters_are_monotonic_for_every_case(self, report):
        for item in report["results"]:
            assert item["primary"] <= item["eligible_observed"] <= item["observed_candidates"], item

    def test_has_more_is_exact_when_not_truncated(self, report):
        for item in report["results"]:
            assert item["has_more"] is not None, item["query_id"]


class TestFrozenRelease:
    def test_release_declares_all_seven_core_filters(self, release):
        from arkts_wiki.service.capabilities import CORE_FILTER_FIELDS

        _, built = release
        for field in CORE_FILTER_FIELDS:
            capability = built.capabilities.filter_for(field)
            assert capability is not None and capability.enabled, field

    def test_conditional_capabilities_stay_disabled_on_this_corpus(self, release):
        """SDK 版本与发布时间在当前语料上没有事实支撑，必须隐藏而不是假装可用。"""
        _, built = release
        assert built.capabilities.filter_for("sdk_version").enabled is False
        assert built.capabilities.filter_for("published_at").enabled is False

    def test_release_is_blocked_by_the_source_metadata_gap(self, release):
        """§9.2：外部内容的必填来源链接未解决时不得发布（MAN-006）。

        当前语料的 `documents.upstream_url` 全为 NULL、`upstream_url_status` 为
        `missing`，因此闸门必然拦下。这条断言锁的是「闸门确实在起作用」——
        补齐来源链接后它会失败，那时应当连同基线一起更新。
        """
        _, built = release
        codes = {item["code"] for item in built.blocking_issues}
        assert "upstream_url_unresolved" in codes
        assert built.validation_passed is False


class TestKnownDefects:
    """已定位的缺陷用**下界**守护，不用旧系统的数值当目标。

    把旧实现的分数写成等值或上界，等于要求本系统不得优于一个已知更差的实现——
    P5 修好中文分词后，这类断言会因为"变好了"而失败。
    """

    def test_authority_banding_is_in_effect(self, report):
        """SEA-010 分档必须生效。

        证据：摄入候选（权威 C）与实现证据来源后，纯 BM25 让 C 档压过官方文档，
        scenario_m0 的 Hit@3 从 0.9412 跌到 0.8235；启用分档后恢复。
        """
        assert report["per_set"]["scenario_m0"]["hit_at_3"] > 0.8235

    def test_chinese_tokenisation_defect_does_not_worsen(self, report):
        """两字中文词被 trigram 丢弃的缺陷不得扩大（SEA-005 / SEA-015）。

        scn-002「Navigation 页面 跳转 传参」的中文词项全部被丢弃，
        查询退化为只搜 "Navigation"。修复需要 P5 的中文分词器。
        只设下界：P5 修好后分数上升属于预期，不应触发失败。
        """
        assert report["overall"]["hit_at_5"] >= BASELINE_OVERALL["hit_at_5"]
