"""HTTP 服务入口：``python -m arkts_wiki.cli.serve``。

    python -m arkts_wiki.cli.serve --db work/knowledge.db --port 8000

绑定到当前激活的发布；没有激活发布时直接失败而不是回退到「随便找一个库」——
检索结果必须能回答「这是哪个发布的结果」。
"""

from __future__ import annotations

import argparse
import os

from ..config import ConfigBundle
from ..errors import ConfigurationError
from ..logging_setup import configure
from .common import open_search_service


def build_app(
    db_path: str,
    work_root: str,
    config_dir: str,
    release_id: str | None = None,
    *,
    with_ai: bool = False,
):
    try:
        from ..service.http import create_app
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的显式提示
        raise ConfigurationError(
            "HTTP 接口需要 fastapi：pip install \"arkts-wiki[http]\""
        ) from exc

    configs = ConfigBundle(config_dir)
    service, _backend = open_search_service(
        db_path=db_path, work_root=work_root, configs=configs, release_id=release_id
    )
    from ..knowledge.store import SqliteKnowledgeStore
    from ..service.admin import AdminService
    from ..service.catalog import CatalogService
    from ..service.library import LibraryService
    from ..service.manual import ManualDocumentService

    # 读取与治理走知识库而非索引：阅读页不该受发布状态影响，
    # 否则会出现「搜得到但打不开」。
    store = SqliteKnowledgeStore(db_path, create=False)
    admin = AdminService(store)
    return create_app(
        service,
        build_ai_service(configs, service, db_path) if with_ai else None,
        library=LibraryService(store),
        catalog=CatalogService(store),
        admin=admin,
        manual=ManualDocumentService(
            store, configs.chunking.data, work_root=work_root, admin=admin
        ),
    )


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
    parser.add_argument("--log", default=None)
    parser.add_argument(
        "--ai",
        action="store_true",
        help="同时挂载 AI 助手路由（需要 DEEPSEEK_API_KEY）",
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
    app = build_app(args.db, args.work, args.config, args.release_id, with_ai=args.ai)

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
