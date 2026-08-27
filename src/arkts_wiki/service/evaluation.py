"""评测集回放（EVA-001 / EVA-002 / §11.1）。

回放**经过服务层**：排序、阈值划分与契约装配全部由 :class:`SearchService` 决定，
本模块只负责判定与聚合。这样「服务层重构是否改变了检索行为」才有唯一答案。

诚实性约束（沿用重构前脚本的声明，不得弱化）：
当前标注为机器构造的单一自动标注，不满足 §11「两名 ArkTS 开发者标注 + 第三人仲裁」，
因此结果只能用于版本间对比与缺陷诊断，**不得用于 P0 发布判定**；
nDCG 需要 0—3 分级人工标注，此处不计算。
"""

from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..index.backends.base import RECALL_SYMBOL
from .contracts import SearchHit, SearchResponse
from .search import SearchService
__all__ = [
    "EVAL_HARNESS_VERSION",
    "ANNOTATION_STATUS",
    "ANNOTATOR",
    "LABEL_SCHEME",
    "NDCG_K",
    "EvalCase",
    "binary_ndcg",
    "load_cases",
    "judge",
    "run_case",
    "aggregate",
    "replay",
]

EVAL_HARNESS_VERSION = "eval-harness-2.0.0"
ANNOTATION_STATUS = "provisional_machine"
ANNOTATOR = "machine:eval-bootstrap-1.0.0"

# §11.1 的 nDCG 需要 0—3 分级人工标注；当前只有二值机器标注。
# 二值增益下的 nDCG 是一个合法且可重现的量，但它回答不了「非常相关」与
# 「勉强相关」的区别，因此只能用于同一评测集上的前后对比，
# 不得声称通过了 §11 的验收。报告里必须带着 label_scheme 一起出现。
LABEL_SCHEME = "binary"
NDCG_K = 10

# 判定需要的完整正文由调用方提供：附录 F 的 snippet 只有 160 字符，
# 用它做 text_contains_any 会把正文靠后的证据全部判成未命中。
# 检索响应本就不该携带全文，因此证据解析是评测侧职责，而非契约字段。
EvidenceLookup = Callable[[SearchHit], str]


@dataclass(frozen=True, slots=True)
class EvalCase:
    set_id: str
    set_version: str
    query_id: str
    subtype: str
    channel: str
    query: str
    answerable: bool
    expect: Mapping[str, Any]
    note: str = ""


def load_cases(path: str) -> list[EvalCase]:
    cases: list[EvalCase] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            raw = json.loads(line)
            cases.append(
                EvalCase(
                    set_id=raw["set_id"],
                    set_version=raw["set_version"],
                    query_id=raw["query_id"],
                    subtype=raw["subtype"],
                    channel=raw["channel"],
                    query=raw["query"],
                    answerable=bool(raw["answerable"]),
                    expect=raw.get("expect", {}),
                    note=raw.get("note", ""),
                )
            )
    return cases


def judge(case: EvalCase, hit: SearchHit, evidence: str) -> bool:
    """按预期证据谓词判定单条结果是否相关。

    谓词语义与重构前逐条对齐；任何放宽都会让分数虚高而看不出来。
    """
    expect = case.expect
    if "symbol_name" in expect and hit.symbol_name != expect["symbol_name"]:
        return False
    if "symbol_kind" in expect and hit.symbol_kind != expect["symbol_kind"]:
        return False
    if "authority_in" in expect and hit.authority_level not in expect["authority_in"]:
        return False
    if expect.get("api_level_present") and not hit.api_level_range:
        return False
    if expect.get("runtime_flavor_present") and not hit.runtime_flavor:
        return False
    if "arkts_language_version_in" in expect:
        if hit.arkts_language_version not in expect["arkts_language_version_in"]:
            return False
    if "path_contains_any" in expect:
        path = f"{hit.repo_path or ''}/{hit.file_path or ''}"
        if not any(fragment in path for fragment in expect["path_contains_any"]):
            return False
    if "text_contains_any" in expect:
        blob = evidence + (hit.title or "")
        if not any(fragment in blob for fragment in expect["text_contains_any"]):
            return False
    if expect.get("require_locator") and not hit.locator.is_resolvable():
        return False
    return True


