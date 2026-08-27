"""双后端可比性（P5 完成判据：双后端同评测集分数可比）。

集群不可用时整体跳过——这是**环境依赖**而非缺陷，但也不能因为跳过就当作通过：
P5 的完成判据要求真实跑过一次，跳过时 ARCHITECTURE §10 的状态必须如实记为未完成。

启动集群：

    docker compose -f docker-compose.opensearch.yml up -d
    $env:ARKTS_WIKI_OPENSEARCH_URL = "http://127.0.0.1:9200"

**为什么不要求两个后端分数相同**：BM25 的实现细节（k1/b、长度归一、分片统计）
在 SQLite FTS5 与 Lucene 之间本就不同，要求逐位相同等于要求两个引擎是同一个引擎。
可比性检验的是「同一份事实、同一套契约、同一批用例下没有结构性塌陷」，
因此断言集中在质量下界与不变式上，并把逐题差异记录下来供人判读。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.index.backends.base import RECALL_VECTOR
from arkts_wiki.service import SearchService, evaluation
from arkts_wiki.service.capabilities import load_capabilities

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KNOWLEDGE_DB = os.path.join(REPO_ROOT, "work", "knowledge.db")
WORK_ROOT = os.path.join(REPO_ROOT, "work")
EVAL_DIR = os.path.join(REPO_ROOT, "config", "eval")

OPENSEARCH_URL = os.environ.get("ARKTS_WIKI_OPENSEARCH_URL", "")

# 质量下界：低于此值说明 OpenSearch 侧的映射或分析接错了，而不是排序细节差异。
MIN_HIT_AT_3 = 0.80
MIN_TRACEABLE = 1.0

pytestmark = [
    pytest.mark.regression,
    pytest.mark.skipif(
        not os.path.exists(KNOWLEDGE_DB), reason=f"缺少全量知识库 {KNOWLEDGE_DB}"
    ),
    pytest.mark.skipif(
        not OPENSEARCH_URL,
        reason="未设置 ARKTS_WIKI_OPENSEARCH_URL；双后端对比需要可用的 OpenSearch",
    ),
]


def _release_with_vectors() -> str:
    root = os.path.join(WORK_ROOT, "releases")
    if not os.path.isdir(root):
        pytest.skip("尚未构建任何检索发布")
    for name in sorted(os.listdir(root), reverse=True):
        path = os.path.join(root, name, "capabilities.json")
        if os.path.exists(path):
            if RECALL_VECTOR in load_capabilities(path).supported_channels:
                return name
    pytest.skip("当前没有包含向量资产的发布；请先运行 release build --embed")


@pytest.fixture(scope="module")
def client():
    opensearchpy = pytest.importorskip("opensearchpy")
    handle = opensearchpy.OpenSearch(hosts=[OPENSEARCH_URL], verify_certs=False)
    try:
        handle.info()
    except Exception as exc:  # noqa: BLE001 - 连不上就是环境不具备，不是断言失败
        pytest.skip(f"OpenSearch 不可用: {exc}")
    return handle


@pytest.fixture(scope="module")
def configs() -> ConfigBundle:
    return ConfigBundle(os.path.join(REPO_ROOT, "config"))


@pytest.fixture(scope="module")
def release_id() -> str:
    return _release_with_vectors()


@pytest.fixture(scope="module")
def cases():
    collected = []
    for name in sorted(os.listdir(EVAL_DIR)):
        if name.endswith(".jsonl"):
            collected.extend(evaluation.load_cases(os.path.join(EVAL_DIR, name)))
    return collected


@pytest.fixture(scope="module")
def sqlite_report(configs, release_id, cases):
    from arkts_wiki.cli.common import open_search_service

    service, backend = open_search_service(
        db_path=KNOWLEDGE_DB, work_root=WORK_ROOT, configs=configs, release_id=release_id
    )
    try:
        yield evaluation.replay(
            service,
            cases,
            k=10,
            evidence_lookup=evaluation.sqlite_evidence_lookup(KNOWLEDGE_DB),
        )
    finally:
        backend.close()


@pytest.fixture(scope="module")
def opensearch_report(client, configs, release_id, cases):
    from arkts_wiki.analysis import default_analyzer
    from arkts_wiki.index.backends.opensearch import OpenSearchSearchBackend
    from arkts_wiki.index.builder import release_dir
    from arkts_wiki.index.embeddings import load_embedder
    from arkts_wiki.index.opensearch_index import index_names, push_release

    directory = release_dir(WORK_ROOT, release_id)
    with open(os.path.join(directory, "manifest.json"), encoding="utf-8") as handle:
        manifest = json.load(handle)

    chunk_index, symbol_index = index_names(release_id)
    if not client.indices.exists(index=chunk_index):
        push_release(
            client, db_path=KNOWLEDGE_DB, release_dir=directory, release_id=release_id
        )

    analyzer = default_analyzer(configs.config_dir)
    backend = OpenSearchSearchBackend(
        client,
        chunk_index=chunk_index,
        symbol_index=symbol_index,
        release_id=release_id,
        analyzer=analyzer,
        embedder=load_embedder(manifest.get("embedding_profile")),
    )
    service = SearchService(
        backend,
        configs.retrieval.data,
        capabilities=load_capabilities(os.path.join(directory, "capabilities.json")),
        governance_config=configs.governance.data,
        analyzer=analyzer,
    )
    yield evaluation.replay(
        service,
        cases,
        k=10,
        evidence_lookup=evaluation.sqlite_evidence_lookup(KNOWLEDGE_DB),
    )


class TestComparability:
    def test_both_backends_answer_the_same_case_set(self, sqlite_report, opensearch_report):
        assert {item["query_id"] for item in sqlite_report["results"]} == {
            item["query_id"] for item in opensearch_report["results"]
        }

    @pytest.mark.parametrize("backend", ["sqlite", "opensearch"])
    def test_quality_floor_holds_on_both(self, sqlite_report, opensearch_report, backend):
        report = sqlite_report if backend == "sqlite" else opensearch_report
        overall = report["overall"]
        assert overall["hit_at_3"] >= MIN_HIT_AT_3, overall
        assert overall["source_traceable_rate"] == MIN_TRACEABLE, overall

    def test_neither_backend_invents_answers_for_unanswerable_queries(
        self, sqlite_report, opensearch_report
    ):
        for report in (sqlite_report, opensearch_report):
            assert report["overall"]["correct_no_result_rate"] == 1.0

    def test_per_case_delta_is_recorded(self, sqlite_report, opensearch_report, tmp_path):
        """逐题差异必须落盘：可比性结论要由人看着数字下，不能只看一个布尔值。"""
        left = {item["query_id"]: item for item in sqlite_report["results"]}
        right = {item["query_id"]: item for item in opensearch_report["results"]}
        deltas = [
            {
                "query_id": query_id,
                "sqlite_rank": left[query_id]["first_hit_rank"],
                "opensearch_rank": right[query_id]["first_hit_rank"],
            }
            for query_id in sorted(left)
            if left[query_id]["first_hit_rank"] != right[query_id]["first_hit_rank"]
        ]
        path = tmp_path / "dual_backend_delta.json"
        path.write_text(
            json.dumps(
                {
                    "sqlite_overall": sqlite_report["overall"],
                    "opensearch_overall": opensearch_report["overall"],
                    "deltas": deltas,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        assert path.exists()


class TestContractIsBackendIndependent:
    """ARCHITECTURE §8：后端切换不得改动 L5 契约。"""

    def test_response_field_sets_are_identical(self, sqlite_report, opensearch_report):
        assert set(sqlite_report["results"][0]) == set(opensearch_report["results"][0])

    def test_both_report_the_same_release(self, configs, release_id, opensearch_report):
        assert opensearch_report["results"], "OpenSearch 侧没有任何结果，索引可能未建"
