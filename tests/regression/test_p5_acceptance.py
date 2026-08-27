"""P5 验收：三通道召回、混合合并与版本化重排（AC-SEA-05 / SEA-001 / SEA-015）。

跑在全量语料的冻结发布上。AC-SEA-05 要求：

* 用**分别只能由某一条通道召回**的固定查询验证三个通道各自产生正确候选；
* 用同时依赖至少两条通道的冻结查询验证合并后的 ``recall_channels[]``；
* ``rerank_enabled=true``、所有主结果 ``rerank_score`` 非空；
* 冻结样本中至少一个相关结果经重排上升，且重排后 nDCG@10 不低于重排前。

nDCG 在 `provisional_machine` 的**二值**标注上计算，只用于同一评测集内的前后对比，
不得据此声称通过 §11 的人工 0—3 分级验收。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.index.backends.base import (
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    RECALL_VECTOR,
)
from arkts_wiki.service import SearchRequest, evaluation
from arkts_wiki.service.capabilities import load_capabilities

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KNOWLEDGE_DB = os.path.join(REPO_ROOT, "work", "knowledge.db")
WORK_ROOT = os.path.join(REPO_ROOT, "work")
EVAL_DIR = os.path.join(REPO_ROOT, "config", "eval")

pytestmark = [
    pytest.mark.regression,
    pytest.mark.skipif(
        not os.path.exists(KNOWLEDGE_DB), reason=f"缺少全量知识库 {KNOWLEDGE_DB}"
    ),
]


def _latest_release() -> str:
    root = os.path.join(WORK_ROOT, "releases")
    if not os.path.isdir(root):
        pytest.skip("尚未构建任何检索发布")
    candidates = [
        name
        for name in sorted(os.listdir(root))
        if os.path.exists(os.path.join(root, name, "capabilities.json"))
    ]
    vectorised = [
        name
        for name in candidates
        if RECALL_VECTOR
        in load_capabilities(
            os.path.join(root, name, "capabilities.json")
        ).supported_channels
    ]
    if not vectorised:
        pytest.skip("当前没有包含向量资产的发布；请先运行 release build --embed")
    return vectorised[-1]


@pytest.fixture(scope="module")
def configs() -> ConfigBundle:
    return ConfigBundle(os.path.join(REPO_ROOT, "config"))


@pytest.fixture(scope="module")
def release_id() -> str:
    return _latest_release()


@pytest.fixture(scope="module")
def service(configs, release_id):
    from arkts_wiki.cli.common import open_search_service

    handle, backend = open_search_service(
        db_path=KNOWLEDGE_DB, work_root=WORK_ROOT, configs=configs, release_id=release_id
    )
    yield handle
    backend.close()


@pytest.fixture(scope="module")
def baseline_service(configs, release_id):
    """关闭重排的同源服务，用于 AC-SEA-05 的前后对比。"""
    from arkts_wiki.cli.common import open_search_service

    handle, backend = open_search_service(
        db_path=KNOWLEDGE_DB,
        work_root=WORK_ROOT,
        configs=configs,
        release_id=release_id,
        rerank=False,
    )
    yield handle
    backend.close()


@pytest.fixture(scope="module")
def report(service, baseline_service):
    cases = []
    for name in sorted(os.listdir(EVAL_DIR)):
        if name.endswith(".jsonl"):
            cases.extend(evaluation.load_cases(os.path.join(EVAL_DIR, name)))
    return evaluation.replay(
        service,
        cases,
        k=10,
        evidence_lookup=evaluation.sqlite_evidence_lookup(KNOWLEDGE_DB),
        baseline_service=baseline_service,
    )


class TestChannelsAreIndividuallyUsable:
    """AC-SEA-05：三个通道各自都能产生正确候选。"""

    def test_capabilities_declare_all_three_channels(self, service):
        assert set(service.capabilities.supported_channels) == {
            RECALL_KEYWORD,
            RECALL_SYMBOL,
            RECALL_VECTOR,
        }

    def test_keyword_channel_recalls_chinese_two_character_terms(self, service):
        """SEA-005 的 M0 缺陷：trigram 会把「页面」「跳转」整批丢掉。"""
        response = service.search(
            SearchRequest(query="页面 跳转", channels=(RECALL_KEYWORD,), limit=10)
        )
        assert response.results
        assert all(hit.result_kind == "chunk" for hit in response.results)

    def test_symbol_channel_recalls_exact_symbols(self, service):
        response = service.search(
            SearchRequest(query="Column", channels=(RECALL_SYMBOL,), limit=10)
        )
        assert response.results[0].symbol_name == "Column"

    def test_symbol_channel_normalises_naming_style(self, service):
        """M0 已知缺陷 ref-010：下划线命名应能命中驼峰符号。"""
        response = service.search(
            SearchRequest(query="text_input", channels=(RECALL_SYMBOL,), limit=10)
        )
        assert "TextInput" in {hit.symbol_name for hit in response.results}

    def test_vector_channel_recalls_without_lexical_overlap(self, service):
        """语义通道的意义就在于词面不重合时仍能召回。

        词面不重合意味着这些候选按定义过不了词法阈值，因此它们出现在
        ``exploratory[]`` 而不是主结果——这正是 SEA-009 要求的独立区域。
        """
        response = service.search(
            SearchRequest(
                query="怎样让很长的列表滚动起来不卡", channels=(RECALL_VECTOR,), limit=10
            )
        )
        assert response.observed_candidates > 0, "语义通道必须真的召回到候选"
        assert response.exploratory
        assert all(
            RECALL_VECTOR in hit.recall_channels for hit in response.exploratory
        )

    def test_vector_channel_alone_never_asserts_relevance(self, service):
        """实测证据：可回答与不可回答查询的相似度区间几乎完全重叠。

        因此语义分数不足以判定相关性，语料外查询绝不能因为向量召回而
        产生主结果，否则 AC-SEA-09 的「正确无结果率」立刻被击穿。
        """
        for query in ("SwiftUI Combine 框架 订阅", "Kotlin 协程 Channel 缓冲"):
            response = service.search(
                SearchRequest(query=query, channels=(RECALL_VECTOR,), limit=10)
            )
            assert response.results == (), f"{query} 不应产生主结果"


class TestHybridMerge:
    """AC-SEA-05：多通道命中合并后 recall_channels[] 必须如实反映来源。"""

    @pytest.fixture(scope="class")
    def hybrid(self, service):
        return service.search(
            SearchRequest(
                query="列表 懒加载 LazyForEach",
                channels=(RECALL_KEYWORD, RECALL_VECTOR),
                limit=10,
            )
        )

    def test_results_come_from_both_channels(self, hybrid):
        channels = {channel for hit in hybrid.results for channel in hit.recall_channels}
        assert channels == {RECALL_KEYWORD, RECALL_VECTOR}

    def test_shared_hits_list_every_contributing_channel(self, hybrid):
        shared = [hit for hit in hybrid.results if len(hit.recall_channels) > 1]
        assert shared, "两条通道应至少有一条共同命中，否则融合无从验证"
        assert all(
            set(hit.recall_channels) <= {RECALL_KEYWORD, RECALL_VECTOR} for hit in shared
        )

    def test_primary_keys_are_merged_not_duplicated(self, hybrid):
        ids = [hit.chunk_id for hit in hybrid.results]
        assert len(ids) == len(set(ids))


class TestRerank:
    def test_rerank_is_enabled_and_scored(self, service):
        response = service.document_search("状态管理 装饰器", limit=10)
        assert service.capabilities.rerank_enabled is True
        assert response.results
        assert all(hit.rerank_score is not None for hit in response.results)

    def test_rerank_score_is_normalised(self, service):
        response = service.document_search("状态管理 装饰器", limit=10)
        assert all(0.0 <= hit.rerank_score <= 1.0 for hit in response.results)

    def test_baseline_service_reports_no_rerank_score(self, baseline_service):
        """关闭重排时 rerank_score 必须为 null，不得留下上一次的残值。"""
        response = baseline_service.document_search("状态管理 装饰器", limit=10)
        assert all(hit.rerank_score is None for hit in response.results)

    def test_authority_band_still_dominates(self, service):
        """SEA-010 是硬约束：重排只在档内生效。"""
        response = service.document_search("Grid 网格 拖拽 排序", limit=20)
        bands = [hit.authority_level or "Z" for hit in response.results]
        assert bands == sorted(bands)

    def test_ndcg_does_not_regress_after_rerank(self, report):
        comparison = report["rerank_comparison"]
        assert comparison["after"]["ndcg_at_10"] >= comparison["before"]["ndcg_at_10"]

    def test_at_least_one_case_improves(self, report):
        comparison = report["rerank_comparison"]
        assert comparison["promoted_cases"], (
            "重排没有让任何一条相关结果上升，说明它对当前语料没有实际作用，"
            f"未被提升的对照分数：{comparison['before']}"
        )

    def test_report_declares_the_label_scheme(self, report):
        assert report["annotation"]["label_scheme"] == "binary"
        assert report["annotation"]["valid_for_p0_acceptance"] is False


class TestFrozenProfiles:
    """发布清单必须冻结分析器、融合与重排档案（P5 完成判据）。"""

    @pytest.fixture(scope="class")
    def manifest(self, release_id):
        path = os.path.join(WORK_ROOT, "releases", release_id, "manifest.json")
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_analyzer_profile_is_frozen(self, manifest):
        profile = manifest["analyzer_profile"]
        assert profile["analyzer_profile_version"] == "analyzer-1.0.0-zh"
        assert profile["dictionary_version"] == "arkts-terms-1.0.0"
        assert profile["hmm"] is False

    def test_embedding_profile_is_frozen(self, manifest):
        profile = manifest["embedding_profile"]
        assert profile["embedding_model"] == "BAAI/bge-small-zh-v1.5"
        assert profile["normalization"] == "l2"
        # 语义通道只覆盖切片，这一范围限制必须写在清单里而不是留在实现细节中
        assert profile["covered_result_kinds"] == ["chunk"]

    def test_retrieval_profiles_are_versioned(self, service):
        profiles = service.retrieval_profiles
        assert profiles["fusion"]["method"] == "reciprocal_rank_fusion"
        assert profiles["rerank"]["rerank_profile_version"] == "rerank-feature-1.0.0"
        assert "次序编码" in profiles["rerank"]["weight_semantics"]