def binary_ndcg(judgments: Sequence[bool], k: int = NDCG_K) -> float:
    """二值增益下的 nDCG@k。

    理想排序是「全部相关结果排在最前」，因此 IDCG 只取本次返回中相关结果的条数——
    用评测集里标注的相关总数当 IDCG 会把「召回不全」和「排序不好」混成一个数，
    而重排只能改变后者。
    """
    top = list(judgments[:k])
    if not any(top):
        return 0.0
    dcg = sum(1.0 / math.log2(rank + 2) for rank, ok in enumerate(top) if ok)
    ideal = sum(1.0 / math.log2(rank + 2) for rank in range(sum(top)))
    return round(dcg / ideal, 4) if ideal else 0.0


def run_case(
    service: SearchService,
    case: EvalCase,
    *,
    k: int,
    evidence_lookup: EvidenceLookup,
) -> dict[str, Any]:
    response = _dispatch(service, case, k)
    primary = response.results

    judgments = [
        judge(case, hit, evidence_lookup(hit)) for hit in primary
    ]
    first_hit = next((i + 1 for i, ok in enumerate(judgments) if ok), None)
    traceable = [hit for hit in primary if hit.is_traceable()]

    result: dict[str, Any] = {
        "query_id": case.query_id,
        "set_id": case.set_id,
        "subtype": case.subtype,
        "channel": case.channel,
        "query": case.query,
        "answerable": case.answerable,
        "returned": response.total_candidates,
        "observed_candidates": response.observed_candidates,
        "eligible_observed": response.eligible_observed,
        "has_more": response.has_more,
        "primary": len(primary),
        "exploratory_filtered": len(response.exploratory),
        "first_hit_rank": first_hit,
        "hit_at_1": bool(first_hit == 1),
        "hit_at_3": bool(first_hit is not None and first_hit <= 3),
        "hit_at_5": bool(first_hit is not None and first_hit <= 5),
        "reciprocal_rank": (1.0 / first_hit) if first_hit else 0.0,
        "ndcg_at_10": binary_ndcg(judgments, NDCG_K),
        "rerank_scores": [hit.rerank_score for hit in primary[:5]],
        "traceable_rate": (
            round(len(traceable) / len(primary), 4) if primary else None
        ),
        "top_results": [
            {
                "rank": index + 1,
                "relevant": judgments[index],
                "title": hit.title,
                "path": hit.file_path,
                "locator": _locator_text(hit),
                "authority": hit.authority_level,
                "snapshot_url": hit.snapshot_url,
                "match_reason": hit.match_reason,
            }
            for index, hit in enumerate(primary[:5])
        ],
    }
    if case.answerable:
        result["wrong_zero_result"] = len(primary) == 0
    else:
        result["correct_no_result"] = len(primary) == 0
    return result


def _dispatch(service: SearchService, case: EvalCase, k: int) -> SearchResponse:
    """评测通道 -> 查询模式。

    符号通道走组件/规范视图，其余走文档搜索。两者是**同一个服务的不同查询模式**
    （SEA-002），共用同一契约与同一执行路径；``scenario_m0`` 评测集名为兼容既有
    基线保留，不代表存在独立场景检索服务（ADR-008）。
    """
    if case.channel == RECALL_SYMBOL:
        return service.reference_search(case.query, limit=k)
    return service.document_search(case.query, limit=k)


def _locator_text(hit: SearchHit) -> str | None:
    if hit.locator.line_start is not None:
        return f"L{hit.locator.line_start}-{hit.locator.line_end}"
    if hit.locator.page is not None:
        return f"P{hit.locator.page}"
    return hit.locator.anchor


