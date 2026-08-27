"""人工文档候选 release：任务持久化、隔离构建、严格校验与失败安全。"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import numpy as np
import pytest

import arkts_wiki.index.builder as builder_module
import arkts_wiki.service.contracts as search_contracts
from arkts_wiki.config import ConfigBundle
from arkts_wiki.identity import hash_parts
from arkts_wiki.index.builder import IndexBuilder
from arkts_wiki.index.embeddings import Embedder
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.manual import ManualDocumentService
from arkts_wiki.service.publication import (
    PublicationConflict,
    PublicationError,
    PublicationService,
)

BODY = """# 人工发布规范

## 候选构建

人工文档审批后先进入隔离候选知识快照，再生成关键词索引与向量资产。

## 失败安全

任一门禁失败都继续使用旧发布，不得修改活动向量矩阵。
"""


class FakeEmbedder(Embedder):
    model_id = "test/fake-embedding"
    dimension = 4

    def profile(self) -> dict:
        return {
            "embedding_model": self.model_id,
            "dimension": self.dimension,
            "normalization": "l2",
            "input_chars": 512,
        }

    def input_key(self, text: str) -> str:
        return text[:512]

    def embed(self, texts):
        # 非零且已归一化；内容变化仍通过 VectorCache 的 input_key 被区分。
        row = np.asarray([1.0, 2.0, 3.0, 4.0], dtype="float32")
        row /= np.linalg.norm(row)
        return np.repeat(row.reshape(1, -1), len(texts), axis=0)


class ExplodingBuilder:
    def build(self, db_path: str, work_root: str, *, release_id=None):
        raise OSError("temporary builder failure")


class CorruptingBuilder:
    def __init__(self, delegate) -> None:
        self._delegate = delegate

    def build(self, db_path: str, work_root: str, *, release_id=None):
        result = self._delegate.build(db_path, work_root, release_id=release_id)
        path = os.path.join(result.directory, "vectors.npy")
        matrix = np.load(path, allow_pickle=False)
        np.save(path, matrix[:-1])
        return result


@pytest.fixture(scope="module")
def config():
    return ConfigBundle("config")


@pytest.fixture()
def authoring(tmp_path, config):
    path = str(tmp_path / "knowledge.db")
    store = SqliteKnowledgeStore(path)
    manual = ManualDocumentService(
        store, config.chunking.data, work_root=str(tmp_path / "work")
    )
    draft = manual.upload(
        space="internal",
        path="guides/publication.md",
        content=BODY.encode("utf-8"),
        metadata={
            "title": "人工发布规范",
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
    try:
        yield {
            "path": path,
            "store": store,
            "manual": manual,
            "draft": draft,
            "work": str(tmp_path / "work"),
        }
    finally:
        store.close()


def _builder(config):
    sources = {
        "schema_version": 1,
        "set_id": "publication-test",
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


def _service(authoring, config, *, builder=None, activate=None, lease_seconds=900):
    return PublicationService(
        control_db_path=authoring["path"],
        baseline_db_path=authoring["path"],
        work_root=authoring["work"],
        manual_service=authoring["manual"],
        builder=builder or _builder(config),
        activate=activate,
        lease_seconds=lease_seconds,
    )


def _enqueue(service, authoring):
    return service.request_publish(
        authoring["draft"].manual_document_id,
        requested_by="reviewer",
        parent_release_id="rel-old",
        rules_fingerprint="rules-test",
        authorization_decision="approved",
        authorization_basis="内部原创，作者批准进入团队 Wiki",
    )


def test_managed_index_digest_binds_contract_and_builder_versions(
    authoring, config, monkeypatch
):
    builder = _builder(config)
    service = _service(authoring, config, builder=builder)
    baseline = service._index_input_digest(authoring["path"], "rules-test", builder)
    baseline_release = "rel-" + hash_parts(
        "managed-corpus-projection-release", baseline, length=16
    )

    original_contract = search_contracts.CONTRACT_VERSION
    monkeypatch.setattr(
        search_contracts, "CONTRACT_VERSION", original_contract + "-next"
    )
    contract_digest = service._index_input_digest(
        authoring["path"], "rules-test", builder
    )
    contract_release = "rel-" + hash_parts(
        "managed-corpus-projection-release", contract_digest, length=16
    )
    assert contract_digest != baseline
    assert contract_release != baseline_release

    monkeypatch.setattr(search_contracts, "CONTRACT_VERSION", original_contract)
    monkeypatch.setattr(
        builder_module,
        "INDEX_BUILDER_VERSION",
        builder_module.INDEX_BUILDER_VERSION + "-next",
    )
    builder_digest = service._index_input_digest(
        authoring["path"], "rules-test", builder
    )
    assert builder_digest != baseline


class TestPersistentJobs:
    def test_service_refuses_legacy_schema_instead_of_creating_tables(self, tmp_path):
        path = tmp_path / "legacy.db"
        with sqlite3.connect(path) as connection:
            connection.execute(
                "CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT)"
            )
            connection.execute(
                "INSERT INTO schema_meta(key,value) VALUES ('schema_version','knowledge-1.0.0')"
            )

        with pytest.raises(PublicationError) as caught:
            PublicationService(
                control_db_path=str(path),
                baseline_db_path=str(path),
                work_root=str(tmp_path / "work"),
                manual_service=object(),
                builder=ExplodingBuilder(),
            )

        assert caught.value.code == "schema_migration_required"
        with sqlite3.connect(path) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        assert "publication_jobs" not in tables

    def test_request_is_idempotent_and_does_not_publish_early(self, authoring, config):
        service = _service(authoring, config)
        before = authoring["store"].knowledge_digest()

        first = _enqueue(service, authoring)
        second = _enqueue(service, authoring)

        assert first.job_id == second.job_id
        assert first.status == "queued"
        assert service.list_jobs(
            manual_document_id=authoring["draft"].manual_document_id
        ) == [first]
        assert authoring["manual"].state(first.manual_document_id) == "in_review"
        assert authoring["store"].knowledge_digest() == before
        assert authoring["store"].count("documents") == 0
        rows = authoring["store"].fetch("SELECT status,job_id FROM manual_publications")
        assert rows == [("queued", first.job_id)]
        approved = authoring["store"].fetch(
            "SELECT authorization,reviewer,revision_history_json FROM manual_documents"
        )[0]
        assert approved[:2] == ("approved", "reviewer")
        history = json.loads(approved[2])
        assert history["current"]["state"] == "in_review"
        assert history["current"]["metadata"]["authorization"] == "approved"
        assert history["history"][-1]["action"] == "publish_requested"
        audit = authoring["store"].fetch(
            "SELECT action,related_run FROM audit_events "
            "WHERE action='manual_document.publish_requested'"
        )
        assert audit == [("manual_document.publish_requested", first.job_id)]

    def test_same_revision_cannot_fork_a_second_release_job(self, authoring, config):
        service = _service(authoring, config)
        _enqueue(service, authoring)

        with pytest.raises(PublicationConflict, match="另一发布任务"):
            service.request_publish(
                authoring["draft"].manual_document_id,
                requested_by="reviewer",
                parent_release_id="rel-different-parent",
                rules_fingerprint="rules-test",
                authorization_decision="approved",
                authorization_basis="内部原创",
            )

    def test_expired_lease_is_recovered_and_attempt_count_is_persistent(
        self, authoring, config
    ):
        service = _service(authoring, config, lease_seconds=30)
        queued = _enqueue(service, authoring)
        first = service.claim(queued.job_id, "worker-a")
        assert first.attempts == 1

        with sqlite3.connect(authoring["path"]) as connection:
            connection.execute(
                "UPDATE publication_jobs SET lease_expires_at=? WHERE job_id=?",
                ("2000-01-01T00:00:00+00:00", queued.job_id),
            )
        recovered = service.claim_next("worker-b")

        assert recovered is not None
        assert recovered.job_id == queued.job_id
        assert recovered.lease_owner == "worker-b"
        assert recovered.attempts == 2

    def test_baseline_can_change_only_before_a_job_is_running(self, authoring, config):
        service = _service(authoring, config)
        next_baseline = Path(authoring["work"], "next-knowledge.db")
        next_baseline.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(authoring["path"])
        destination = sqlite3.connect(next_baseline)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()

        assert service.set_baseline_db_path(str(next_baseline)) == str(
            next_baseline.resolve()
        )
        queued = _enqueue(service, authoring)
        service.claim(queued.job_id, "worker-a")

        with pytest.raises(PublicationConflict) as caught:
            service.set_baseline_db_path(authoring["path"])
        assert caught.value.code == "baseline_update_while_running"

    def test_retry_only_requeues_retryable_failure(self, authoring, config):
        service = _service(authoring, config, builder=ExplodingBuilder())
        queued = _enqueue(service, authoring)

        failed = service.run_job(queued.job_id, worker_id="worker-a")
        assert failed.status == "failed"
        assert failed.error_code == "publication_failed"
        assert failed.retryable is True

        retried = service.retry(failed.job_id, requested_by="admin")
        assert retried.status == "queued"
        assert retried.attempts == 1


class TestCandidateRelease:
    def test_verified_candidate_without_runtime_activator_is_blocked(
        self, authoring, config
    ):
        service = _service(authoring, config, activate=None)
        queued = _enqueue(service, authoring)

        blocked = service.run_job(queued.job_id, worker_id="worker-a")

        assert blocked.status == "blocked"
        assert blocked.error_code == "activation_not_configured"
        assert blocked.retryable is True
        assert authoring["manual"].state(blocked.manual_document_id) == "in_review"
        assert not os.path.exists(
            os.path.join(authoring["work"], "releases", blocked.candidate_release_id)
        )

    def test_verified_candidate_is_promoted_and_activation_callback_receives_bundle(
        self, authoring, config
    ):
        activated = []

        def activate(job, bundle_dir):
            # RuntimeRouter/registry 的真实原子交换由集成层实现。
            activated.append((job.candidate_release_id, bundle_dir))

        service = _service(authoring, config, activate=activate)
        queued = _enqueue(service, authoring)
        before = authoring["store"].knowledge_digest()

        completed = service.run_job(queued.job_id, worker_id="worker-a")

        assert completed.status == "active"
        assert completed.candidate_release_id
        assert activated == [(completed.candidate_release_id, completed.staging_path)]
        assert completed.staging_path == os.path.join(
            authoring["work"], "releases", completed.candidate_release_id
        )
        assert os.path.isdir(completed.staging_path)
        assert service._baseline_db_path == os.path.join(
            completed.staging_path, "knowledge.db"
        )
        report = service.validate_bundle(completed.staging_path, expected_job=completed)
        assert report["target_chunks"] > 0
        assert report["vectors"] == report["chunks"]
        assert report["vector_dimension"] == FakeEmbedder.dimension
        assert os.path.isdir(os.path.join(authoring["work"], "vector-cache"))

        # 作者库正文/切片不被候选构建污染；激活后只提交控制面状态。
        assert authoring["store"].knowledge_digest() == before
        assert authoring["store"].count("documents") == 0
        assert authoring["manual"].state(completed.manual_document_id) == "published"
        history = json.loads(
            authoring["store"].fetch(
                "SELECT revision_history_json FROM manual_documents"
            )[0][0]
        )
        assert history["current"]["active_revision_id"] == completed.revision_id
        assert history["current"]["active_release_id"] == completed.candidate_release_id
        assert history["history"][-1]["action"] == "active"
        audits = authoring["store"].fetch(
            "SELECT action,related_run FROM audit_events ORDER BY occurred_at"
        )
        assert audits[-1] == (
            "manual_document.publication_activated",
            completed.job_id,
        )

        with sqlite3.connect(
            os.path.join(completed.staging_path, "knowledge.db")
        ) as candidate:
            target = candidate.execute(
                "SELECT revision_id FROM documents WHERE document_id=?",
                (completed.document_id,),
            ).fetchone()
            assert target == (completed.revision_id,)
            control_tables = {
                row[0]
                for row in candidate.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert (
                not {
                    "auth_sessions",
                    "index_releases",
                    "schema_migrations",
                    "publication_jobs",
                    "manual_publications",
                }
                & control_tables
            )

        manifest = json.loads(
            Path(completed.staging_path, "manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["knowledge_db"] == "knowledge.db"
        assert manifest["build_ok"] is True
        assert manifest["quality_ok"] is True
        assert manifest["publishable"] is True
        assert set(manifest["assets"]) == {
            "knowledge.db",
            "facets.db",
            "capabilities.json",
            "vectors.npy",
            "vector_ids.json",
        }

    def test_global_gate_failure_is_blocked_without_touching_old_release(
        self, authoring, config
    ):
        authoring["store"].upsert(
            "documents",
            [
                {
                    "document_id": "doc-unregistered",
                    "revision_id": "rev-unregistered",
                    "repo_path": "unregistered/frozen",
                    "file_path": "legacy.md",
                    "title": "历史冻结文档",
                    "snapshot_url": "/doc/unregistered",
                    "normalized_hash": "legacy-hash",
                    "chunk_count": 1,
                    "lifecycle_state": "active",
                }
            ],
        )
        frozen_chunk = {
            "chunk_id": "chunk-unregistered",
            "document_id": "doc-unregistered",
            "revision_id": "rev-unregistered",
            "text": "历史冻结正文",
            "embed_text": "历史冻结正文",
            "content_hash": "legacy-chunk-hash",
            "snapshot_url": "/chunk/unregistered",
        }
        authoring["store"].upsert("chunks", [frozen_chunk])
        authoring["store"].sync_chunk_index([frozen_chunk])
        authoring["store"].commit()
        before = authoring["store"].knowledge_digest()
        activated = []
        service = _service(
            authoring,
            config,
            activate=lambda job, path: activated.append((job, path)),
        )
        queued = _enqueue(service, authoring)

        blocked = service.run_job(queued.job_id, worker_id="worker-a")

        assert blocked.status == "blocked"
        assert blocked.error_code == "global_release_gate_blocked"
        assert blocked.retryable is True
        assert blocked.candidate_release_id
        assert activated == []
        assert authoring["store"].knowledge_digest() == before
        assert authoring["store"].count("documents") == 1
        assert not os.path.exists(
            os.path.join(authoring["work"], "releases", blocked.candidate_release_id)
        )
        candidate_manifest = next(
            Path(blocked.staging_path).glob(
                f"builder-work/releases/{blocked.candidate_release_id}/manifest.json"
            )
        )
        manifest = json.loads(candidate_manifest.read_text(encoding="utf-8"))
        assert manifest["validation_passed"] is False
        assert manifest["publishable"] is False
        assert manifest["blocking_issues"]

    def test_corrupt_vector_alignment_fails_before_activation(self, authoring, config):
        activated = []
        builder = CorruptingBuilder(_builder(config))
        service = _service(
            authoring,
            config,
            builder=builder,
            activate=lambda job, path: activated.append((job, path)),
        )
        queued = _enqueue(service, authoring)

        failed = service.run_job(queued.job_id, worker_id="worker-a")

        assert failed.status == "failed"
        assert failed.error_code == "vector_alignment_failed"
        assert activated == []
        assert authoring["store"].count("documents") == 0
        if failed.candidate_release_id:
            assert not os.path.exists(
                os.path.join(authoring["work"], "releases", failed.candidate_release_id)
            )
