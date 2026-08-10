"""CLI 共用的发布绑定。

检索必须绑定到**某一个发布**：能力声明、派生 facet 与知识库三者一致才有意义。
把绑定逻辑放在一处，是为了让 ``serve`` 与 ``evaluate`` 不可能各自绑到不同的东西上。
"""

from __future__ import annotations

import json
import os
from dataclasses import replace

from ..analysis import default_analyzer
from ..config import ConfigBundle
from ..errors import ConfigurationError
from ..index.backends import SqliteSearchBackend
from ..index.builder import ReleaseRegistry, release_dir
from ..index.embeddings import load_embedder
from ..index.facets import has_vector_assets
from ..knowledge.store import SqliteKnowledgeStore
from ..service import SearchService, load_capabilities

__all__ = ["open_search_service"]


def open_search_service(
    *,
    db_path: str,
    work_root: str,
    configs: ConfigBundle,
    release_id: str | None = None,
    gap_notices: tuple[str, ...] | None = None,
    rerank: bool = True,
) -> tuple[SearchService, SqliteSearchBackend]:
    resolved = release_id or _active_release(db_path)
    directory = release_dir(work_root, resolved)
    capabilities = load_capabilities(os.path.join(directory, "capabilities.json"))
    facets = os.path.join(directory, "facets.db")
    analyzer = default_analyzer(configs.config_dir)
    embedder = (
        load_embedder(_manifest(directory).get("embedding_profile"))
        if has_vector_assets(directory)
        else None
    )
    backend = SqliteSearchBackend(
        db_path,
        release_id=resolved,
        facets_path=facets if os.path.exists(facets) else None,
        release_dir=directory,
        analyzer=analyzer,
        embedder=embedder,
    )
    if not rerank:
        # AC-SEA-05 需要一个「重排前」的同源服务做对照；关闭重排必须走能力声明，
        # 否则附录 F 会出现 rerank_enabled=true 却 rerank_score=null 的自相矛盾。
        capabilities = replace(capabilities, rerank_enabled=False)
    service = SearchService(
        backend,
        configs.retrieval.data,
        capabilities=capabilities,
        governance_config=configs.governance.data,
        gap_notices=gap_notices if gap_notices is not None else _gap_notices(db_path),
        analyzer=analyzer,
    )
    return service, backend


def _manifest(directory: str) -> dict:
    path = os.path.join(directory, "manifest.json")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _active_release(db_path: str) -> str:
    with SqliteKnowledgeStore(db_path, create=False) as store:
        active = ReleaseRegistry(store).active_release()
    if not active:
        raise ConfigurationError(
            "当前没有激活的检索发布。请先运行："
            "python -m arkts_wiki.cli.release build 然后 activate"
        )
    return active


def _gap_notices(db_path: str) -> tuple[str, ...]:
    from ..service.admin import AdminService

    with SqliteKnowledgeStore(db_path, create=False) as store:
        return AdminService(store).open_gap_notices()
