from __future__ import annotations

from fastapi.testclient import TestClient

from arkts_wiki.config import ConfigBundle
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.admin import AdminService
from arkts_wiki.service.auth import (
    AuthService,
    KnowledgeSessionStore,
    SessionCookiePolicy,
    hash_password,
)
from arkts_wiki.service.http import create_app
from arkts_wiki.service.manual import ManualDocumentService
from arkts_wiki.service.publication import PublicationService


class _Capabilities:
    supported_channels = ("keyword",)

    def to_dict(self):
        return {"index_release_id": "rel-parent", "supported_channels": ["keyword"]}


class _NoSearch:
    capabilities = _Capabilities()


class _UnusedBuilder:
    def build(self, *args, **kwargs):  # pragma: no cover - HTTP 线程不得构建
        raise AssertionError("publish request must only enqueue")


def _login(client: TestClient) -> None:
    response = client.post(
        "/v1/auth/login",
        json={"username": "admin", "password": "correct horse battery staple"},
        headers={"origin": "http://testserver"},
    )
    assert response.status_code == 200


def test_publish_returns_202_and_keeps_candidate_out_of_online_tables(tmp_path):
    configs = ConfigBundle("config")
    db_path = str(tmp_path / "knowledge.db")
    with SqliteKnowledgeStore(db_path) as store:
        manual = ManualDocumentService(
            store,
            configs.chunking.data,
            work_root=str(tmp_path / "work"),
            spaces_config=configs.manual_spaces.data,
        )
        publication = PublicationService(
            control_db_path=db_path,
            baseline_db_path=db_path,
            work_root=str(tmp_path / "work"),
            manual_service=manual,
            builder=_UnusedBuilder(),
            require_vectors=False,
        )
        manual.configure_publication(
            publication,
            active_release=lambda: "rel-parent",
            rules_fingerprint=configs.rules_fingerprint,
        )
        auth = AuthService(
            KnowledgeSessionStore(store),
            username="admin",
            password_hash=hash_password("correct horse battery staple"),
        )
        app = create_app(
            _NoSearch(),
            manual=manual,
            admin=AdminService(store),
            auth=auth,
            publication=publication,
            cookie_policy=SessionCookiePolicy(secure=False),
            trusted_origins=("http://testserver",),
        )
        client = TestClient(app)
        _login(client)
        headers = {"origin": "http://testserver"}
        upload = client.post(
            "/v1/manual/documents",
            headers=headers,
            json={
                "space": "internal",
                "path": "guides/queued.md",
                "content": "# 排队发布\n\n批准后只创建持久任务，候选验证前不能进入在线检索。\n",
                "uploaded_by": "forged-uploader",
                "metadata": {
                    "title": "排队发布",
                    "source_kind": "manual_internal",
                    "author": "内容作者",
                    "platforms": ["openharmony"],
                    "api_levels": [18],
                    "language": "zh-CN",
                    "doc_type": "explanation",
                    "authorization": "approved",
                    "edited_at": "2026-08-11T10:00:00+08:00",
                },
            },
        )
        assert upload.status_code == 200
        manual_id = upload.json()["manual_document_id"]
        assert upload.json()["metadata"]["authorization"] == "pending"

        assert client.post(
            f"/v1/manual/documents/{manual_id}/submit",
            headers=headers,
            json={"actor": "forged-actor"},
        ).status_code == 200

        queued = client.post(
            f"/v1/manual/documents/{manual_id}/publish",
            headers=headers,
            json={
                "actor": "forged-reviewer",
                "note": "审核通过",
                "authorization_decision": "approved",
                "authorization_basis": "内部原创，允许内网检索与 AI 使用",
            },
        )
        assert queued.status_code == 202
        body = queued.json()
        assert body["status"] == "queued"
        assert body["requested_by"] == "admin"
        assert body["parent_release_id"] == "rel-parent"

        assert manual.state(manual_id) == "in_review"
        assert manual.is_searchable(manual_id) is False
        assert store.count("documents") == 0
        assert store.count("chunks") == 0
        assert store.fetch("SELECT count(*) FROM chunks_fts")[0][0] == 0

        queue = client.get("/v1/admin/review-queue")
        assert queue.status_code == 200
        assert [item["manual_document_id"] for item in queue.json()["documents"]] == [
            manual_id
        ]
        assert queue.json()["documents"][0]["retrieval_status"]["status"] == "queued"

        job = client.get(f"/v1/admin/publish-jobs/{body['job_id']}")
        assert job.status_code == 200
        assert job.json()["manual_document_id"] == manual_id

        publication.claim(body["job_id"], "worker-fencing-http")
        fenced_upload = client.post(
            "/v1/manual/documents",
            headers=headers,
            json={
                "space": "internal",
                "path": "guides/queued.md",
                "content": "# 排队发布 v2\n\n构建中不得覆盖当前修订。\n",
                "metadata": {
                    "title": "排队发布 v2",
                    "source_kind": "manual_internal",
                    "author": "内容作者",
                    "platforms": ["openharmony"],
                    "api_levels": [18],
                    "language": "zh-CN",
                    "doc_type": "explanation",
                    "authorization": "pending",
                    "edited_at": "2026-08-11T11:00:00+08:00",
                },
            },
        )
        assert fenced_upload.status_code == 409
        assert fenced_upload.json()["code"] == "publication_in_progress"
