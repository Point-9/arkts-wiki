"""安全修复冻结语料 provenance；默认只输出 dry-run 计划。"""

from __future__ import annotations

import argparse
import json
import os
import sys

from ..knowledge.provenance_repair import (
    ProvenanceRepairError,
    inspect_provenance_repair,
    repair_provenance,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从来源配置、冻结 snapshot 和 Git mirror 修复 provenance"
    )
    parser.add_argument("--db", default=os.path.join("work", "knowledge.db"))
    parser.add_argument("--sources", default=os.path.join("config", "m0_sources.json"))
    parser.add_argument("--snapshots", default=os.path.join("work", "snapshots"))
    parser.add_argument("--mirrors", default=os.path.join("sync", "mirrors"))
    parser.add_argument(
        "--data-root",
        default="data",
        help="冻结原文件根目录；file_external 会逐文件复核 SHA-256",
    )
    parser.add_argument(
        "--backup-dir", default=os.path.join("work", "backups", "provenance-repair")
    )
    parser.add_argument("--actor", default="system:provenance-repair")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="显式创建备份并应用；省略时只读 dry-run",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.apply:
            report = repair_provenance(
                args.db,
                sources_path=args.sources,
                snapshots_root=args.snapshots,
                mirrors_root=args.mirrors,
                data_root=args.data_root,
                backup_dir=args.backup_dir,
                actor=args.actor,
            )
        else:
            report = inspect_provenance_repair(
                args.db,
                sources_path=args.sources,
                snapshots_root=args.snapshots,
                mirrors_root=args.mirrors,
                data_root=args.data_root,
            )
    except (FileNotFoundError, ProvenanceRepairError) as exc:
        payload = (
            exc.to_dict()
            if isinstance(exc, ProvenanceRepairError)
            else {"code": "file_not_found", "message": str(exc), "context": {}}
        )
        print(json.dumps({"error": payload}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
