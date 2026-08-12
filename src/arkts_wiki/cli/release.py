"""检索发布命令：``python -m arkts_wiki.cli.release``。

    python -m arkts_wiki.cli.release build --db work/knowledge.db
    python -m arkts_wiki.cli.release activate --release rel-xxxx --db work/knowledge.db
    python -m arkts_wiki.cli.release rollback --db work/knowledge.db
    python -m arkts_wiki.cli.release list --db work/knowledge.db

``build`` 只产出发布资产并登记，不自动激活：§9.2 的发布闸门有可能拦下这一批内容，
自动激活会让「未通过闸门」这件事在无人看见的情况下被跳过。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from ..analysis import default_analyzer
from ..config import ConfigBundle
from ..errors import ConfigurationError
from ..index.builder import IndexBuilder, ReleaseRegistry
from ..knowledge.store import SqliteKnowledgeStore
from ..logging_setup import configure
from ..service.admin import AdminService

_GAP_TITLE = "检索发布闸门未通过的来源元数据缺口"


def _build(args) -> int:
    configs = ConfigBundle(args.config)
    embedder = None
    if args.embed:
        from ..index.embeddings import FastEmbedEmbedder

        embedder = FastEmbedEmbedder(args.embedding_model)
    builder = IndexBuilder(
        configs.search_capabilities.data,
        # 摄取来源与人工发布空间共同决定 source_kind；漏一边那一批内容就会被
        # 判为 source_not_registered 而拦住发布。
        {**configs.sources.data, "manual_spaces": configs.manual_spaces.data["spaces"]},
        rules_fingerprint=configs.rules_fingerprint,
        retrieval_profile_version=configs.retrieval.version,
        analyzer=default_analyzer(configs.config_dir),
        embedder=embedder,
    )
    result = builder.build(args.db, args.work, release_id=args.release_id)

    with SqliteKnowledgeStore(args.db, create=False) as store:
        ReleaseRegistry(store).record(result)
        if result.blocking_issues and args.register_gaps:
            _register_gap(store, result)

    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    print(f"发布资产: {result.directory}", file=sys.stderr)
    if not result.validation_passed:
        print(
            "发布闸门未通过，该发布不可激活；缺口已登记，详见上面的 blocking_issues",
            file=sys.stderr,
        )
        return 3
    return 0


def _register_gap(store, result) -> None:
    """把闸门结论登记为用户可见缺口（§3.4）。

    只在没有同名未关闭缺口时新开一条：每次构建都新开一条会让缺口列表
    变成构建日志，用户看到的提示反而被淹没。
    """
    admin = AdminService(store)
    note = (
        "部分内容缺少发布所需的来源元数据（外部来源链接或人工修订号），"
        "这批内容尚未进入正式检索结果"
    )
    if note in admin.open_gap_notices():
        return
    admin.open_source_gap(
        title=_GAP_TITLE,
        impact_scope=", ".join(item["code"] for item in result.blocking_issues),
        user_facing_note=note,
        plan="补录 upstream_url / manual_revision 后重建发布（MAN-006）",
        opened_by="cli:release-build",
    )
    store.commit()


def _activate(args) -> int:
    with SqliteKnowledgeStore(args.db, create=False) as store:
        ReleaseRegistry(store).activate(args.release_id)
    print(f"已激活 {args.release_id}")
    return 0


def _rollback(args) -> int:
    with SqliteKnowledgeStore(args.db, create=False) as store:
        parent = ReleaseRegistry(store).rollback()
    print(f"已回滚到 {parent}")
    return 0


def _list(args) -> int:
    with SqliteKnowledgeStore(args.db, create=False) as store:
        rows = ReleaseRegistry(store).list_releases()
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


def _managed_bootstrap_embedder(work_root: str, parent_release_id: str):
    """Load the exact vector profile frozen by the explicit legacy parent."""

    from ..index.builder import release_dir
    from ..index.embeddings import load_embedder
    from ..index.facets import has_vector_assets

    directory = release_dir(work_root, parent_release_id)
    manifest_path = os.path.join(directory, "manifest.json")
    if not os.path.isfile(manifest_path):
        raise ConfigurationError(f"父 release manifest 不存在: {manifest_path}")
    if not has_vector_assets(directory):
        raise ConfigurationError(
            f"父 release {parent_release_id} 缺少完整向量资产，不能冻结 bootstrap 向量档案"
        )
    with open(manifest_path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    profile = manifest.get("embedding_profile")
    if not isinstance(profile, dict) or not profile.get("embedding_model"):
        raise ConfigurationError(
            f"父 release {parent_release_id} 未记录 embedding_profile"
        )
    embedder = load_embedder(profile)
    if embedder is None:
        raise ConfigurationError(
            f"父 release {parent_release_id} 的嵌入模型无法装配"
        )
    return embedder


def _bootstrap_managed(args) -> int:
    """Build, validate and optionally activate the first managed RuntimeBundle."""

    from ..service.manual import ManualDocumentService
    from ..service.publication import PublicationService

    configs = ConfigBundle(args.config)
    embedder = _managed_bootstrap_embedder(args.work, args.parent_release_id)
    builder = IndexBuilder(
        configs.search_capabilities.data,
        {**configs.sources.data, "manual_spaces": configs.manual_spaces.data["spaces"]},
        rules_fingerprint=configs.rules_fingerprint,
        retrieval_profile_version=configs.retrieval.version,
        analyzer=default_analyzer(configs.config_dir),
        embedder=embedder,
    )
    store = SqliteKnowledgeStore(args.db, create=False)
    try:
        manual = ManualDocumentService(
            store,
            configs.chunking.data,
            work_root=args.work,
            spaces_config=configs.manual_spaces.data,
        )
        publication = PublicationService(
            control_db_path=args.db,
            baseline_db_path=args.db,
            work_root=args.work,
            manual_service=manual,
            builder=builder,
            require_vectors=True,
        )
        result = publication.bootstrap_managed(
            parent_release_id=args.parent_release_id,
            requested_by=args.actor,
            rules_fingerprint=configs.rules_fingerprint,
            activate=args.activate,
        )
    finally:
        store.close()
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    if not args.activate:
        print(
            "managed RuntimeBundle 已验证并提升，但 registry 未激活；"
            "确认服务已停止后使用同一命令加 --activate",
            file=sys.stderr,
        )
    return 0


def _project_corpus(args) -> int:
    """Build and optionally activate a projected or source-refreshed successor."""

    from ..index.builder import release_dir
    from ..ingest.corpus_refresh import refresh_managed_candidate
    from ..service.manual import ManualDocumentService
    from ..service.publication import PublicationService

    configs = ConfigBundle(args.config)
    candidate_refresh = None
    if getattr(args, "refresh_sources", False):
        mirror_root = os.path.abspath(args.mirrors)
        data_root = os.path.abspath(args.data)

        def candidate_refresh(candidate_db: str, refresh_work: str):
            return refresh_managed_candidate(
                configs,
                db_path=candidate_db,
                mirror_root=mirror_root,
                data_root=data_root,
                work_root=refresh_work,
            ).to_dict()

    baseline_db = os.path.join(
        release_dir(args.work, args.parent_release_id), "knowledge.db"
    )
    embedder = _managed_bootstrap_embedder(args.work, args.parent_release_id)
    builder = IndexBuilder(
        configs.search_capabilities.data,
        {**configs.sources.data, "manual_spaces": configs.manual_spaces.data["spaces"]},
        rules_fingerprint=configs.rules_fingerprint,
        retrieval_profile_version=configs.retrieval.version,
        analyzer=default_analyzer(configs.config_dir),
        embedder=embedder,
    )
    store = SqliteKnowledgeStore(args.db, create=False)
    try:
        manual = ManualDocumentService(
            store,
            configs.chunking.data,
            work_root=args.work,
            spaces_config=configs.manual_spaces.data,
        )
        publication = PublicationService(
            control_db_path=args.db,
            baseline_db_path=baseline_db,
            work_root=args.work,
            manual_service=manual,
            builder=builder,
            require_vectors=True,
        )
        result = publication.project_corpus_managed(
            parent_release_id=args.parent_release_id,
            requested_by=args.actor,
            rules_fingerprint=configs.rules_fingerprint,
            corpus_profile=configs.corpus.data,
            candidate_refresh=candidate_refresh,
            activate=args.activate,
        )
    finally:
        store.close()
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    if not args.activate:
        print(
            (
                "全量中文语料 RuntimeBundle 已验证并提升，但 registry 未激活；"
                if getattr(args, "refresh_sources", False)
                else "语料投影 RuntimeBundle 已验证并提升，但 registry 未激活；"
            )
            + "完成回归并停止服务后，用相同命令加 --activate",
            file=sys.stderr,
        )
    return 0


def _opensearch(args) -> int:
    from opensearchpy import OpenSearch

    from ..index.builder import release_dir
    from ..index.opensearch_index import push_release

    directory = release_dir(args.work, args.release_id)
    if not os.path.isdir(directory):
        print(f"发布资产不存在: {directory}", file=sys.stderr)
        return 2
    client = OpenSearch(hosts=[args.url], verify_certs=False, ssl_show_warn=False)
    report = push_release(
        client,
        db_path=args.db,
        release_dir=directory,
        release_id=args.release_id,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _seed_vector_cache(args) -> int:
    """把已有发布的向量导入缓存，使后续重建只嵌入真正变化的切片。

    不做任何推理：那些向量本就是同一档案下算出来的。
    """
    import sqlite3

    import numpy as np

    from ..index.builder import release_dir
    from ..index.embeddings import FastEmbedEmbedder, VectorCache
    from ..index.facets import has_vector_assets, vector_asset_paths

    directory = release_dir(args.work, args.release_id)
    if not has_vector_assets(directory):
        print(f"发布 {args.release_id} 不含向量资产", file=sys.stderr)
        return 2

    with open(os.path.join(directory, "manifest.json"), encoding="utf-8") as handle:
        manifest = json.load(handle)
    recorded = manifest.get("embedding_profile") or {}

    embedder = FastEmbedEmbedder(
        str(recorded.get("embedding_model") or args.embedding_model),
        input_chars=int(recorded.get("input_chars", 512)),
    )
    cache = VectorCache(args.work, embedder)
    expected = cache.vector_affecting_profile()
    mismatch = {
        key: (recorded.get(key), value)
        for key, value in expected.items()
        if recorded.get(key) != value
    }
    if mismatch:
        # 档案不一致时导入的向量与当前模型不在同一空间，
        # 而余弦相似度依然会给出 0—1 之间的正常数值，看不出异常。
        print(
            json.dumps({"error": "embedding_profile_mismatch", "fields": mismatch}, ensure_ascii=False, indent=2),
            file=sys.stderr,
        )
        return 2

    vectors_path, ids_path = vector_asset_paths(directory)
    with open(ids_path, encoding="utf-8") as handle:
        ids = json.load(handle)["ids"]
    matrix = np.load(vectors_path, mmap_mode="r")

    connection = sqlite3.connect(f"file:{os.path.abspath(args.db)}?mode=ro", uri=True)
    try:
        rows = dict(
            connection.execute(
                "SELECT chunk_id, COALESCE(embed_text, text) FROM chunks"
            ).fetchall()
        )
    finally:
        connection.close()

    keep = [(position, rows[cid]) for position, cid in enumerate(ids) if cid in rows]
    report = cache.seed(
        [text for _, text in keep], matrix[[position for position, _ in keep]]
    )
    report["release_id"] = args.release_id
    report["fingerprint"] = cache.fingerprint
    report["chunks_missing_from_db"] = len(ids) - len(keep)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检索发布：构建派生索引、冻结能力声明、激活与回滚")
    parser.add_argument("--config", default="config")
    parser.add_argument("--db", default=os.path.join("work", "knowledge.db"))
    parser.add_argument("--work", default="work")
    parser.add_argument("--log", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build", help="构建派生检索资产并冻结能力声明")
    build.add_argument("--release-id", default=None)
    build.add_argument(
        "--embed",
        action="store_true",
        help="同时生成语义通道向量（DEC-005）；不给出时能力声明不包含 vector 通道",
    )
    build.add_argument("--embedding-model", default="BAAI/bge-small-zh-v1.5")
    build.add_argument(
        "--no-register-gaps",
        dest="register_gaps",
        action="store_false",
        help="闸门未通过时不登记来源缺口（默认登记）",
    )
    build.set_defaults(func=_build, register_gaps=True)

    activate = sub.add_parser("activate", help="激活发布（原子指针切换）")
    activate.add_argument("--release", dest="release_id", required=True)
    activate.set_defaults(func=_activate)

    rollback = sub.add_parser("rollback", help="回滚到父发布")
    rollback.set_defaults(func=_rollback)

    listing = sub.add_parser("list", help="列出全部发布")
    listing.set_defaults(func=_list)

    bootstrap = sub.add_parser(
        "bootstrap-managed",
        help="从 legacy 控制库构建首个隔离 managed RuntimeBundle",
    )
    bootstrap.add_argument(
        "--parent-release",
        dest="parent_release_id",
        required=True,
        help=(
            "显式绑定与当前控制库 knowledge_digest 完全一致的 active legacy release；"
            "provenance repair 后必须先 build --embed 并激活一个门禁通过的新 legacy release"
        ),
    )
    bootstrap.add_argument(
        "--actor",
        required=True,
        help="写入 registry 审计的已认证管理员主体",
    )
    bootstrap.add_argument(
        "--activate",
        action="store_true",
        help="全部门禁通过后离线原子切换 registry；默认只构建、验证和提升",
    )
    bootstrap.set_defaults(func=_bootstrap_managed)

    project = sub.add_parser(
        "project-corpus",
        help="从活动 managed RuntimeBundle 构建版本化中文主语料 successor",
    )
    project.add_argument(
        "--parent-release",
        dest="parent_release_id",
        required=True,
        help="必须与 registry 中唯一活动的 managed release 完全一致",
    )
    project.add_argument(
        "--actor",
        required=True,
        help="写入 registry 审计的已认证管理员主体",
    )
    project.add_argument(
        "--activate",
        action="store_true",
        help="全部门禁通过后离线原子切换 registry；默认只构建、验证和提升",
    )
    project.set_defaults(func=_project_corpus)

    refresh = sub.add_parser(
        "refresh-corpus",
        help="在隔离候选中补摄取固定 commit 的完整中文文档并构建 managed successor",
    )
    refresh.add_argument(
        "--parent-release",
        dest="parent_release_id",
        required=True,
        help="必须与 registry 中唯一活动的 managed release 完全一致",
    )
    refresh.add_argument(
        "--actor",
        required=True,
        help="写入 registry 审计的已认证管理员主体",
    )
    refresh.add_argument(
        "--mirrors",
        default=os.path.join("sync", "mirrors"),
        help="固定 Git 裸镜像根目录",
    )
    refresh.add_argument(
        "--data",
        default="data",
        help="只读文件证据区；当前 profile 不摄取文件来源",
    )
    refresh.add_argument(
        "--activate",
        action="store_true",
        help="全部门禁通过后离线原子切换 registry；默认只构建、验证和提升",
    )
    refresh.set_defaults(func=_project_corpus, refresh_sources=True)

    opensearch = sub.add_parser(
        "opensearch", help="把发布资产推送到 OpenSearch（索引名带发布号，新旧可共存）"
    )
    opensearch.add_argument("--release", dest="release_id", required=True)
    opensearch.add_argument("--url", default="http://127.0.0.1:9200")
    opensearch.set_defaults(func=_opensearch)

    seed = sub.add_parser(
        "seed-vector-cache",
        help="把已有发布的向量导入缓存，使后续重建只嵌入变化的切片",
    )
    seed.add_argument("--release", dest="release_id", required=True)
    seed.add_argument("--embedding-model", default="BAAI/bge-small-zh-v1.5")
    seed.set_defaults(func=_seed_vector_cache)

    args = parser.parse_args(argv)
    configure(log_file=args.log)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
