"""人工文档生命周期必须与知识快照和全部检索资产成套发布。"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.index.builder import IndexBuilder
from arkts_wiki.index.embeddings import Embedder
from arkts_wiki.index.facets import CHUNK_TERMS_TABLE, FACETS_TABLE
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.manual import ManualDocumentService
from arkts_wiki.service.publication import PublicationConflict, PublicationService

BODY = """# 生命周期发布规范

## 候选隔离

撤回、废弃和归档必须在隔离候选中删除正文切片以及全部检索成员。

## 可恢复

恢复操作重新物化同一人工修订，并在完整验证后原子切换。
"""


class FakeEmbedder(Embedder):
    model_id = "test/lifecycle-embedding"
    dimension = 4

    def profile(self) -> dict[str, Any]:
        return {
            "embedding_model": self.model_id,
            "dimension": self.dimension,
            "normalization": "l2",
            "input_chars": 512,
        }

    def input_key(self, text: str) -> str:
        return text[:512]

    def embed(self, texts):
        row = np.asarray([1.0, 2.0, 3.0, 4.0], dtype="float32")
        row /= np.linalg.norm(row)
        return np.repeat(row.reshape(1, -1), len(texts), axis=0)


@pytest.fixture(scope="module")
def config():
    return ConfigBundle("config")


def _builder(config: ConfigBundle) -> IndexBuilder:
    sources = {
        "schema_version": 1,
        "set_id": "publication-lifecycle-test",
        "git_sources": [],
        "file_sources": [],
        "manual_spaces": [
            {
                "id": "internal",
                "repo_path": "manual/internal",
                "kind": "manual_internal",
            }
        ],
    }
    return IndexBuilder(
        config.search_capabilities.data,
        sources,
        rules_fingerprint=config.rules_fingerprint,
        retrieval_profile_version=config.retrieval.version,
        embedder=FakeEmbedder(),
    )


def _current(store: SqliteKnowledgeStore) -> dict[str, Any]:
    raw = store.fetch("SELECT revision_history_json FROM manual_documents")[0][0]
    return dict(json.loads(raw)["current"])


def _bundle_snapshot(bundle_dir: str, document_id: str) -> dict[str, Any]:
    knowledge_path = os.path.join(bundle_dir, "knowledge.db")
    with sqlite3.connect(knowledge_path) as connection:
        document = connection.execute(
            "SELECT revision_id,lifecycle_state,chunk_count FROM documents "
            "WHERE document_id=?",
            (document_id,),
        ).fetchone()
        revision_count = connection.execute(
            "SELECT COUNT(*) FROM document_revisions WHERE document_id=?",
            (document_id,),
        ).fetchone()[0]
        chunks = {
            row[0]
            for row in connection.execute(
                "SELECT chunk_id FROM chunks WHERE document_id=?", (document_id,)
            )
        }
        sections = connection.execute(
            "SELECT COUNT(*) FROM sections WHERE document_id=?", (document_id,)
        ).fetchone()[0]
        base_fts = {
            row[0] for row in connection.execute("SELECT chunk_id FROM chunks_fts")
        }

    facets_path = os.path.join(bundle_dir, "facets.db")
    with sqlite3.connect(facets_path) as facets:
        facet_chunks = {
            row[0]
            for row in facets.execute(
                f"SELECT primary_id FROM {FACETS_TABLE} WHERE result_kind='chunk'"
            )
        }
        term_chunks = {
            row[0]
            for row in facets.execute(f"SELECT chunk_id FROM {CHUNK_TERMS_TABLE}")
        }

    vector_payload = json.loads(
        Path(bundle_dir, "vector_ids.json").read_text(encoding="utf-8")
    )
    vector_ids = set(vector_payload.get("ids") or [])
    vectors = np.load(Path(bundle_dir, "vectors.npy"), allow_pickle=False)
    return {
        "document": document,
        "revision_count": revision_count,
        "chunks": chunks,
        "sections": sections,
        "base_fts": base_fts,
        "facet_chunks": facet_chunks,
        "term_chunks": term_chunks,
        "vector_ids": vector_ids,
        "vector_rows": int(vectors.shape[0]),
    }


@pytest.fixture()
def published(tmp_path, config):
    db_path = str(tmp_path / "knowledge.db")
    work_root = str(tmp_path / "work")
    store = SqliteKnowledgeStore(db_path)
    manual = ManualDocumentService(store, config.chunking.data, work_root=work_root)
    draft = manual.upload(
        space="internal",
        path="guides/lifecycle.md",
        content=BODY.encode("utf-8"),
        metadata={
            "title": "生命周期发布规范",
            "source_kind": "manual_internal",
            "author": "alice",
            "platforms": ["openharmony"],
            "api_levels": [18],
            "language": "zh-CN",
            "doc_type": "explanation",
            "authorization": "approved",
            "edited_at": "2026-08-11T09:00:00+08:00",
        },
        uploaded_by="alice",
    )
    manual.submit_for_review(draft.manual_document_id, actor="alice")

    activations: list[tuple[Any, str, dict[str, Any]]] = []

    def activate(job, bundle_dir: str) -> None:
        activations.append(
            (job, bundle_dir, _bundle_snapshot(bundle_dir, draft.document_id))
        )

    service = PublicationService(
        control_db_path=db_path,
        baseline_db_path=db_path,
        work_root=work_root,
        manual_service=manual,
        builder=_builder(config),
        activate=activate,
    )
    queued = service.request_publish(
        draft.manual_document_id,
        requested_by="reviewer",
        parent_release_id="rel-old",
        rules_fingerprint="rules-lifecycle",
        authorization_decision="approved",
        authorization_basis="内部原创，允许进入团队 Wiki",
    )
    initial = service.run_job(queued.job_id, worker_id="worker-publish")
    assert initial.status == "active"
    assert _current(store)["state"] == "published"
    initial_snapshot = activations[-1][2]
    assert initial_snapshot["chunks"]
    activations.clear()

    try:
        yield {
            "store": store,
            "manual": manual,
            "draft": draft,
            "service": service,
            "initial": initial,
            "initial_snapshot": initial_snapshot,
            "activations": activations,
        }
    finally:
        store.close()


def _request_lifecycle(published, action: str, *, note: str = "管理员操作"):
    return published["service"].request_lifecycle(
        published["draft"].manual_document_id,
        action=action,
        requested_by="admin",
        parent_release_id=_current(published["store"])["active_release_id"],
        rules_fingerprint="rules-lifecycle",
        note=note,
    )


@pytest.mark.parametrize(
    ("action", "terminal_state"),
    [
        ("withdraw", "withdrawn"),
        ("deprecate", "deprecated"),
        ("archive", "archived"),
    ],
)
def test_retirement_builds_complete_removal_candidate_and_updates_control_state(
    published, action: str, terminal_state: str
):
    store = published["store"]
    service = published["service"]
    original_chunks = published["initial_snapshot"]["chunks"]
    authoring_digest = store.knowledge_digest()

    queued = _request_lifecycle(published, action)

    # 排队和候选构建都不能把正文先写回作者/控制库，也不能提前改变在线状态。
    assert queued.action == action
    assert queued.status == "queued"
    assert _current(store)["state"] == "published"
    assert store.knowledge_digest() == authoring_digest
    assert store.count("documents") == 0
    assert store.count("sections") == 0
    assert store.count("chunks") == 0

    completed = service.run_job(queued.job_id, worker_id=f"worker-{action}")

    assert completed.status == "active", (
        completed.error_code,
        completed.error_message,
        completed.progress,
    )
    assert completed.action == action
    assert len(published["activations"]) == 1
    candidate = published["activations"][0][2]
    assert candidate["document"] == (
        completed.revision_id,
        terminal_state,
        0,
    )
    assert candidate["revision_count"] >= 1
    assert candidate["chunks"] == set()
    assert candidate["sections"] == 0
    assert original_chunks.isdisjoint(candidate["base_fts"])
    assert original_chunks.isdisjoint(candidate["facet_chunks"])
    assert original_chunks.isdisjoint(candidate["term_chunks"])
    assert original_chunks.isdisjoint(candidate["vector_ids"])
    assert candidate["vector_rows"] == len(candidate["vector_ids"])

    current = _current(store)
    assert current["state"] == terminal_state
    assert current["active_release_id"] == completed.candidate_release_id
    history = json.loads(
        store.fetch("SELECT revision_history_json FROM manual_documents")[0][0]
    )["history"]
    assert history[-2]["action"] == f"{action}_requested"
    assert history[-1]["action"] == f"{action}_active"
    audits = {
        row[0]
        for row in store.fetch(
            "SELECT action FROM audit_events WHERE related_run=?", (completed.job_id,)
        )
    }
    assert audits == {
        f"manual_document.{action}_requested",
        f"manual_document.{action}_activated",
    }
    assert store.knowledge_digest() == authoring_digest
    assert store.count("documents") == 0
    assert store.count("sections") == 0
    assert store.count("chunks") == 0


def test_restore_rematerializes_revision_and_all_retrieval_memberships(published):
    service = published["service"]
    store = published["store"]
    expected_chunks = published["initial_snapshot"]["chunks"]

    retired_job = _request_lifecycle(published, "withdraw", note="内容暂时撤回")
    retired = service.run_job(retired_job.job_id, worker_id="worker-withdraw")
    assert retired.status == "active", (
        retired.error_code,
        retired.error_message,
        retired.progress,
    )
    assert _current(store)["state"] == "withdrawn"
    published["activations"].clear()
    authoring_digest = store.knowledge_digest()

    restore_job = _request_lifecycle(published, "restore", note="问题已处理")
    assert restore_job.action == "restore"
    assert _current(store)["state"] == "withdrawn"
    restored = service.run_job(restore_job.job_id, worker_id="worker-restore")

    assert restored.status == "active", (
        restored.error_code,
        restored.error_message,
        restored.progress,
    )
    candidate = published["activations"][0][2]
    assert candidate["document"] == (
        restored.revision_id,
        "published",
        len(expected_chunks),
    )
    assert candidate["chunks"] == expected_chunks
    assert candidate["sections"] > 0
    assert expected_chunks.issubset(candidate["base_fts"])
    assert expected_chunks.issubset(candidate["facet_chunks"])
    assert expected_chunks.issubset(candidate["term_chunks"])
    assert expected_chunks.issubset(candidate["vector_ids"])
    assert candidate["vector_rows"] == len(candidate["vector_ids"])

    current = _current(store)
    assert current["state"] == "published"
    assert current["active_revision_id"] == restored.revision_id
    assert current["active_release_id"] == restored.candidate_release_id
    assert store.knowledge_digest() == authoring_digest
    assert store.count("documents") == 0
    assert store.count("sections") == 0
    assert store.count("chunks") == 0


def test_lifecycle_request_is_idempotent_and_conflicting_action_is_rejected(published):
    first = _request_lifecycle(published, "withdraw", note="首次请求")
    second = _request_lifecycle(published, "withdraw", note="首次请求")

    assert second == first
    assert first.status == "queued"

    with pytest.raises(PublicationConflict) as caught:
        _request_lifecycle(published, "archive", note="冲突请求")
    assert caught.value.code == "lifecycle_already_queued"


def test_lifecycle_rejects_unknown_action_and_invalid_state(published):
    with pytest.raises(PublicationConflict) as unknown:
        _request_lifecycle(published, "erase")
    assert unknown.value.code == "invalid_lifecycle_action"

    with pytest.raises(PublicationConflict) as invalid:
        _request_lifecycle(published, "restore")
    assert invalid.value.code == "invalid_manual_transition"


def test_managed_manual_service_enqueues_without_mutating_authoring_store(published):
    store = published["store"]
    manual = published["manual"]
    service = published["service"]
    current = _current(store)
    before_digest = store.knowledge_digest()
    manual.configure_publication(
        service,
        active_release=lambda: current["active_release_id"],
        rules_fingerprint="rules-lifecycle",
    )

    queued = manual.withdraw(
        published["draft"].manual_document_id,
        actor="admin",
        note="managed removal",
    )

    assert queued.action == "withdraw"
    assert queued.status == "queued"
    assert _current(store)["state"] == "published"
    assert manual.is_searchable(published["draft"].manual_document_id) is True
    retrieval = manual.detail(published["draft"].manual_document_id)["retrieval_status"]
    assert retrieval["status"] == "queued"
    assert retrieval["active_release_id"] == current["active_release_id"]
    assert retrieval["searchable"] is True
    assert store.knowledge_digest() == before_digest
    assert store.count("documents") == 0
    assert store.count("chunks") == 0


def test_new_draft_preserves_previous_active_membership(published):
    store = published["store"]
    manual = published["manual"]
    before = _current(store)
    manual.configure_publication(
        published["service"],
        active_release=lambda: before["active_release_id"],
        rules_fingerprint="rules-lifecycle",
    )

    revised = manual.upload(
        space="internal",
        path="guides/lifecycle.md",
        content=BODY.replace("原子切换", "验证后原子切换").encode("utf-8"),
        metadata=dict(before["metadata"]),
        uploaded_by="alice",
    )

    after = _current(store)
    assert revised.revision_id != before["revision_id"]
    assert after["state"] == "draft"
    assert after["active_revision_id"] == before["revision_id"]
    assert after["active_release_id"] == before["active_release_id"]
    assert after["active_lifecycle_state"] == "published"
    assert manual.is_searchable(revised.manual_document_id) is True
    detail = manual.detail(revised.manual_document_id)
    assert detail["revision_id"] == revised.revision_id
    assert detail["active_revision_id"] == before["revision_id"]
    assert detail["active_release_id"] == before["active_release_id"]
