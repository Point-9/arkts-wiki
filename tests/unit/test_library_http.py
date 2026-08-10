"""知识读取、目录与治理的 HTTP 面。

薄封装只做传输与状态码映射。这里主要锁两件事：SEA-013 的"未收录"是有效答案
而不是故障，以及治理写操作确实落到 L5 服务而不是在路由里另写一套规则。
"""

from __future__ import annotations

import json

import pytest

from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.admin import AdminService
from arkts_wiki.service.catalog import CatalogService
from arkts_wiki.service.http import create_app
from arkts_wiki.service.library import LibraryService

fastapi_testclient = pytest.importorskip("fastapi.testclient")


class _NoSearch:
    @property
    def capabilities(self):  # pragma: no cover - 本模块不触达检索路由
        raise AssertionError("本测试不应触达检索能力声明")


@pytest.fixture()
def client(tmp_path):
    with SqliteKnowledgeStore(str(tmp_path / "k.db")) as store:
        store.upsert(
            "repositories",
            [
                {
                    "repo_path": "official/docs",
                    "remote": "https://gitcode.com/a/docs.git",
                    "source_type": "git",
                    "authority_level": "A",
                }
            ],
        )
        store.upsert(
            "documents",
            [
                {
                    "document_id": "d1",
                    "revision_id": "r1",
                    "repo_path": "official/docs",
                    "file_path": "a.md",
                    "title": "线性布局",
                    "language": "zh-cn",
                    "lifecycle_state": "published",
                    "upstream_url_status": "missing",
                    "snapshot_url": "/doc/d1@r1",
                }
            ],
        )
        store.upsert(
            "chunks",
            [
                {
                    "chunk_id": "c1",
                    "document_id": "d1",
                    "chunk_index": 0,
                    "text": "Column 是纵向布局。",
                    "heading_path": json.dumps(["线性布局"]),
                    "snapshot_url": "/doc/d1@r1#c1",
                }
            ],
        )
        store.upsert(
            "symbols",
            [
                {
                    "symbol_id": "s1",
                    "repo_path": "official/docs",
                    "file_path": "a.md",
                    "name": "Column",
                    "qualified_name": "Column",
                    "kind": "annotation",
                    "api_level": 18,
                    "snapshot_url": "/sym/s1",
                }
            ],
        )
        store.commit()
        app = create_app(
            _NoSearch(),
            None,
            library=LibraryService(store),
            catalog=CatalogService(store),
            admin=AdminService(store),
        )
        yield fastapi_testclient.TestClient(app)


class TestDocumentRoutes:
    def test_document_returns_body_and_metadata(self, client):
        body = client.get("/v1/documents/d1").json()
        assert body["title"] == "线性布局"
        assert body["body"][0]["text"] == "Column 是纵向布局。"
        assert body["metadata"]["upstream_url_status"] == "missing"

    def test_body_can_be_omitted(self, client):
        assert client.get("/v1/documents/d1", params={"body": False}).json()["body"] == []

    def test_unknown_document_is_404(self, client):
        response = client.get("/v1/documents/nope")
        assert response.status_code == 404

    def test_symbol_detail_and_lookup(self, client):
        assert client.get("/v1/symbols/s1").json()["name"] == "Column"
        assert client.get("/v1/symbols", params={"name": "Column"}).json()["symbols"]

    def test_unknown_symbol_is_404(self, client):
        assert client.get("/v1/symbols/nope").status_code == 404


class TestResolveRoute:
    def test_resolved_link_returns_the_document(self, client):
        body = client.post(
            "/v1/resolve",
            json={"url": "https://gitcode.com/a/docs/blob/master/a.md?x=1#frag"},
        ).json()
        assert body["status"] == "resolved"
        assert body["document"]["document_id"] == "d1"

    def test_not_indexed_is_a_valid_answer_not_an_error(self, client):
        """「这个链接不在语料里」是有效答案；用 404 会让前端当成故障处理。"""
        response = client.post(
            "/v1/resolve", json={"url": "https://developer.huawei.com/doc/x"}
        )
        assert response.status_code == 200
        assert response.json()["status"] == "unknown_source"
        assert response.json()["document"] is None


class TestCatalogRoutes:
    def test_sources_releases_gaps_and_health_are_readable(self, client):
        assert client.get("/v1/catalog/sources").json()["sources"][0]["repo_path"] == (
            "official/docs"
        )
        assert "releases" in client.get("/v1/catalog/releases").json()
        assert "gaps" in client.get("/v1/catalog/gaps").json()
        assert client.get("/v1/catalog/health").json()["documents"] == 1


class TestAdminRoutes:
    def test_review_and_lifecycle_write_through_the_service(self, client):
        assert client.post(
            "/v1/admin/documents/d1/review",
            json={"status": "approved", "reviewer": "alice"},
        ).status_code == 200
        assert client.post(
            "/v1/admin/documents/d1/lifecycle",
            json={"state": "archived", "actor": "alice", "reason": "过期"},
        ).status_code == 200

        queue = client.get("/v1/admin/review-queue").json()["documents"]
        assert queue[0]["review_status"] == "approved"
        assert queue[0]["lifecycle_state"] == "archived"

    def test_illegal_state_is_400_not_500(self, client):
        response = client.post(
            "/v1/admin/documents/d1/lifecycle",
            json={"state": "tombstoned", "actor": "alice"},
        )
        assert response.status_code == 400

    def test_audit_trail_is_exposed(self, client):
        client.post(
            "/v1/admin/documents/d1/review",
            json={"status": "in_review", "reviewer": "bob"},
        )
        events = client.get("/v1/admin/audit/d1").json()["events"]
        assert events[-1]["actor"] == "bob"


class TestOptionalMounting:
    def test_routes_are_absent_when_services_are_not_provided(self, tmp_path):
        app = create_app(_NoSearch())
        paths = {route.path for route in app.routes}
        assert "/v1/documents/{document_id}" not in paths
        assert "/v1/catalog/sources" not in paths
