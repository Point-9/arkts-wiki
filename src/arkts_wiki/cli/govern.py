"""治理命令行：``python -m arkts_wiki.cli.govern``。

目前只做一件事：把**已有证据**里的已批准远程地址补录进 ``repositories.remote``。

这不是为了拉取代码（M1 不做远程同步，DEC-013），而是 SEA-013 的必要前提——
没有 host → 仓库的映射，用户粘贴上游文档链接就无从定位。地址取自
``sync/mirrors/_manifest/build_*.json``：那是建镜像时逐仓校验过 refs 摘要并把
origin 改写为已批准 HTTPS 远程的记录，属于既有证据，不是这里现编的。
"""

from __future__ import annotations

import argparse
import glob
import json
import os

from ..errors import ConfigurationError
from ..knowledge.store import SqliteKnowledgeStore
from ..logging_setup import configure
from ..service.admin import AdminService

_MANIFEST_GLOB = os.path.join("sync", "mirrors", "_manifest", "build_*.json")


def load_approved_remotes(manifest_glob: str = _MANIFEST_GLOB) -> dict[str, str]:
    """从最新一份镜像清单读取 repo_path → 已批准远程。

    取**最新**一份而不是合并全部：不同批次可能记录过不同的地址，合并会得到一个
    从未真实存在过的组合。
    """
    paths = sorted(glob.glob(manifest_glob))
    if not paths:
        raise ConfigurationError(
            f"未找到镜像清单 {manifest_glob}；无已批准远程地址可补录"
        )
    with open(paths[-1], encoding="utf-8") as handle:
        manifest = json.load(handle)
    remotes: dict[str, str] = {}
    for item in manifest.get("results") or []:
        origin = item.get("origin")
        if item.get("repo_path") and origin and origin.startswith("https://"):
            remotes[item["repo_path"]] = origin
    return remotes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="治理操作（授权、审核、来源登记）")
    parser.add_argument("--db", default=os.path.join("work", "knowledge.db"))
    parser.add_argument("--log", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    remotes = sub.add_parser(
        "register-remotes", help="从镜像清单补录已批准远程地址（SEA-013 前提）"
    )
    remotes.add_argument("--manifest", default=_MANIFEST_GLOB)
    remotes.add_argument("--by", required=True, help="登记人")
    remotes.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    configure(log_file=args.log)

    if args.command == "register-remotes":
        return _register_remotes(args)
    return 1


def _register_remotes(args) -> int:
    approved = load_approved_remotes(args.manifest)
    if args.dry_run:
        print(json.dumps(approved, ensure_ascii=False, indent=2))
        return 0

    store = SqliteKnowledgeStore(args.db, create=False)
    try:
        admin = AdminService(store)
        known = {row[0] for row in store.fetch("SELECT repo_path FROM repositories")}
        registered, skipped = 0, []
        for repo_path, remote in sorted(approved.items()):
            if repo_path not in known:
                skipped.append(repo_path)
                continue
            admin.register_remote(
                repo_path=repo_path,
                remote=remote,
                registered_by=args.by,
                rationale=f"来自镜像清单 {os.path.basename(args.manifest)} 的已批准 origin",
            )
            registered += 1
        store.commit()
    finally:
        store.close()

    print(json.dumps({"registered": registered, "not_in_corpus": skipped}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
