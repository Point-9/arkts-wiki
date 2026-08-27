"""P4 检索质量基线（EVA-002 / §11.1）。

锁定当前语料 + 当前检索档案下的评测分数。任何使分数变化的改动都必须被显式解释：
要么是有意的检索行为变更（需提升 ``retrieval_profile_version`` 并重新锁定基准），
要么就是回归缺陷。

**基准的含义**：与 I2 同理，这里锁的不是"分数够好"，而是"分数不会在无人察觉时变化"。
当前标注为机器构造的临时标注，按 §11 不得用于 P0 发布判定。

回放绑定一个**构建出来的发布**而不是裸库：能力声明、派生 facet 与知识库三者一致
才谈得上"这是哪个发布的分数"。当前来源提交时间与原文链接已补齐，因此这里还
锁定发布门禁通过，防止来源事实以后被增量摄取意外抹除。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.cli.common import open_search_service
from arkts_wiki.config import ConfigBundle
from arkts_wiki.index.builder import BuildResult, ReleaseRegistry, release_dir
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service import evaluation, load_capabilities
from arkts_wiki.service.admin import AdminService

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KNOWLEDGE_DB = os.path.join(REPO_ROOT, "work", "knowledge.db")
WORK_ROOT = os.path.join(REPO_ROOT, "work")
EVAL_DIR = os.path.join(REPO_ROOT, "config", "eval")

EVAL_K = 10

pytestmark = [
    pytest.mark.regression,
    pytest.mark.skipif(
        not os.path.exists(KNOWLEDGE_DB),
        reason=f"缺少全量知识库 {KNOWLEDGE_DB}",
    ),
]

# 正式公开投影 + retrieval-0.5.0-m1（文档级结果折叠）的基准。
#
# 相对 retrieval-0.3.0-m1 的逐题差异已在同一知识库上核对，全部可归因：
#   1. 中文分词落地（SEA-005 缺陷修复）：trigram 时代召不回的双字词查询开始有候选，
#      scenario_m0 Hit@1 从 0.8235 提升到 0.9412。
#   2. 特征重排：ref-008 / ref-009 / ref-014 由第 2 位升到第 1 位，无一条被降位。
#   3. 区分度必要条件下推到召回：ref-010 由第 3 升到第 2；ref-013 由第 4 降到第 5、
#      scn-006 由第 1 降到第 2（候选集合变化导致 RRF 名次重排，两者仍在 Top-5 内）。
#      代价换来的是 has_more 为 null 的用例从 7 个降到 **0** 个——每一条查询现在都能
#      证明是否还有更多结果，而不是翻满 8 页预算后交代不清。
# 可追溯率、错误零结果率、正确无结果率为 1.0 / 0.0294 / 1.0；错误零结果来自
# 已知的 spec_concept 公开语料缺口，不应被误写成 0.0。
#
# 历史基准（保留为归档证据，不再参与断言）：
#   retrieval-0.2.0-m0：overall 0.7941 / 0.9412 / 0.9412 / 0.8627
#   retrieval-0.3.0-m1：overall 0.7941 / 0.9412 / 0.9706 / 0.8701；
#                       reference_m0 0.7647 / 0.9412 / 0.9412；
#                       scenario_m0  0.8235 / 0.9412 / 1.0
BASELINE_OVERALL = {
    "hit_at_1": 0.7941,
    "hit_at_3": 0.9412,
    "hit_at_5": 0.9412,
    "mrr": 0.8627,
}
BASELINE_PER_SET = {
    "reference_m0": {"hit_at_1": 0.7647, "hit_at_3": 0.8824, "hit_at_5": 0.8824},
    "scenario_m0": {"hit_at_1": 0.8235, "hit_at_3": 1.0, "hit_at_5": 1.0},
}


@pytest.fixture(scope="module")
def release():
    """从控制库指针加载正式 RuntimeBundle 的冻结发布。"""
    configs = ConfigBundle(os.path.join(REPO_ROOT, "config"))
    with SqliteKnowledgeStore(KNOWLEDGE_DB, create=False) as store:
        active_release = ReleaseRegistry(store).active_release()
    if not active_release:
        pytest.skip("当前没有激活的正式检索发布")

    directory = release_dir(WORK_ROOT, active_release)
    with open(os.path.join(directory, "manifest.json"), encoding="utf-8") as handle:
        manifest = json.load(handle)
    built = BuildResult(
        release_id=active_release,
        directory=directory,
        knowledge_digest=str(manifest.get("knowledge_digest") or ""),
        capabilities=load_capabilities(os.path.join(directory, "capabilities.json")),
        counts=dict(manifest.get("counts") or {}),
        blocking_issues=list(manifest.get("blocking_issues") or []),
        analyzer_profile=dict(manifest.get("analyzer_profile") or {}),
        embedding_profile=manifest.get("embedding_profile"),
    )
    return configs, built


@pytest.fixture(scope="module")
def report(release):
    configs, built = release
    runtime_db = os.path.join(built.directory, "knowledge.db")
    with SqliteKnowledgeStore(KNOWLEDGE_DB, create=False) as store:
        gap_notices = AdminService(store).open_gap_notices()
    cases = []
    for name in sorted(os.listdir(EVAL_DIR)):
        if name.endswith(".jsonl"):
            cases.extend(evaluation.load_cases(os.path.join(EVAL_DIR, name)))
    service, backend = open_search_service(
        db_path=runtime_db,
        work_root=WORK_ROOT,
        configs=configs,
        release_id=built.release_id,
        gap_notices=gap_notices,
    )
    try:
        yield evaluation.replay(
            service,
            cases,
            k=EVAL_K,
            evidence_lookup=evaluation.sqlite_evidence_lookup(runtime_db),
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
        # 现有 spec_concept 公开语料缺口：记录明确基线，不能误报为零退化。
        assert report["overall"]["wrong_zero_result_rate"] == 0.0294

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

    def test_conditional_capabilities_follow_metadata_coverage(self, release):
        """SDK 版本仍无完整事实；Git 提交时间现已完整，可安全开放时间筛选。"""
        _, built = release
        assert built.capabilities.filter_for("sdk_version").enabled is False
        published_at = built.capabilities.filter_for("published_at")
        assert published_at.enabled is True
        assert published_at.measured_coverage == 1.0

    def test_release_passes_after_source_metadata_repair(self, release):
        """§9.2：完整 Git 原文链接与提交时间必须让真实语料通过发布门禁。

        这也保护普通增量摄取：若它再次把已修复的来源时间覆盖成 NULL，能力覆盖率
        或发布门禁会立刻在这条真实语料基线上回归失败。
        """
        _, built = release
        codes = {item["code"] for item in built.blocking_issues}
        assert "upstream_url_unresolved" not in codes
        assert "missing_source_commit_committed_at" not in codes
        assert built.validation_passed is True
        with open(os.path.join(built.directory, "manifest.json"), encoding="utf-8") as handle:
            manifest = json.load(handle)
        for gate in ("validation_passed", "build_ok", "quality_ok", "publishable"):
            assert manifest.get(gate) is True, gate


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