def aggregate(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    answerable = [r for r in results if r["answerable"]]
    unanswerable = [r for r in results if not r["answerable"]]
    by_subtype: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for item in answerable:
        by_subtype[item["subtype"]].append(item)

    def rate(rows: Sequence[Mapping[str, Any]], key: str) -> float | None:
        return round(sum(1 for r in rows if r[key]) / len(rows), 4) if rows else None

    traceable_values = [
        r["traceable_rate"] for r in results if r["traceable_rate"] is not None
    ]
    return {
        "answerable_count": len(answerable),
        "unanswerable_count": len(unanswerable),
        "hit_at_1": rate(answerable, "hit_at_1"),
        "hit_at_3": rate(answerable, "hit_at_3"),
        "hit_at_5": rate(answerable, "hit_at_5"),
        "mrr": (
            round(sum(r["reciprocal_rank"] for r in answerable) / len(answerable), 4)
            if answerable
            else None
        ),
        "ndcg_at_10": (
            round(sum(r["ndcg_at_10"] for r in answerable) / len(answerable), 4)
            if answerable
            else None
        ),
        "wrong_zero_result_rate": rate(answerable, "wrong_zero_result"),
        "correct_no_result_rate": rate(unanswerable, "correct_no_result"),
        "source_traceable_rate": (
            round(sum(traceable_values) / len(traceable_values), 4)
            if traceable_values
            else None
        ),
        "by_subtype": {
            name: {
                "count": len(rows),
                "hit_at_3": rate(rows, "hit_at_3"),
                "hit_at_5": rate(rows, "hit_at_5"),
            }
            for name, rows in sorted(by_subtype.items())
        },
    }


def replay(
    service: SearchService,
    cases: Iterable[EvalCase],
    *,
    k: int,
    evidence_lookup: EvidenceLookup,
    baseline_service: SearchService | None = None,
) -> dict[str, Any]:
    """执行全部用例并产出报告（EVA-002 一键回放）。

    ``baseline_service`` 用于 AC-SEA-05 的「重排后不低于重排前」：传入一个
    关闭重排的同源服务，两边跑同一批用例再逐题对比。不用响应内部推算重排前次序，
    因为那要求响应额外暴露一份未重排的排名，而附录 F 没有这个字段。
    """
    cases = list(cases)
    results = [
        run_case(service, case, k=k, evidence_lookup=evidence_lookup)
        for case in cases
    ]
    per_set: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for item in results:
        per_set[item["set_id"]].append(item)

    report: dict[str, Any] = {
        "harness_version": EVAL_HARNESS_VERSION,
        "annotation": {
            "annotator": ANNOTATOR,
            "annotation_status": ANNOTATION_STATUS,
            "label_scheme": LABEL_SCHEME,
            "human_annotators": 0,
            "adjudicated": False,
            "valid_for_p0_acceptance": False,
            "reason": (
                "§11 要求两名 ArkTS 开发者按 0—3 分级标注并由第三人仲裁；"
                "当前为机器构造的临时标注，仅可用于版本间对比与缺陷诊断"
            ),
        },
        "metrics_caveats": {
            "ndcg_at_10": (
                "在二值增益（label_scheme=binary）上计算，用于同一评测集内的重排前后对比；"
                "§11.1 要求的 0—3 分级人工 nDCG 尚未具备，不得据此声称通过验收"
            ),
        },
        "k": k,
        "per_set": {name: aggregate(rows) for name, rows in sorted(per_set.items())},
        "overall": aggregate(results),
        "results": results,
    }
    if baseline_service is not None:
        report["rerank_comparison"] = _compare_rerank(
            baseline_service, cases, results, k=k, evidence_lookup=evidence_lookup
        )
    return report


def _compare_rerank(
    baseline_service: SearchService,
    cases: Sequence[EvalCase],
    reranked: Sequence[Mapping[str, Any]],
    *,
    k: int,
    evidence_lookup: EvidenceLookup,
) -> dict[str, Any]:
    before = [
        run_case(baseline_service, case, k=k, evidence_lookup=evidence_lookup)
        for case in cases
    ]
    by_id = {item["query_id"]: item for item in before}
    promoted = [
        {
            "query_id": item["query_id"],
            "before_rank": by_id[item["query_id"]]["first_hit_rank"],
            "after_rank": item["first_hit_rank"],
        }
        for item in reranked
        if _rank_improved(by_id[item["query_id"]]["first_hit_rank"], item["first_hit_rank"])
    ]
    demoted = [
        item["query_id"]
        for item in reranked
        if _rank_improved(item["first_hit_rank"], by_id[item["query_id"]]["first_hit_rank"])
    ]
    return {
        "before": aggregate(before),
        "after": aggregate(reranked),
        "promoted_cases": promoted,
        "demoted_cases": demoted,
    }


def _rank_improved(old: int | None, new: int | None) -> bool:
    if new is None:
        return False
    return old is None or new < old


def sqlite_evidence_lookup(db_path: str) -> EvidenceLookup:
    """从知识库读取用于判定的完整文本。

    只读连接；评测不得写库。
    """
    import sqlite3

    uri = f"file:{os.path.abspath(db_path)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    cache: dict[str, str] = {}

    def lookup(hit: SearchHit) -> str:
        if hit.chunk_id is None:
            return ""
        if hit.chunk_id not in cache:
            row = conn.execute(
                "SELECT embed_text, text FROM chunks WHERE chunk_id = ?",
                (hit.chunk_id,),
            ).fetchone()
            cache[hit.chunk_id] = (row[0] or row[1] or "") if row else ""
        return cache[hit.chunk_id]

    return lookup
