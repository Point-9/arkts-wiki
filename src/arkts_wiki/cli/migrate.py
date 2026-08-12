"""显式迁移知识库控制面模式。默认只做 dry-run。"""

from __future__ import annotations

import argparse
import json
import os

from ..knowledge.migrations import inspect_migration, migrate_knowledge_db


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安全迁移 ArkTS Wiki 知识库模式")
    parser.add_argument("--db", default=os.path.join("work", "knowledge.db"))
    parser.add_argument(
        "--backup-dir", default=os.path.join("work", "backups", "schema-migrations")
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="显式应用迁移；省略时仅执行只读 dry-run",
    )
    args = parser.parse_args(argv)
    report = (
        migrate_knowledge_db(args.db, backup_dir=args.backup_dir)
        if args.apply
        else inspect_migration(args.db)
    )
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
