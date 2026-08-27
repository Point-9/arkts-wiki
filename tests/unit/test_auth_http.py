from __future__ import annotations

import json

from fastapi.testclient import TestClient

from arkts_wiki.config import ConfigBundle
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.auth import (
    AuthService,
    KnowledgeSessionStore,
    SessionCookiePolicy,
    hash_password,
)
from arkts_wiki.service.http import create_app
from arkts_wiki.service.manual import ManualDocumentService


class _Capabilities:
    supported_channels = ("keyword",)

    def to_dict(self):
        return {"index_release_id": "rel-test", "supported_channels": ["keyword"]}


class _NoSearch:
    capabilities = _Capabilities()


def _payload() -> dict:
    return {
        "space": "internal",
        "path": "guides/auth.md",
        "content": "# 认证文档\n\n这是一段足够长、可以进入索引的人工文档正文。\n",
        "uploaded_by": "forged-client-user",
        "metadata": {
            "title": "认证文档",
            "source_kind": "manual_internal",
            "author": "内容作者",
            "platforms": ["openharmony"],
            "api_levels": [18],
            "language": "zh-CN",
            "doc_type": "explanation",
            "authorization": "pending",
            "edited_at": "2026-08-11T09:00:00+08:00",
        },
    }


def test_http_auth_protects_manual_writes_and_ignores_client_actor(tmp_path):
    configs = ConfigBundle("config")
    with SqliteKnowledgeStore(str(tmp_path / "knowledge.db")) as store:
        auth = AuthService(
            KnowledgeSessionStore(store),
            username="admin",
            password_hash=hash_password("correct horse battery staple"),
        )
        manual = ManualDocumentService(
            store,
            configs.chunking.data,
            work_root=str(tmp_path),
            spaces_config=configs.manual_spaces.data,
        )
        app = create_app(
            _NoSearch(),
            manual=manual,
            auth=auth,
            cookie_policy=SessionCookiePolicy(secure=False),
            trusted_origins=("http://testserver",),
        )
        client = TestClient(app)

        anonymous = client.post(
            "/v1/manual/documents",
            json=_payload(),
            headers={"origin": "http://testserver"},
        )
        assert anonymous.status_code == 401
        assert anonymous.json()["code"] == "authentication_required"

        login = client.post(
            "/v1/auth/login",
            json={"username": "admin", "password": "correct horse battery staple"},
            headers={"origin": "http://testserver"},
        )
        assert login.status_code == 200
        assert login.json()["principal_id"] == "admin"
        assert "HttpOnly" in login.headers["set-cookie"]
        assert "SameSite=strict" in login.headers["set-cookie"]

        cross_site = client.post(
            "/v1/manual/documents",
            json=_payload(),
            headers={"origin": "https://evil.example"},
        )
        assert cross_site.status_code == 403

        uploaded = client.post(
            "/v1/manual/documents",
            json=_payload(),
            headers={"origin": "http://testserver"},
        )
        assert uploaded.status_code == 200
        manual_id = uploaded.json()["manual_document_id"]
        row = store.fetch(
            "SELECT uploaded_by,revision_history_json FROM manual_documents "
            "WHERE manual_document_id=?",
            (manual_id,),
        )[0]
        assert row[0] == "admin"
        assert json.loads(row[1])["history"][0]["actor"] == "admin"

        submitted = client.post(
            f"/v1/manual/documents/{manual_id}/submit",
            json={"actor": "forged-reviewer"},
            headers={"origin": "http://testserver"},
        )
        assert submitted.status_code == 200
        assert manual.history(manual_id)[-1]["actor"] == "admin"

        session = client.get("/v1/auth/session")
        assert session.status_code == 200
        assert set(session.json()["roles"]) == {
            "admin",
            "editor",
            "release_manager",
            "reviewer",
        }

        logout = client.post(
            "/v1/auth/logout", headers={"origin": "http://testserver"}
        )
        assert logout.status_code == 200
        assert client.get("/v1/auth/session").status_code == 401
