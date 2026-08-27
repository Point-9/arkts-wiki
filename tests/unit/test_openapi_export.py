"""对外 HTTP 契约的导出物必须与代码一致。

``schemas/openapi.json`` 是前端生成类型与客户端的依据。它一旦落后于路由定义，
前端会按一份不存在的接口开发，而这种错误要到联调时才暴露。
"""

from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("fastapi")

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
EXPORTED = os.path.join(REPO_ROOT, "schemas", "openapi.json")


@pytest.fixture(scope="module")
def current(tmp_path_factory) -> dict:
    from arkts_wiki.cli.serve import export_openapi

    path = str(tmp_path_factory.mktemp("openapi") / "openapi.json")
    export_openapi(path, os.path.join(REPO_ROOT, "config"))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture(scope="module")
def committed() -> dict:
    with open(EXPORTED, encoding="utf-8") as handle:
        return json.load(handle)


def test_exported_contract_is_up_to_date(current, committed):
    assert current == committed, (
        "schemas/openapi.json 已过期；重新导出："
        "python -m arkts_wiki.cli.serve --export-openapi schemas/openapi.json"
    )


def test_every_mounted_surface_is_present(committed):
    """漏掉任何一组路由，对应页面就没有可依据的契约。"""
    paths = set(committed["paths"])
    for required in (
        "/v1/search",
        "/v1/capabilities",
        "/v1/ai/ask",
        "/v1/ai/drafts",
        "/v1/documents/{document_id}",
        "/v1/documents/{document_id}/resolve-links",
        "/v1/symbols/{symbol_id}",
        "/v1/resolve",
        "/v1/catalog/sources",
        "/v1/admin/review-queue",
        "/v1/manual/documents",
    ):
        assert required in paths, required


def test_management_contract_declares_cookie_auth_and_stable_errors(committed):
    scheme = committed["components"]["securitySchemes"]["SessionCookie"]
    assert scheme == {
        "type": "apiKey",
        "description": "本地管理员登录后由服务端设置的 HttpOnly 会话 Cookie",
        "in": "cookie",
        "name": "arkts_wiki_session",
    }
    protected = committed["paths"]["/v1/manual/documents"]["post"]
    assert protected["security"] == [{"SessionCookie": []}]
    assert {"401", "403"}.issubset(protected["responses"])
    action = committed["paths"][
        "/v1/manual/documents/{manual_document_id}/{action}"
    ]["post"]
    assert {"202", "401", "403", "409"}.issubset(action["responses"])
    assert "security" not in committed["paths"]["/v1/search"]["post"]
