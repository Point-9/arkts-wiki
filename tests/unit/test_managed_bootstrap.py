"""First managed RuntimeBundle bootstrap stays isolated and fail-safe."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.index.builder import IndexBuilder
from arkts_wiki.index.embeddings import Embedder
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.manual import ManualDocumentService
from arkts_wiki.service.publication import (
    PublicationConflict,
    PublicationError,
    PublicationService,
)


class FakeEmbedder(Embedder):
    model_id = "test/bootstrap-fake"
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
        row = np.asarray([1.0, 2.0, 3.0, 4.0], dtype="float32")
        row /= np.linalg.norm(row)
        return np.repeat(row.reshape(1, -1), len(texts), axis=0)


@pytest.fixture(scope="module")
def config():
    return ConfigBundle("config")


@pytest.fixture()
def environment(tmp_path, config):
    db_path = str(tmp_path / "knowledge.db")
    work_root = str(tmp_path / "work")
    store = SqliteKnowledgeStore(db_path)
    manual = ManualDocumentService(
        store,
        config.chunking.data,
        work_root=work_root,
        spaces_config=config.manual_spaces.data,
    )

    document = {
        "document_id": "doc-bootstrap-public",
        "revision_id": "rev-bootstrap-public",
        "repo_path": "bootstrap/public",
        "file_path": "guide.md",
        "title": "Bootstrap public guide",
        "language": "zh-CN",
        "doc_type": "explanation",
        "authority_level": "B",
        "lifecycle_state": "published",
        "normalized_hash": "bootstrap-public-normalized",
        "chunk_count": 1,
        "snapshot_url": "/v1/documents/doc-bootstrap-public",
    }
    chunk = {
        "chunk_id": "chunk-bootstrap-public",
        "document_id": document["document_id"],
        "revision_id": document["revision_id"],
        "text": "managed runtime bundle bootstrap public content",
        "embed_text": "managed runtime bundle bootstrap public content",
        "content_hash": "bootstrap-public-content",
        "snapshot_url": "/v1/documents/doc-bootstrap-public#chunk-bootstrap-public",
    }
    store.upsert("documents", [document])
    store.upsert("chunks", [chunk])
    store.sync_chunk_index([chunk])

    # A real control-plane draft must remain in the authoring DB but disappear from
    # the formal public projection.
    draft = manual.upload(
        space="internal",
        path="drafts/private.md",
        content=b"# private draft\n\nnot approved",
        metadata={
            "title": "Private draft",
            "source_kind": "manual_internal",
            "author": "alice",
            "platforms": ["openharmony"],
            "api_levels": [18],
            "language": "zh-CN",
            "doc_type": "explanation",
            "authorization": "approved",
            "edited_at": "2026-08-11T12:00:00+08:00",
        },
        uploaded_by="alice",
    )
    store.upsert(
        "auth_sessions",
        [
            {
                "session_id": "session-private",
                "token_hash": "hash-private",
                "principal_id": "admin",
                "roles_json": '["admin"]',
                "created_at": "2026-08-11T12:00:00+08:00",
                "expires_at": "2026-08-11T13:00:00+08:00",
                "last_seen_at": "2026-08-11T12:00:00+08:00",
            }
        ],
    )
    store.upsert(
        "ai_sessions",
        [
            {
                "session_id": "ai-private",
                "user_id": "admin",
                "scratch_refs_json": "[]",
                "budget_used_json": "{}",
                "self_check_json": "{}",
                "created_at": "2026-08-11T12:00:00+08:00",
            }
        ],
    )
    store.commit()
    with sqlite3.connect(db_path) as future_schema:
        future_schema.executescript(
            """
            CREATE TABLE future_private_secrets(secret TEXT PRIMARY KEY);
            INSERT INTO future_private_secrets VALUES ('future-private-secret-token');
            CREATE INDEX idx_future_private_secret
              ON future_private_secrets(secret);
            CREATE VIEW future_private_view AS
              SELECT secret FROM future_private_secrets;
            CREATE TRIGGER future_private_trigger
              AFTER INSERT ON future_private_secrets
              BEGIN
                SELECT 1;
              END;
            """
        )
    digest = store.knowledge_digest()
    store.upsert(
        "index_releases",
        [
            {
                "release_id": "rel-legacy",
                "knowledge_digest": digest,
                "manifest_path": "legacy/manifest.json",
                "validation_passed": 1,
                "is_active": 1,
                "built_at": "2026-08-11T10:00:00+08:00",
            }
        ],
    )
    store.commit()

    sources = {
        "git_sources": [],
        "file_sources": [],
        "manual_spaces": [
            {
                "id": "bootstrap-public",
                "repo_path": "bootstrap/public",
                "kind": "ai_draft",
            }
        ],
    }
    builder = IndexBuilder(
        config.search_capabilities.data,
        sources,
        rules_fingerprint="rules-bootstrap",
        retrieval_profile_version=config.retrieval.version,
        embedder=FakeEmbedder(),
    )
    publication = PublicationService(
        control_db_path=db_path,
        baseline_db_path=db_path,
        work_root=work_root,
        manual_service=manual,
        builder=builder,
        require_vectors=True,
    )
    try:
        yield {
            "db": db_path,
            "work": work_root,
            "store": store,
            "manual": manual,
            "draft": draft,
            "publication": publication,
        }
    finally:
        store.close()


def _bootstrap(environment, *, activate: bool):
    return environment["publication"].bootstrap_managed(
        parent_release_id="rel-legacy",
        requested_by="admin",
        rules_fingerprint="rules-bootstrap",
        activate=activate,
    )


def test_bootstrap_build_only_promotes_without_registry_change(environment):
    before = environment["store"].fetch(
        "SELECT release_id,is_active FROM index_releases ORDER BY release_id"
    )

    result = _bootstrap(environment, activate=False)

    assert result.activated is False
    assert os.path.isdir(result.directory)
    assert environment["store"].fetch(
        "SELECT release_id,is_active FROM index_releases ORDER BY release_id"
    ) == before
    manifest = json.loads(
        Path(result.directory, "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["bootstrap_id"] == result.bootstrap_id
    assert manifest["build_operation_kind"] == "managed_bootstrap"
    assert manifest["parent_release_id"] == "rel-legacy"
    assert manifest["validation_passed"] is True
    assert manifest["quality_ok"] is True
    assert manifest["publishable"] is True


def test_promoted_bootstrap_can_be_activated_by_rerunning_same_command(environment):
    built = _bootstrap(environment, activate=False)

    activated = _bootstrap(environment, activate=True)

    assert activated.release_id == built.release_id
    assert activated.activated is True
    assert environment["store"].fetch(
        "SELECT release_id,parent_release_id,is_active FROM index_releases "
        "ORDER BY release_id"
    ) == [
        (activated.release_id, "rel-legacy", 1),
        ("rel-legacy", None, 0),
    ]


def test_bootstrap_activation_is_atomic_and_projection_is_public_only(environment):
    control_digest = environment["store"].knowledge_digest()

    result = _bootstrap(environment, activate=True)

    assert result.activated is True
    assert environment["store"].knowledge_digest() == control_digest
    assert environment["manual"].state(
        environment["draft"].manual_document_id
    ) == "draft"
    releases = environment["store"].fetch(
        "SELECT release_id,parent_release_id,is_active FROM index_releases "
        "ORDER BY release_id"
    )
    assert ("rel-legacy", None, 0) in releases
    assert (result.release_id, "rel-legacy", 1) in releases
    audit = environment["store"].fetch(
        "SELECT actor,action,object_id,related_run FROM audit_events "
        "WHERE action='release.managed_bootstrap_activated'"
    )
    assert audit == [
        ("admin", "release.managed_bootstrap_activated", result.release_id, result.bootstrap_id)
    ]

    with sqlite3.connect(Path(result.directory, "knowledge.db")) as projection:
        tables = {
            row[0]
            for row in projection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert not {
            "auth_sessions",
            "index_releases",
            "schema_migrations",
            "publication_jobs",
            "manual_publications",
            "ai_sessions",
            "audit_events",
            "future_private_secrets",
        } & tables
        assert projection.execute("SELECT COUNT(*) FROM manual_documents").fetchone() == (0,)
        assert projection.execute("SELECT COUNT(*) FROM documents").fetchone() == (1,)
        leaked_objects = {
            row[0]
            for row in projection.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'future_private_%' "
                "OR name='idx_future_private_secret'"
            )
        }
        assert leaked_objects == set()
    projection_bytes = Path(result.directory, "knowledge.db").read_bytes()
    assert b"hash-private" not in projection_bytes
    assert b"ai-private" not in projection_bytes
    assert b"not approved" not in projection_bytes
    assert b"future-private-secret-token" not in projection_bytes
    assert result.validation_report["vectors"] == 1
    assert result.validation_report["vector_dimension"] == FakeEmbedder.dimension


def test_bundle_validation_rejects_an_object_added_after_projection(environment):
    result = _bootstrap(environment, activate=False)
    knowledge_path = Path(result.directory, "knowledge.db")
    with sqlite3.connect(knowledge_path) as projection:
        projection.execute("CREATE TABLE future_secret_after_build(value TEXT)")
        projection.execute(
            "INSERT INTO future_secret_after_build VALUES ('must-never-ship')"
        )
    manifest_path = Path(result.directory, "manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload = knowledge_path.read_bytes()
    manifest["assets"]["knowledge.db"].update(
        {"size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    )
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(PublicationError) as caught:
        environment["publication"].validate_bundle(result.directory)

    assert caught.value.code == "projection_object_not_allowed"


def test_gate_failure_keeps_registry_and_old_release(environment):
    environment["store"].upsert(
        "documents",
        [
            {
                "document_id": "doc-gate-failure",
                "revision_id": "rev-gate-failure",
                "repo_path": "unregistered/source",
                "file_path": "bad.md",
                "normalized_hash": "gate-failure",
                "chunk_count": 1,
                "lifecycle_state": "published",
                "snapshot_url": "/bad",
            }
        ],
    )
    bad_chunk = {
        "chunk_id": "chunk-gate-failure",
        "document_id": "doc-gate-failure",
        "revision_id": "rev-gate-failure",
        "text": "unregistered source",
        "embed_text": "unregistered source",
        "content_hash": "gate-failure-content",
        "snapshot_url": "/bad#chunk",
    }
    environment["store"].upsert("chunks", [bad_chunk])
    environment["store"].sync_chunk_index([bad_chunk])
    environment["store"].commit()
    digest = environment["store"].knowledge_digest()
    environment["store"].upsert(
        "index_releases", [{"release_id": "rel-legacy", "knowledge_digest": digest}]
    )
    environment["store"].commit()
    before = environment["store"].fetch(
        "SELECT release_id,parent_release_id,validation_passed,is_active "
        "FROM index_releases ORDER BY release_id"
    )

    with pytest.raises(PublicationError) as caught:
        _bootstrap(environment, activate=True)

    assert caught.value.code == "global_release_gate_blocked"
    assert environment["store"].fetch(
        "SELECT release_id,parent_release_id,validation_passed,is_active "
        "FROM index_releases ORDER BY release_id"
    ) == before
    assert environment["store"].fetch(
        "SELECT release_id FROM index_releases WHERE is_active=1"
    ) == [("rel-legacy",)]


def test_registry_transaction_rolls_back_when_audit_insert_fails(environment):
    with sqlite3.connect(environment["db"]) as connection:
        connection.executescript(
            """
            CREATE TRIGGER fail_bootstrap_audit
            BEFORE INSERT ON audit_events
            WHEN NEW.action='release.managed_bootstrap_activated'
            BEGIN
              SELECT RAISE(ABORT, 'simulated audit failure');
            END;
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="simulated audit failure"):
        _bootstrap(environment, activate=True)

    rows = environment["store"].fetch(
        "SELECT release_id,is_active FROM index_releases ORDER BY release_id"
    )
    assert rows == [("rel-legacy", 1)]


