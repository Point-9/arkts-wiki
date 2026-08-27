"""HTTP 服务入口：``python -m arkts_wiki.cli.serve``。

    python -m arkts_wiki.cli.serve --db work/knowledge.db --port 8000

绑定到当前激活的发布；没有激活发布时直接失败而不是回退到「随便找一个库」——
检索结果必须能回答「这是哪个发布的结果」。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
from datetime import datetime, timezone

from ..config import ConfigBundle
from ..errors import ConfigurationError
from ..logging_setup import configure
from .common import _gap_notices, open_search_service


def build_app(
    db_path: str,
    work_root: str,
    config_dir: str,
    release_id: str | None = None,
    *,
    with_ai: bool = False,
    trusted_origins: tuple[str, ...] | None = None,
    run_publication_worker: bool = False,
):
    try:
        from ..service.http import create_app
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的显式提示
        raise ConfigurationError(
            "HTTP 接口需要 fastapi：pip install \"arkts-wiki[http]\""
        ) from exc

    configs = ConfigBundle(config_dir)
    password_hash = os.environ.get("ARKTS_WIKI_ADMIN_PASSWORD_HASH", "").strip()
    if not password_hash:
        raise ConfigurationError(
            "缺少 ARKTS_WIKI_ADMIN_PASSWORD_HASH；先运行 "
            "python -m arkts_wiki.cli.auth hash-password，再把输出放入服务器环境变量"
        )
    if not password_hash.startswith("$arkts-scrypt$"):
        raise ConfigurationError("ARKTS_WIKI_ADMIN_PASSWORD_HASH 格式无效")
    requested_release = _select_boot_release(
        db_path, work_root, explicit_release=release_id
    )
    managed_db = _managed_knowledge_path(work_root, requested_release)
    runtime_db_path = managed_db or os.path.abspath(db_path)
    service, backend = open_search_service(
        db_path=runtime_db_path,
        work_root=work_root,
        configs=configs,
        release_id=requested_release,
        # managed knowledge.db 是只读正式投影，不携带 source_gaps 控制表。
        # 用户可见缺口提示始终从控制库读取，再显式注入搜索服务。
        gap_notices=_gap_notices(os.path.abspath(db_path)),
    )
    resolved_release = service.capabilities.index_release_id
    from ..knowledge.store import SqliteKnowledgeStore
    from ..service.admin import AdminService
    from ..service.auth import (
        AuthService,
        KnowledgeSessionStore,
        SessionCookiePolicy,
    )
    from ..service.catalog import CatalogService
    from ..service.library import LibraryService
    from ..service.manual import ManualDocumentService
    from ..service.publication import PublicationService
    from ..service.publication_worker import PublicationWorker
    from ..service.runtime import RuntimeBundle, RuntimeRouter

    # 控制库保存草稿、会话、任务和审计；在线阅读使用独立只读连接，后续能与
    # 搜索索引作为完整 RuntimeBundle 一起切换。
    control_store = SqliteKnowledgeStore(db_path, create=False)
    runtime_store = SqliteKnowledgeStore(
        runtime_db_path, create=False, read_only=True
    )
    admin = AdminService(control_store)
    ai = build_ai_service(configs, service, db_path) if with_ai else None
    initial_library = LibraryService(runtime_store)
    runtime = RuntimeRouter(
        RuntimeBundle(
            release_id=resolved_release,
            search=service,
            library=initial_library,
            knowledge_db=runtime_db_path,
            backend=backend,
            store=runtime_store,
            ai=ai,
            # 历史 release 没有 knowledge.db 时按 legacy_replay；managed release
            # 必须用 manifest/checksum 自检，绝不把新索引配到旧控制库正文。
            manifest=(
                _load_manifest(work_root, resolved_release) if managed_db else {}
            ),
        )
    )
    manual = ManualDocumentService(
        control_store,
        configs.chunking.data,
        work_root=work_root,
        admin=admin,
        spaces_config=configs.manual_spaces.data,
    )
    builder = _publication_builder(
        configs,
        work_root,
        resolved_release,
        embedder=getattr(backend, "_embedder", None),
    )
    baseline = _managed_knowledge_path(work_root, resolved_release) or os.path.abspath(db_path)
    def activate(job, bundle_dir: str) -> None:
        candidate = _open_runtime_bundle(
            configs,
            work_root,
            bundle_dir,
            job.candidate_release_id,
            control_db_path=os.path.abspath(db_path),
            with_ai=with_ai,
        )

        def commit_registry() -> None:
            manifest = dict(candidate.manifest)
            now = _utcnow()
            with control_store.transaction():
                for (active_id,) in control_store.fetch(
                    "SELECT release_id FROM index_releases WHERE is_active=1"
                ):
                    control_store.upsert(
                        "index_releases", [{"release_id": active_id, "is_active": 0}]
                    )
                control_store.upsert(
                    "index_releases",
                    [
                        {
                            "release_id": candidate.release_id,
                            "parent_release_id": job.parent_release_id,
                            "knowledge_digest": manifest.get("knowledge_digest"),
                            "rules_fingerprint": job.rules_fingerprint,
                            "manifest_path": os.path.join(bundle_dir, "manifest.json"),
                            "quality_metrics_json": json.dumps(
                                manifest.get("validation_report") or {}, ensure_ascii=False
                            ),
                            "validation_passed": 1,
                            "is_active": 1,
                            "built_at": manifest.get("built_at") or now,
                            "activated_at": now,
                        }
                    ],
                )

        runtime.activate(candidate, commit_registry=commit_registry)

    publication = PublicationService(
        control_db_path=db_path,
        baseline_db_path=baseline,
        work_root=work_root,
        manual_service=manual,
        builder=builder,
        activate=activate,
        require_vectors=True,
    )
    # 隐式启动已经按 registry 装载其 active RuntimeBundle；若上次进程恰好在
    # registry 提交后、job 完成前崩溃，只补齐控制面终态，绝不重复 runtime swap。
    # 显式 --release 属于回放，不能据此替 registry 中另一个 release 完成任务。
    if release_id is None:
        publication.recover_committed_activations()

    def active_duplicate_lookup(
        normalized_hash: str, document_id: str
    ) -> dict | None:
        with runtime.lease() as bundle:
            rows = bundle.store.fetch(
                "SELECT document_id,title,snapshot_url FROM documents "
                "WHERE normalized_hash=? AND document_id<>? "
                "AND lifecycle_state IS NOT 'tombstoned' LIMIT 1",
                (normalized_hash, document_id),
            )
        if not rows:
            return None
        return {
            "document_id": rows[0][0],
            "title": rows[0][1],
            "snapshot_url": rows[0][2],
        }

    manual.configure_publication(
        publication,
        active_release=lambda: runtime.release_id,
        active_duplicate_lookup=active_duplicate_lookup,
        rules_fingerprint=configs.rules_fingerprint,
    )

    auth = AuthService(
        KnowledgeSessionStore(control_store),
        username=os.environ.get("ARKTS_WIKI_ADMIN_USER", "admin"),
        password_hash=password_hash,
    )
    secure_cookie = os.environ.get("ARKTS_WIKI_COOKIE_SECURE", "1").lower() not in {
        "0",
        "false",
        "no",
    }
    origins = trusted_origins or _trusted_origins_from_env()

    app = create_app(
        service,
        ai,
        library=initial_library,
        catalog=CatalogService(control_store),
        admin=admin,
        manual=manual,
        auth=auth,
        cookie_policy=SessionCookiePolicy(secure=secure_cookie),
        trusted_origins=origins,
        publication=publication,
        runtime=runtime,
    )

    worker = None
    worker_thread = None
    if run_publication_worker:
        worker = PublicationWorker(publication)
        worker_thread = threading.Thread(
            target=worker.run,
            name="arkts-wiki-publication-worker",
            daemon=True,
        )

        @app.on_event("startup")
        def _start_publication_worker() -> None:
            assert worker_thread is not None
            worker_thread.start()

    @app.on_event("shutdown")
    def _close_resources() -> None:
        if worker is not None and worker_thread is not None:
            worker.stop()
            worker_thread.join(timeout=30)
            if worker_thread.is_alive():
                # 构建不可被半途强杀；持久 lease 超时后可由下一进程重领。
                return
        runtime.close()
        runtime.wait_for_retired(timeout=30)
        control_store.close()

    app.state.runtime_router = runtime
    app.state.publication_service = publication
    app.state.publication_worker = worker
    return app


def build_ai_service(configs: ConfigBundle, search_service, db_path: str):
    """装配 AIService。凭据缺失时直接失败，不静默启动一个用不了的 AI 入口。"""
    from ..knowledge.store import SqliteKnowledgeStore
    from ..service.ai import AILimits, AIService
    from ..service.deepseek import DeepSeekClient

    profile = configs.ai
    provider = profile["provider"]
    limits = profile["limits"]
    boundary = profile["data_boundary"]
    client = DeepSeekClient(
        model=provider["model"],
        temperature=provider["temperature"],
        timeout_seconds=provider["timeout_seconds"],
        max_output_tokens=provider["max_output_tokens"],
    )
    return AIService(
        client,
        search_service,
        limits=AILimits(
            max_search_calls=limits["max_search_calls"],
            max_turns=limits["max_turns"],
            max_seconds=limits["max_seconds"],
            max_hits_per_search=limits["max_hits_per_search"],
            snippet_chars=limits["snippet_chars"],
        ),
        store=SqliteKnowledgeStore(db_path, create=False),
        allow_external_send=bool(boundary["allow_external_send"]),
    )


def _publication_builder(
    configs: ConfigBundle,
    work_root: str,
    release_id: str,
    *,
    embedder,
):
    from ..analysis import default_analyzer
    from ..index.builder import IndexBuilder

    if "vector" in _capability_channels(work_root, release_id) and embedder is None:
        raise ConfigurationError(
            f"活动 release {release_id} 声明 vector 通道但嵌入器未成功加载；"
            "人工发布不会降级为无向量候选"
        )
    return IndexBuilder(
        configs.search_capabilities.data,
        {**configs.sources.data, "manual_spaces": configs.manual_spaces.data["spaces"]},
        rules_fingerprint=configs.rules_fingerprint,
        retrieval_profile_version=configs.retrieval.version,
        analyzer=default_analyzer(configs.config_dir),
        embedder=embedder,
    )


def _capability_channels(work_root: str, release_id: str) -> tuple[str, ...]:
    path = os.path.join(work_root, "releases", release_id, "capabilities.json")
    try:
        with open(path, encoding="utf-8") as handle:
            return tuple(json.load(handle).get("supported_channels") or ())
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"活动 release 能力声明不可读取: {path}") from exc


def _managed_knowledge_path(work_root: str, release_id: str) -> str | None:
    path = os.path.join(work_root, "releases", release_id, "knowledge.db")
    return os.path.abspath(path) if os.path.isfile(path) else None


def _select_boot_release(
    db_path: str, work_root: str, *, explicit_release: str | None
) -> str:
    """拒绝不完整 managed 指针，并在隐式启动时恢复上一完整 release。"""
    if explicit_release:
        _preflight_release(work_root, explicit_release)
        return explicit_release

    from ..knowledge.store import SqliteKnowledgeStore
    from ..service.admin import AdminService

    with SqliteKnowledgeStore(db_path, create=False) as store:
        active = store.fetch(
            "SELECT release_id FROM index_releases WHERE is_active=1 LIMIT 1"
        )
        if not active:
            raise ConfigurationError("当前没有激活的检索发布")
        original = active[0][0]
        current = original
        visited: set[str] = set()
        failures: list[str] = []
        while current and current not in visited:
            visited.add(current)
            try:
                _preflight_release(work_root, current)
                if current != original:
                    with store.transaction():
                        for (release_value,) in store.fetch(
                            "SELECT release_id FROM index_releases WHERE is_active=1"
                        ):
                            store.upsert(
                                "index_releases",
                                [{"release_id": release_value, "is_active": 0}],
                            )
                        store.upsert(
                            "index_releases",
                            [
                                {
                                    "release_id": current,
                                    "is_active": 1,
                                    "rolled_back_from": original,
                                }
                            ],
                        )
                        AdminService(store)._audit(  # noqa: SLF001 - 系统恢复共用审计事实
                            actor="system:startup-recovery",
                            action="release.recovered",
                            object_type="index_release",
                            object_id=current,
                            before={"active_release_id": original, "failures": failures},
                            after={"active_release_id": current},
                        )
                return current
            except ConfigurationError as exc:
                failures.append(f"{current}: {exc}")
            parent = store.fetch(
                "SELECT parent_release_id FROM index_releases WHERE release_id=?",
                (current,),
            )
            current = parent[0][0] if parent else None
    raise ConfigurationError(
        "活动 RuntimeBundle 不完整，且没有可恢复父 release: " + "; ".join(failures)
    )


def _preflight_release(work_root: str, release_id: str) -> None:
    directory = os.path.join(work_root, "releases", release_id)
    manifest_path = os.path.join(directory, "manifest.json")
    if not os.path.isfile(manifest_path):
        raise ConfigurationError(f"release manifest 不存在: {manifest_path}")
    manifest = _load_manifest(work_root, release_id)
    managed = bool(
        manifest.get("publication_job_id")
        or manifest.get("knowledge_db") == "knowledge.db"
        or manifest.get("assets")
    )
    if not managed:
        # 历史发布没有成套 knowledge snapshot，按显式 legacy_replay 兼容。
        return
    if manifest.get("release_id") != release_id:
        raise ConfigurationError("managed manifest release_id 不匹配")
    for gate in ("validation_passed", "build_ok", "quality_ok", "publishable"):
        if manifest.get(gate) is not True:
            raise ConfigurationError(f"managed release 的 {gate} 未通过")
    assets = manifest.get("assets")
    if not isinstance(assets, dict) or "knowledge.db" not in assets:
        raise ConfigurationError("managed release 缺少 knowledge.db 资产登记")
    for name, item in assets.items():
        relative = str(item.get("path") or name)
        path = os.path.abspath(os.path.join(directory, relative))
        if os.path.commonpath((os.path.abspath(directory), path)) != os.path.abspath(directory):
            raise ConfigurationError(f"managed 资产路径越界: {relative}")
        if not os.path.isfile(path) or os.path.getsize(path) != int(item.get("size", -1)):
            raise ConfigurationError(f"managed 资产缺失或大小不符: {relative}")
        if item.get("sha256") and _sha256(path) != item["sha256"]:
            raise ConfigurationError(f"managed 资产摘要不符: {relative}")


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_manifest(work_root: str, release_id: str) -> dict:
    path = os.path.join(work_root, "releases", release_id, "manifest.json")
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"managed RuntimeBundle manifest 不可读取: {path}") from exc
    if not isinstance(value, dict):
        raise ConfigurationError(f"managed RuntimeBundle manifest 不是对象: {path}")
    return value


def _open_runtime_bundle(
    configs: ConfigBundle,
    work_root: str,
    bundle_dir: str,
    release_id: str | None,
    *,
    control_db_path: str,
    with_ai: bool,
):
    from ..knowledge.store import SqliteKnowledgeStore
    from ..service.library import LibraryService
    from ..service.runtime import RuntimeBundle

    if not release_id:
        raise ConfigurationError("候选任务缺少 candidate_release_id")
    knowledge_db = os.path.join(bundle_dir, "knowledge.db")
    manifest_path = os.path.join(bundle_dir, "manifest.json")
    with open(manifest_path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    service = backend = store = ai = None
    try:
        service, backend = open_search_service(
            db_path=knowledge_db,
            work_root=work_root,
            configs=configs,
            release_id=release_id,
            # 候选 RuntimeBundle 同样不复制控制表；激活前从控制库取得提示。
            gap_notices=_gap_notices(control_db_path),
        )
        store = SqliteKnowledgeStore(knowledge_db, create=False, read_only=True)
        ai = build_ai_service(configs, service, control_db_path) if with_ai else None
        bundle = RuntimeBundle(
            release_id=release_id,
            search=service,
            library=LibraryService(store),
            knowledge_db=knowledge_db,
            backend=backend,
            store=store,
            ai=ai,
            manifest=manifest,
        )
        bundle.self_check()
        return bundle
    except Exception:
        for resource in (ai, backend, store):
            closer = getattr(resource, "close", None)
            if closer is not None:
                closer()
        raise


def _trusted_origins_from_env() -> tuple[str, ...]:
    raw = os.environ.get("ARKTS_WIKI_TRUSTED_ORIGINS", "")
    if raw.strip():
        origins = tuple(item.strip() for item in raw.split(",") if item.strip())
        if origins:
            return origins
    return ("http://127.0.0.1:4173", "http://localhost:4173")


def _utcnow() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds")


def export_openapi(path: str, config_dir: str = "config") -> str:
    """导出 OpenAPI 描述，供前端生成客户端与类型。

    用**假后端**装配同一个 `create_app`，不依赖知识库与发布资产：契约由路由与
    pydantic 模型决定，与库里有没有数据无关。手写一份接口文档必然与代码漂移，
    而漂移的方向总是"文档说有、实现没有"。
    """
    import json
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "tests"))
    from arkts_wiki.service.http import create_app

    from tests.fakes.backends import KeywordBackend
    from tests.fakes.capabilities import fake_capabilities

    from ..service.search import SearchService

    configs = ConfigBundle(config_dir)
    service = SearchService(
        KeywordBackend(),
        configs.retrieval.data,
        capabilities=fake_capabilities(),
        governance_config=configs.governance.data,
    )
    app = create_app(
        service,
        _Unbound(),
        library=_Unbound(),
        catalog=_Unbound(),
        admin=_Unbound(),
        manual=_Unbound(),
        auth=_Unbound(),
        publication=_Unbound(),
    )
    document = app.openapi()
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return path


class _Unbound:
    """只为让路由被注册；导出契约不需要真实实现。"""

    def __getattr__(self, name):  # pragma: no cover - 导出期不会被调用
        raise AssertionError(f"OpenAPI 导出不应调用 {name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动通用检索 HTTP 服务（ADR-004 薄封装）")
    parser.add_argument("--config", default="config")
    parser.add_argument("--db", default=os.path.join("work", "knowledge.db"))
    parser.add_argument("--work", default="work")
    parser.add_argument("--release", dest="release_id", default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--trusted-origin",
        action="append",
        default=None,
        help="允许携带管理 Cookie 发起写请求的 Origin；可重复，生产环境应显式配置",
    )
    parser.add_argument("--log", default=None)
    parser.add_argument(
        "--ai",
        action="store_true",
        help="同时挂载 AI 助手路由（需要 DEEPSEEK_API_KEY）",
    )
    parser.add_argument(
        "--publication-worker",
        action="store_true",
        help="在服务进程内消费并原子激活人工任务；全局门禁解决前请保持关闭",
    )
    parser.add_argument(
        "--export-openapi",
        metavar="PATH",
        default=None,
        help="导出 OpenAPI 描述后退出，不启动服务（供前端生成类型与客户端）",
    )
    args = parser.parse_args(argv)

    configure(log_file=args.log)
    if args.export_openapi:
        print(export_openapi(args.export_openapi, args.config))
        return 0
    app = build_app(
        args.db,
        args.work,
        args.config,
        args.release_id,
        with_ai=args.ai,
        trusted_origins=(
            tuple(args.trusted_origin) if args.trusted_origin is not None else None
        ),
        run_publication_worker=args.publication_worker,
    )

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
