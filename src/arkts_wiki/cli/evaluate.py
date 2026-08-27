"""评测集回放：``python -m arkts_wiki.cli.evaluate``（EVA-002）。

    python -m arkts_wiki.cli.evaluate --db work/knowledge.db --out work/eval

回放经过服务层，指标定义见 SRS §11.1。产出的标注为机器构造的临时标注，
不可用于 P0 发布判定——报告中会显式标注该状态。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

from ..config import ConfigBundle
from ..index.builder import release_dir
from ..logging_setup import configure
from ..service import evaluation
from .common import _active_release, _gap_notices, open_search_service


@dataclass(frozen=True, slots=True)
class _RuntimeBinding:
    release_id: str
    control_db_path: str
    runtime_db_path: str


def _resolve_runtime_binding(
    *, control_db_path: str, work_root: str, release_id: str | None
) -> _RuntimeBinding:
    """Resolve the exact RuntimeBundle database used by production search."""
    control = os.path.abspath(control_db_path)
    resolved_release = release_id or _active_release(control)
    managed = os.path.abspath(
        os.path.join(release_dir(work_root, resolved_release), "knowledge.db")
    )
    return _RuntimeBinding(
        release_id=resolved_release,
        control_db_path=control,
        runtime_db_path=managed if os.path.isfile(managed) else control,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="评测集回放（经服务层）")
    parser.add_argument("--config", default="config", help="规则配置目录")
    parser.add_argument("--db", default=os.path.join("work", "knowledge.db"))
    parser.add_argument("--work", default="work", help="工作区根目录（发布资产所在处）")
    parser.add_argument("--eval-dir", default=os.path.join("config", "eval"))
    parser.add_argument("--out", default=os.path.join("work", "eval"))
    parser.add_argument("--release-id", default=None)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument(
        "--compare-rerank",
        action="store_true",
        help="同时回放一份关闭重排的对照（AC-SEA-05：重排后 nDCG 不得低于重排前）",
    )
    parser.add_argument("--log", default=None)
    args = parser.parse_args(argv)

    configure(log_file=args.log)
    configs = ConfigBundle(args.config)

    cases: list[evaluation.EvalCase] = []
    for name in sorted(os.listdir(args.eval_dir)):
        if name.endswith(".jsonl"):
            cases.extend(evaluation.load_cases(os.path.join(args.eval_dir, name)))
    if not cases:
        print(f"评测集目录为空: {args.eval_dir}", file=sys.stderr)
        return 2

    binding = _resolve_runtime_binding(
        control_db_path=args.db,
        work_root=args.work,
        release_id=args.release_id,
    )
    gap_notices = _gap_notices(binding.control_db_path)
    service, backend = open_search_service(
        db_path=binding.runtime_db_path,
        work_root=args.work,
        configs=configs,
        release_id=binding.release_id,
        gap_notices=gap_notices,
    )
    baseline_service = None
    baseline_backend = None
    if args.compare_rerank:
        baseline_service, baseline_backend = open_search_service(
            db_path=binding.runtime_db_path,
            work_root=args.work,
            configs=configs,
            release_id=binding.release_id,
            gap_notices=gap_notices,
            rerank=False,
        )
    try:
        report = evaluation.replay(
            service,
            cases,
            k=args.k,
            evidence_lookup=evaluation.sqlite_evidence_lookup(binding.runtime_db_path),
            baseline_service=baseline_service,
        )
    finally:
        backend.close()
        if baseline_backend is not None:
            baseline_backend.close()

    run_id = datetime.now(UTC).astimezone().strftime("%Y%m%d_%H%M%S")
    report["run_id"] = run_id
    report["generated_at"] = (
        datetime.now(UTC).astimezone().isoformat(timespec="seconds")
    )
    report["bound_release"] = {
        "index_release_id": backend.release_info().get("index_release_id"),
        # ``db_path`` is retained as a compatibility alias for older report readers.
        "db_path": binding.runtime_db_path,
        "control_db_path": binding.control_db_path,
        "runtime_db_path": binding.runtime_db_path,
        "rules_fingerprint": configs.rules_fingerprint,
        "rule_versions": configs.manifest_versions(),
    }
    report["eval_set_versions"] = {case.set_id: case.set_version for case in cases}
    # 检索档案（分析器/融合/重排）必须进报告：不同档案下的分数不可直接相比。
    report["retrieval_profiles"] = service.retrieval_profiles
    # 授权闸门状态必须进报告：关闭着闸门跑出的分数，
    # 与开启后的分数不可直接相比（LIC-002）。
    report["license_gate"] = configs.governance.data.get("license_gate", {})

    out_dir = os.path.join(args.out, run_id)
    os.makedirs(out_dir, exist_ok=True)
    results = report.pop("results")
    with open(
        os.path.join(out_dir, "results.jsonl"), "w", encoding="utf-8", newline="\n"
    ) as handle:
        handle.writelines(
            json.dumps(item, ensure_ascii=False) + "\n" for item in results
        )
    with open(
        os.path.join(out_dir, "eval_report.json"), "w", encoding="utf-8", newline="\n"
    ) as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    overall = report["overall"]
    for set_id, metrics in report["per_set"].items():
        print(
            f"  {set_id:14s} Hit@1={metrics['hit_at_1']} Hit@3={metrics['hit_at_3']} "
            f"Hit@5={metrics['hit_at_5']} MRR={metrics['mrr']}"
        )
    print(
        f"  合计 Hit@1={overall['hit_at_1']} Hit@3={overall['hit_at_3']} "
        f"Hit@5={overall['hit_at_5']} MRR={overall['mrr']} "
        f"可追溯={overall['source_traceable_rate']}"
    )
    print(f"  报告：{os.path.join(out_dir, 'eval_report.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
