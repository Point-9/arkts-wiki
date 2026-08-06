"""全量摄取命令：``python -m arkts_wiki.cli.ingest``。

    python -m arkts_wiki.cli.ingest --work work --db work/knowledge.db
    python -m arkts_wiki.cli.ingest --source openharmony_docs --no-store

默认只跑到中间产物落盘；给出 ``--db`` 才装配入库，这样可以先确认解析结果
再决定是否写库。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from ..config import ConfigBundle
from ..ingest.pipeline import IngestPipeline
from ..logging_setup import configure


def _load_document_exclusions(path: str) -> dict[str, dict]:
    """读取已入库的排除规则（MIG-005：以规则过滤而非删文件）。"""
    exclusions: dict[str, dict] = {}
    if not os.path.exists(path):
        return exclusions
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("status") != "active" or record.get("scope") != "document":
                continue
            if not record.get("repo_path"):
                continue
            exclusions.setdefault(record["repo_path"], {})[record["relative_path"]] = {
                "rule": record["rule"],
                "reason": record.get("reason"),
                "exclusion_id": record["exclusion_id"],
            }
    return exclusions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="全量摄取：快照 → 解析 → 装配 → 入库")
    parser.add_argument("--config", default="config", help="规则配置目录")
    parser.add_argument("--mirrors", default=os.path.join("sync", "mirrors"), help="裸镜像根目录")
    parser.add_argument("--data", default="data", help="只读证据区根目录")
    parser.add_argument("--work", default="work", help="工作区根目录")
    parser.add_argument("--rules", default=os.path.join("sync", "rules", "exclusions.jsonl"))
    parser.add_argument("--parser-service", default=None, help="Node 解析服务目录，默认取仓库内 tools/arkts-parser")
    parser.add_argument("--source", action="append", dest="sources", help="只跑指定来源，可重复")
    parser.add_argument("--db", default=None, help="知识库路径；不给则只落中间产物")
    parser.add_argument("--report", default=None, help="运行报告输出路径")
    parser.add_argument("--log", default=None, help="结构化日志输出路径")
    args = parser.parse_args(argv)

    configure(log_file=args.log)

    configs = ConfigBundle(args.config)
    pipeline = IngestPipeline(
        configs,
        mirror_root=args.mirrors,
        data_root=args.data,
        work_root=args.work,
        parser_service_dir=args.parser_service,
    )
    result = pipeline.run(
        args.sources,
        db_path=args.db,
        document_exclusions=_load_document_exclusions(args.rules),
    )

    report_path = args.report or os.path.join(args.work, "ingest_report.json")
    pipeline.write_run_report(result, report_path)

    summary = result.to_dict()
    print(json.dumps(summary["counts"], ensure_ascii=False, indent=2))
    print(f"报告: {report_path}", file=sys.stderr)
    if result.failures:
        print(f"失败 {len(result.failures)} 项，详见报告", file=sys.stderr)
    if result.deferred:
        print(f"待人工处理 {len(result.deferred)} 项，详见报告", file=sys.stderr)

    if args.db:
        collisions = result.applied.report.total_collisions if result.applied else 0
        problems = {key: value for key, value in result.integrity.items() if value}
        if collisions:
            print(f"标识碰撞 {collisions} 处——有记录被覆盖，知识库不可发布", file=sys.stderr)
        if problems:
            print(f"完整性问题: {json.dumps(problems, ensure_ascii=False)}", file=sys.stderr)
        if not result.ok:
            # 这两类问题意味着库里已经有错误数据，继续发布会把错误带到检索结果里，
            # 因此必须让调用方（含 CI）看到非零退出。
            return 2
        print("知识库校验通过", file=sys.stderr)

    # 单项失败与待处理项不算命令失败：它们已被记录且可重试，
    # 让整条命令非零退出会掩盖"绝大部分内容已成功摄取"这个事实。
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
