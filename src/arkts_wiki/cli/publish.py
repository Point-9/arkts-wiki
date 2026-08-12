"""Durable manual-document publication worker command.

Examples::

    arkts-wiki-publish --db work/knowledge.db --work work run
    arkts-wiki-publish --db work/knowledge.db run --once
    arkts-wiki-publish --db work/knowledge.db status --job publish-job-...
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

from ..analysis import default_analyzer
from ..config import ConfigBundle
from ..errors import ConfigurationError
from ..index.builder import IndexBuilder, ReleaseRegistry, release_dir
from ..index.embeddings import load_embedder
from ..index.facets import has_vector_assets
from ..knowledge.store import SqliteKnowledgeStore
from ..logging_setup import configure
from ..service.manual import ManualDocumentService
from ..service.publication import PublicationError, PublicationService
from ..service.publication_worker import PublicationWorker, default_worker_id


def _load_json(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"发布清单不可读取: {path}") from exc
    if not isinstance(value, dict):
        raise ConfigurationError(f"发布清单不是 JSON 对象: {path}")
    return value


def _active_release(db_path: str) -> str:
    with SqliteKnowledgeStore(db_path, create=False) as store:
        active = ReleaseRegistry(store).active_release()
    if not active:
        raise ConfigurationError("当前没有活动 release，无法确定候选发布的父版本")
    return active


def _active_embedder(work_root: str, release_id: str):
    directory = release_dir(work_root, release_id)
    manifest_path = os.path.join(directory, "manifest.json")
    manifest = _load_json(manifest_path)
    if not has_vector_assets(directory):
        raise ConfigurationError(
            f"活动 release {release_id} 不含完整向量资产；正式发布要求 require_vectors=True"
        )
    profile = manifest.get("embedding_profile")
    if not isinstance(profile, dict) or not profile.get("embedding_model"):
        raise ConfigurationError(
            f"活动 release {release_id} 未记录 embedding_profile，无法安全续建向量"
        )
    embedder = load_embedder(profile)
    if embedder is None:
        raise ConfigurationError(
            f"活动 release {release_id} 的嵌入模型未配置，无法安全续建向量"
        )
    return embedder


def _builder(configs: ConfigBundle, embedder) -> IndexBuilder:
    return IndexBuilder(
        configs.search_capabilities.data,
        {**configs.sources.data, "manual_spaces": configs.manual_spaces.data["spaces"]},
        rules_fingerprint=configs.rules_fingerprint,
        retrieval_profile_version=configs.retrieval.version,
        analyzer=default_analyzer(configs.config_dir),
        embedder=embedder,
    )


def _baseline_path(db_path: str, work_root: str, release_id: str) -> str:
    managed = os.path.join(release_dir(work_root, release_id), "knowledge.db")
    return os.path.abspath(managed if os.path.isfile(managed) else db_path)


def build_publication_service(
    *, db_path: str, work_root: str, config_dir: str
) -> tuple[PublicationService, SqliteKnowledgeStore]:
    """Assemble the production worker without a runtime activation callback."""

    configs = ConfigBundle(config_dir)
    active = _active_release(db_path)
    embedder = _active_embedder(work_root, active)
    store = SqliteKnowledgeStore(db_path, create=False)
    try:
        manual = ManualDocumentService(
            store,
            configs.chunking.data,
            work_root=work_root,
            spaces_config=configs.manual_spaces.data,
        )
        publication = PublicationService(
            control_db_path=db_path,
            baseline_db_path=_baseline_path(db_path, work_root, active),
            work_root=work_root,
            manual_service=manual,
            builder=_builder(configs, embedder),
            activate=None,
            require_vectors=True,
        )
    except Exception:
        store.close()
        raise
    return publication, store


def _run(args: argparse.Namespace) -> int:
    publication, store = build_publication_service(
        db_path=args.db, work_root=args.work, config_dir=args.config
    )
    stop = threading.Event()
    previous: dict[int, Any] = {}

    def request_stop(_signum, _frame) -> None:
        stop.set()

    try:
        if not publication.activation_configured:
            raise ConfigurationError(
                "独立 publish CLI 未装配 RuntimeRouter/registry 原子激活器，"
                "为避免任务停在 activation_not_configured，已拒绝领取任务；"
                "请使用服务进程的 publication worker。已有 blocked 任务可在修复外部条件后"
                "通过管理员 retry 接口重新运行全部门禁"
            )
        worker = PublicationWorker(
            publication,
            worker_id=args.worker_id,
            poll_interval=args.poll_interval,
            stop_event=stop,
        )
        if not args.once:
            for signum in (signal.SIGINT, signal.SIGTERM):
                try:
                    previous[signum] = signal.signal(signum, request_stop)
                except (AttributeError, ValueError):
                    pass
        if args.once:
            job = worker.run_once()
            print(
                json.dumps(
                    {
                        "processed": job is not None,
                        "job": job.to_dict() if job else None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                json.dumps(
                    {"worker_id": worker.worker_id, "status": "running"},
                    ensure_ascii=False,
                ),
                flush=True,
            )
            worker.run()
        return 0
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        store.close()


def _decode_job(row: sqlite3.Row) -> dict[str, Any]:
    payload = dict(row)
    raw_progress = payload.pop("progress_json", None)
    try:
        payload["progress"] = json.loads(raw_progress) if raw_progress else {}
    except (TypeError, json.JSONDecodeError):
        payload["progress"] = {}
    payload["retryable"] = bool(payload.get("retryable"))
    return payload


def _status(args: argparse.Namespace) -> int:
    path = os.path.abspath(args.db)
    if not os.path.isfile(path):
        raise ConfigurationError(f"控制数据库不存在: {path}")
    connection = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        if args.job:
            rows = connection.execute(
                "SELECT * FROM publication_jobs WHERE job_id=?", (args.job,)
            ).fetchall()
        elif args.manual_id:
            rows = connection.execute(
                "SELECT * FROM publication_jobs WHERE manual_document_id=? "
                "ORDER BY created_at DESC LIMIT ?",
                (args.manual_id, args.limit),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM publication_jobs ORDER BY created_at DESC LIMIT ?",
                (args.limit,),
            ).fetchall()
    except sqlite3.Error as exc:
        raise ConfigurationError(
            "publication_jobs 不可读取；请先运行正式数据库迁移"
        ) from exc
    finally:
        connection.close()
    jobs = [_decode_job(row) for row in rows]
    print(json.dumps({"jobs": jobs, "count": len(jobs)}, ensure_ascii=False, indent=2))
    return 0 if jobs or not args.job else 4


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="人工文档持久发布任务 worker")
    parser.add_argument("--config", default="config")
    parser.add_argument("--db", default=os.path.join("work", "knowledge.db"))
    parser.add_argument("--work", default="work")
    parser.add_argument("--log", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="串行处理持久发布任务")
    run.add_argument("--once", action="store_true", help="最多处理一个任务后退出")
    run.add_argument("--worker-id", default=default_worker_id())
    run.add_argument("--poll-interval", type=float, default=2.0)
    run.set_defaults(func=_run)

    status = sub.add_parser("status", help="查看持久发布任务状态")
    selector = status.add_mutually_exclusive_group()
    selector.add_argument("--job")
    selector.add_argument("--manual-id")
    status.add_argument("--limit", type=int, default=100)
    status.set_defaults(func=_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if getattr(args, "poll_interval", 0) < 0:
        parser.error("--poll-interval must not be negative")
    if getattr(args, "limit", 1) < 1:
        parser.error("--limit must be at least 1")
    configure(log_file=args.log)
    try:
        return int(args.func(args))
    except (ConfigurationError, PublicationError, FileNotFoundError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        print(
            json.dumps({"error": code, "message": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