def test_bootstrap_refuses_a_different_active_parent(environment):
    environment["store"].upsert(
        "index_releases",
        [
            {
                "release_id": "rel-other",
                "knowledge_digest": environment["store"].knowledge_digest(),
                "validation_passed": 1,
                "is_active": 1,
                "built_at": "2026-08-11T11:00:00+08:00",
            }
        ],
    )
    environment["store"].upsert(
        "index_releases", [{"release_id": "rel-legacy", "is_active": 0}]
    )
    environment["store"].commit()

    with pytest.raises(PublicationConflict) as caught:
        _bootstrap(environment, activate=False)

    assert caught.value.code == "parent_not_active"


def test_bootstrap_requires_the_explicit_parent_to_be_active(environment):
    environment["store"].upsert(
        "index_releases", [{"release_id": "rel-legacy", "is_active": 0}]
    )
    environment["store"].commit()

    with pytest.raises(PublicationConflict) as caught:
        _bootstrap(environment, activate=False)

    assert caught.value.code == "parent_not_active"


def test_bootstrap_requires_a_validation_passed_parent(environment):
    environment["store"].upsert(
        "index_releases", [{"release_id": "rel-legacy", "validation_passed": 0}]
    )
    environment["store"].commit()

    with pytest.raises(PublicationConflict) as caught:
        _bootstrap(environment, activate=False)

    assert caught.value.code == "parent_release_not_validated"


def test_bootstrap_requires_a_registered_parent_digest(environment):
    environment["store"].upsert(
        "index_releases", [{"release_id": "rel-legacy", "knowledge_digest": None}]
    )
    environment["store"].commit()

    with pytest.raises(PublicationConflict) as caught:
        _bootstrap(environment, activate=False)

    assert caught.value.code == "parent_digest_missing"


def test_bootstrap_refuses_parent_from_before_provenance_repair(environment):
    environment["store"].upsert(
        "index_releases",
        [{"release_id": "rel-legacy", "knowledge_digest": "digest-before-repair"}],
    )
    environment["store"].commit()
    before = environment["store"].fetch(
        "SELECT release_id,knowledge_digest,is_active FROM index_releases"
    )

    with pytest.raises(PublicationConflict) as caught:
        _bootstrap(environment, activate=False)

    assert caught.value.code == "baseline_digest_mismatch"
    assert "release build --embed" in str(caught.value)
    assert environment["store"].fetch(
        "SELECT release_id,knowledge_digest,is_active FROM index_releases"
    ) == before
    assert not Path(environment["work"], "releases", ".building").exists()
