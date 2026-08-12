"""Managed corpus projection keeps one Chinese corpus and remains rollback-safe."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.index.builder import IndexBuilder
from arkts_wiki.index.embeddings import Embedder
from arkts_wiki.index.facets import (
    CHUNK_TERMS_TABLE,
    FACETS_TABLE,
    SYMBOL_TERMS_TABLE,
)
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.manual import ManualDocumentService
from arkts_wiki.service.publication import PublicationConflict, PublicationService

TARGET_REPO = "official/openharmony_gitcode/docs"
TARGET_COMMIT = "189e0f2ddb93682c9e9d3e493007d35e35d105dd"
OTHER_COMMIT = "089e0f2ddb93682c9e9d3e493007d35e35d105aa"
OTHER_REPO = "candidate/arkui_architecture_gitcode/arkui-specs"
SYMBOL_REPO = "official/openharmony_gitcode/interface_sdk-js"

CORPUS_PROFILE: Mapping[str, Any] = {
    "schema_version": 1,
    "corpus_profile_version": "corpus-profile-1.0.0",
    "primary_documents": {
        "repo_path": TARGET_REPO,
        "source_commit": TARGET_COMMIT,
        "path_prefix": "zh-cn/",
    },
    "manual_documents": {
        "repo_path_prefix": "manual/",
        "lifecycle_states": ["published"],
    },
    "preserve_symbols": True,
    "release_notes": "include_under_primary_prefix",
}


class FakeEmbedder(Embedder):
    model_id = "test/corpus-projection-fake"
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


def _git_document(
    document_id: str,
    *,
    repo_path: str,
    file_path: str,
    source_commit: str,
    language: str = "zh-CN",
    translation_key: str | None = None,
) -> dict[str, Any]:
    revision_id = f"rev-{document_id}"
    return {
        "document_id": document_id,
        "revision_id": revision_id,
        "repo_path": repo_path,
        "file_path": file_path,
        "title": document_id,
        "language": language,
        "translation_key": translation_key,
        "doc_type": "explanation",
        "source_format": "md",
        "authority_level": "A",
        "corpus_dialect": "openharmony",
        "lifecycle_state": "published",
        "version_status": "unknown",
        "normalized_hash": f"normalized-{translation_key or document_id}",
        "chunk_count": 1,
        "snapshot_url": f"/v1/documents/{document_id}",
        "upstream_url": (
            f"https://gitcode.com/openharmony/docs/blob/{source_commit}/{file_path}"
        ),
        "upstream_url_status": "resolved",
        "source_commit": source_commit,
        "source_commit_committed_at": "2026-08-01T10:00:00+08:00",
        "fetched_at": "2026-08-05T10:00:00+08:00",
    }


def _manual_document(
    document_id: str,
    *,
    file_path: str,
    lifecycle_state: str,
    chunk_count: int,
) -> dict[str, Any]:
    return {
        "document_id": document_id,
        "revision_id": f"rev-{document_id}",
        "repo_path": "manual/internal",
        "file_path": file_path,
        "title": document_id,
        "language": "zh-CN",
        "doc_type": "explanation",
        "source_format": "md",
        "authority_level": "B",
        "corpus_dialect": "openharmony",
        "lifecycle_state": lifecycle_state,
        "version_status": "unknown",
        "normalized_hash": f"normalized-{document_id}",
        "chunk_count": chunk_count,
        "snapshot_url": f"/v1/documents/{document_id}",
        "upstream_url_status": "not_applicable",
        "edited_at": "2026-08-11T12:00:00+08:00",
    }


def _chunk(document: Mapping[str, Any]) -> dict[str, Any]:
    document_id = str(document["document_id"])
    return {
        "chunk_id": f"chunk-{document_id}",
        "document_id": document_id,
        "revision_id": document["revision_id"],
        "chunk_index": 0,
        "text": f"searchable content for {document_id}",
        "embed_text": f"searchable content for {document_id}",
        "content_hash": f"content-{document_id}",
        "language": document.get("language"),
        "authority_level": document.get("authority_level"),
        "corpus_dialect": document.get("corpus_dialect"),
        "source_format": document.get("source_format"),
        "snapshot_url": f"/v1/documents/{document_id}#chunk-{document_id}",
    }


def _manual_projection(document: Mapping[str, Any]) -> dict[str, Any]:
    state = str(document["lifecycle_state"])
    revision_id = str(document["revision_id"])
    current = {
        "revision_id": revision_id,
        "manual_revision": f"manual-{revision_id}",
        "state": state,
        "active_revision_id": revision_id if state != "draft" else None,
        "active_lifecycle_state": state if state != "draft" else None,
        "content_hash": f"content-{document['document_id']}",
    }
    return {
        "manual_document_id": f"manual-{document['document_id']}",
        "document_id": document["document_id"],
        "original_filename": Path(str(document["file_path"])).name,
        "uploaded_by": "author",
        "author": "author",
        "authorization": "approved",
        "reviewer": "reviewer",
        "internal_links_json": "[]",
        "revision_history_json": json.dumps(
            {"current": current, "history": []}, ensure_ascii=False
        ),
        "uploaded_at": "2026-08-11T11:00:00+08:00",
        "edited_at": "2026-08-11T12:00:00+08:00",
    }


def _symbol(
    symbol_id: str,
    *,
    snapshot_id: str,
    repo_path: str,
    file_path: str,
    name: str,
) -> dict[str, Any]:
    return {
        "symbol_id": symbol_id,
        "snapshot_id": snapshot_id,
        "repo_path": repo_path,
        "file_path": file_path,
        "kind": "component",
        "name": name,
        "qualified_name": name,
        "signature": f"declare class {name}",
        "description": f"{name} API symbol",
        "version_status": "unknown",
        "extraction_mode": "declaration",
        "symbol_confidence": 1.0,
        "authority_level": "A",
        "corpus_dialect": "openharmony",
        "snapshot_url": f"/v1/symbols/{symbol_id}",
        "upstream_url": f"https://gitcode.com/example/repo/blob/main/{file_path}",
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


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

    snapshots = [
        {
            "snapshot_id": "snapshot-docs",
            "source_id": "openharmony_docs",
            "repo_path": TARGET_REPO,
            "source_kind": "git",
            "source_commit": TARGET_COMMIT,
            "content_digest": "digest-docs",
            "source_commit_committed_at": "2026-08-01T10:00:00+08:00",
            "fetched_at": "2026-08-05T10:00:00+08:00",
            "authority_level": "A",
            "corpus_dialect": "openharmony",
            "remote": "https://gitcode.com/openharmony/docs",
            "created_at": "2026-08-05T10:00:00+08:00",
        },
        {
            "snapshot_id": "snapshot-other",
            "source_id": "arkui_specs_candidate",
            "repo_path": OTHER_REPO,
            "source_kind": "git",
            "source_commit": TARGET_COMMIT,
            "content_digest": "digest-other",
            "source_commit_committed_at": "2026-08-01T10:00:00+08:00",
            "fetched_at": "2026-08-05T10:00:00+08:00",
            "authority_level": "C",
            "corpus_dialect": "openharmony",
            "remote": "https://gitcode.com/arkui/arkui-specs",
            "created_at": "2026-08-05T10:00:00+08:00",
        },
        {
            "snapshot_id": "snapshot-symbols",
            "source_id": "openharmony_interface_sdk_js",
            "repo_path": SYMBOL_REPO,
            "source_kind": "git",
            "source_commit": TARGET_COMMIT,
            "content_digest": "digest-symbols",
            "source_commit_committed_at": "2026-08-01T10:00:00+08:00",
            "fetched_at": "2026-08-05T10:00:00+08:00",
            "authority_level": "A",
            "corpus_dialect": "openharmony",
            "remote": "https://gitcode.com/openharmony/interface_sdk-js",
            "created_at": "2026-08-05T10:00:00+08:00",
        },
    ]
    store.upsert("source_snapshots", snapshots)

    target = _git_document(
        "doc-target",
        repo_path=TARGET_REPO,
        file_path="zh-cn/application-dev/guide.md",
        source_commit=TARGET_COMMIT,
        translation_key="translated-guide",
    )
    english = _git_document(
        "doc-english",
        repo_path=TARGET_REPO,
        file_path="en/application-dev/guide.md",
        source_commit=TARGET_COMMIT,
        language="en",
        translation_key="translated-guide",
    )
    wrong_commit = _git_document(
        "doc-wrong-commit",
        repo_path=TARGET_REPO,
        file_path="zh-cn/application-dev/old.md",
        source_commit=OTHER_COMMIT,
    )
    wrong_repo = _git_document(
        "doc-wrong-repo",
        repo_path=OTHER_REPO,
        file_path="zh-cn/application-dev/spec.md",
        source_commit=TARGET_COMMIT,
    )
    prefix_lookalike = _git_document(
        "doc-prefix-lookalike",
        repo_path=TARGET_REPO,
        file_path="zh-cn-archive/application-dev/guide.md",
        source_commit=TARGET_COMMIT,
    )
    published_manual = _manual_document(
        "doc-manual-published",
        file_path="guides/published.md",
        lifecycle_state="published",
        chunk_count=1,
    )
    archived_manual = _manual_document(
        "doc-manual-archived",
        file_path="guides/archived.md",
        lifecycle_state="archived",
        chunk_count=0,
    )
    draft_manual = _manual_document(
        "doc-manual-draft",
        file_path="drafts/private.md",
        lifecycle_state="draft",
        chunk_count=1,
    )
    documents = [
        target,
        english,
        wrong_commit,
        wrong_repo,
        prefix_lookalike,
        published_manual,
        archived_manual,
        draft_manual,
    ]
    store.upsert("documents", documents)
    chunks = [
        _chunk(document)
        for document in documents
        if int(document["chunk_count"]) > 0
    ]
    store.upsert("chunks", chunks)
    store.sync_chunk_index(chunks)
    store.upsert(
        "manual_documents",
        [
            _manual_projection(published_manual),
            _manual_projection(archived_manual),
            _manual_projection(draft_manual),
        ],
    )
    store.upsert(
        "tombstones",
        [
            {
                "document_id": archived_manual["document_id"],
                "last_revision_id": archived_manual["revision_id"],
                "repo_path": archived_manual["repo_path"],
                "file_path": archived_manual["file_path"],
                "deleted_at": "2026-08-11T12:00:00+08:00",
                "reason": "archived",
            }
        ],
    )

    symbols = [
        _symbol(
            "sym-interface",
            snapshot_id="snapshot-symbols",
            repo_path=SYMBOL_REPO,
            file_path="api/arkui/Column.d.ts",
            name="Column",
        ),
        # This deliberately shares the natural file key with a rejected document.
        # Projection must not reuse document deletion code that cascades to symbols.
        _symbol(
            "sym-excluded-document-path",
            snapshot_id="snapshot-other",
            repo_path=OTHER_REPO,
            file_path=str(wrong_repo["file_path"]),
            name="CandidateSpecSymbol",
        ),
    ]
    store.upsert("symbols", symbols)
    store.sync_symbol_index(symbols)
    store.upsert(
        "relations",
        [
            {
                "relation_id": "rel-removed-document",
                "kind": "symbol_documented_by",
                "source": wrong_repo["document_id"],
                "target": "sym-excluded-document-path",
            },
            {
                "relation_id": "rel-removed-chunk",
                "kind": "symbol_documented_by",
                "source": f"chunk-{english['document_id']}",
                "target": "sym-interface",
            },
            {
                "relation_id": "rel-symbol-only",
                "kind": "file_uses_sdk_symbol",
                "source": "sym-excluded-document-path",
                "target": "sym-interface",
            },
        ],
    )
    store.commit()

    legacy_digest = store.knowledge_digest()
    store.upsert(
        "index_releases",
        [
            {
                "release_id": "rel-legacy",
                "knowledge_digest": legacy_digest,
                "manifest_path": "legacy/manifest.json",
                "validation_passed": 1,
                "is_active": 1,
                "built_at": "2026-08-11T10:00:00+08:00",
            }
        ],
    )
    store.commit()

    builder = IndexBuilder(
        config.search_capabilities.data,
        {
            **config.sources.data,
            "manual_spaces": config.manual_spaces.data["spaces"],
        },
        rules_fingerprint="rules-corpus-projection",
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
    parent = publication.bootstrap_managed(
        parent_release_id="rel-legacy",
        requested_by="admin",
        rules_fingerprint="rules-corpus-projection",
        activate=True,
    )
    parent_db = Path(parent.directory, "knowledge.db")
    parent_manifest = Path(parent.directory, "manifest.json")
    try:
        yield {
            "db": db_path,
            "work": work_root,
            "store": store,
            "publication": publication,
            "parent": parent,
            "parent_db": parent_db,
            "parent_manifest": parent_manifest,
            "target_id": target["document_id"],
            "published_manual_id": published_manual["document_id"],
            "archived_manual_id": archived_manual["document_id"],
            "draft_manual_id": draft_manual["document_id"],
            "excluded_document_ids": {
                english["document_id"],
                wrong_commit["document_id"],
                wrong_repo["document_id"],
                prefix_lookalike["document_id"],
                archived_manual["document_id"],
            },
            "symbol_ids": {symbol["symbol_id"] for symbol in symbols},
        }
    finally:
        store.close()


def _project(environment, *, activate: bool, candidate_refresh=None):
    return environment["publication"].project_corpus_managed(
        parent_release_id=environment["parent"].release_id,
        requested_by="admin",
        rules_fingerprint="rules-corpus-projection",
        corpus_profile=dict(CORPUS_PROFILE),
        candidate_refresh=candidate_refresh,
        activate=activate,
    )


def _registry(store: SqliteKnowledgeStore):
    return store.fetch(
        "SELECT release_id,parent_release_id,validation_passed,is_active "
        "FROM index_releases ORDER BY release_id"
    )


def test_build_only_keeps_registry_control_db_and_parent_immutable(environment):
    registry_before = _registry(environment["store"])
    control_digest_before = environment["store"].knowledge_digest()
    parent_db_hash = _sha256(environment["parent_db"])
    parent_manifest_hash = _sha256(environment["parent_manifest"])

    result = _project(environment, activate=False)

    assert result.activated is False
    assert result.parent_release_id == environment["parent"].release_id
    assert Path(result.directory).is_dir()
    assert _registry(environment["store"]) == registry_before
    assert environment["store"].knowledge_digest() == control_digest_before
    assert _sha256(environment["parent_db"]) == parent_db_hash
    assert _sha256(environment["parent_manifest"]) == parent_manifest_hash

    report = json.loads(json.dumps(result.projection_report, ensure_ascii=False))
    for table, expected in {"documents": 7, "chunks": 6, "symbols": 2}.items():
        assert report["before"][table] == expected
    for table, expected in {"documents": 2, "chunks": 2, "symbols": 2}.items():
        assert report["after"][table] == expected
    for table, expected in {"documents": 5, "chunks": 4, "symbols": 0}.items():
        assert report["removed"][table] == expected

    manifest = json.loads(
        Path(result.directory, "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["build_operation_kind"] == "corpus_projection"
    assert manifest["parent_release_id"] == environment["parent"].release_id
    assert manifest["corpus_profile"] == CORPUS_PROFILE
    assert manifest["validation_passed"] is True
    assert manifest["build_ok"] is True
    assert manifest["quality_ok"] is True
    assert manifest["publishable"] is True
    assert manifest["counts"]["vectors_embedded"] == 0
    assert manifest["counts"]["vectors_reused"] == 2


def test_projection_keeps_exact_documents_symbols_and_all_index_memberships(environment):
    result = _project(environment, activate=False)
    bundle = Path(result.directory)

    with sqlite3.connect(bundle / "knowledge.db") as candidate:
        document_rows = candidate.execute(
            "SELECT document_id,repo_path,file_path,source_commit,lifecycle_state "
            "FROM documents ORDER BY document_id"
        ).fetchall()
        document_ids = {row[0] for row in document_rows}
        assert document_ids == {
            environment["target_id"],
            environment["published_manual_id"],
        }
        non_manual = [row for row in document_rows if not row[1].startswith("manual/")]
        assert non_manual == [
            (
                environment["target_id"],
                TARGET_REPO,
                "zh-cn/application-dev/guide.md",
                TARGET_COMMIT,
                "published",
            )
        ]
        assert not document_ids & environment["excluded_document_ids"]
        assert environment["draft_manual_id"] not in document_ids
        assert candidate.execute(
            "SELECT document_id FROM manual_documents"
        ).fetchall() == [(environment["published_manual_id"],)]
        assert candidate.execute(
            "SELECT count(*) FROM tombstones WHERE document_id=?",
            (environment["archived_manual_id"],),
        ).fetchone() == (0,)

        chunk_ids = {
            row[0] for row in candidate.execute("SELECT chunk_id FROM chunks")
        }
        chunk_fts_ids = {
            row[0] for row in candidate.execute("SELECT chunk_id FROM chunks_fts")
        }
        assert chunk_ids == {
            f"chunk-{environment['target_id']}",
            f"chunk-{environment['published_manual_id']}",
        }
        assert chunk_fts_ids == chunk_ids

        symbol_ids = {
            row[0] for row in candidate.execute("SELECT symbol_id FROM symbols")
        }
        symbol_fts_ids = {
            row[0] for row in candidate.execute("SELECT symbol_id FROM symbols_fts")
        }
        assert symbol_ids == environment["symbol_ids"]
        assert symbol_fts_ids == environment["symbol_ids"]
        assert "sym-excluded-document-path" in symbol_ids

        relation_ids = {
            row[0] for row in candidate.execute("SELECT relation_id FROM relations")
        }
        assert "rel-removed-document" not in relation_ids
        assert "rel-removed-chunk" not in relation_ids
        assert "rel-symbol-only" in relation_ids
        assert candidate.execute(
            "SELECT translation_of FROM documents WHERE document_id=?",
            (environment["target_id"],),
        ).fetchone() == (None,)
        assert not candidate.execute(
            "SELECT 1 FROM dedup_members WHERE document_id NOT IN "
            "(SELECT document_id FROM documents) LIMIT 1"
        ).fetchall()

    with sqlite3.connect(bundle / "facets.db") as facets:
        facet_members = {
            (row[0], row[1])
            for row in facets.execute(
                f"SELECT result_kind,primary_id FROM {FACETS_TABLE}"
            )
        }
        term_chunks = {
            row[0] for row in facets.execute(f"SELECT chunk_id FROM {CHUNK_TERMS_TABLE}")
        }
        term_symbols = {
            row[0]
            for row in facets.execute(f"SELECT symbol_id FROM {SYMBOL_TERMS_TABLE}")
        }
    assert facet_members == {
        *{("chunk", chunk_id) for chunk_id in chunk_ids},
        *{("symbol", symbol_id) for symbol_id in environment["symbol_ids"]},
    }
    assert term_chunks == chunk_ids
    assert term_symbols == environment["symbol_ids"]

    vector_ids = json.loads(
        Path(bundle, "vector_ids.json").read_text(encoding="utf-8")
    )["ids"]
    matrix = np.load(bundle / "vectors.npy", allow_pickle=False)
    assert set(vector_ids) == chunk_ids
    assert len(vector_ids) == len(set(vector_ids)) == matrix.shape[0]
    assert matrix.shape[1] == FakeEmbedder.dimension
    assert matrix.dtype == np.float32
    assert np.isfinite(matrix).all()
    assert np.allclose(np.linalg.norm(matrix, axis=1), 1.0, rtol=1e-4, atol=1e-4)
    assert result.validation_report["chunks"] == len(chunk_ids)
    assert result.validation_report["symbols"] == len(environment["symbol_ids"])
    assert result.validation_report["vectors"] == len(chunk_ids)

    # The control database remains the authoring/evidence plane, including drafts.
    assert environment["store"].fetch(
        "SELECT 1 FROM documents WHERE document_id=?",
        (environment["draft_manual_id"],),
    ) == [(1,)]


def test_activate_is_cas_bound_and_records_parent_chain_and_audit(environment):
    built = _project(environment, activate=False)
    control_digest_before = environment["store"].knowledge_digest()

    activated = _project(environment, activate=True)

    assert activated.release_id == built.release_id
    assert activated.activated is True
    assert environment["store"].knowledge_digest() == control_digest_before
    assert environment["store"].fetch(
        "SELECT release_id FROM index_releases WHERE is_active=1"
    ) == [(activated.release_id,)]
    assert environment["store"].fetch(
        "SELECT parent_release_id,validation_passed,is_active FROM index_releases "
        "WHERE release_id=?",
        (activated.release_id,),
    ) == [(environment["parent"].release_id, 1, 1)]
    assert environment["store"].fetch(
        "SELECT is_active FROM index_releases WHERE release_id=?",
        (environment["parent"].release_id,),
    ) == [(0,)]
    assert environment["store"].fetch(
        "SELECT actor,action,object_id,related_run FROM audit_events "
        "WHERE action='release.corpus_projection_activated'"
    ) == [
        (
            "admin",
            "release.corpus_projection_activated",
            activated.release_id,
            activated.projection_id,
        )
    ]


def test_source_refresh_build_only_then_activate_reuses_immutable_bundle(environment):
    calls = 0

    def refresh(candidate_db: str, _work_root: str):
        nonlocal calls
        calls += 1
        connection = sqlite3.connect(candidate_db)
        try:
            connection.execute(
                "INSERT OR REPLACE INTO schema_meta(key,value) VALUES (?,?)",
                ("delta:refresh-fixture", f"run-{calls}"),
            )
            connection.commit()
        finally:
            connection.close()
        return {
            "refresh_version": "corpus-refresh-test",
            "included_documents": 1,
        }

    built = _project(environment, activate=False, candidate_refresh=refresh)
    activated = _project(environment, activate=True, candidate_refresh=refresh)

    assert calls == 2
    assert activated.release_id == built.release_id
    assert activated.activated is True
    manifest = json.loads(
        Path(activated.directory, "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["build_operation_kind"] == "corpus_projection"
    assert manifest["corpus_profile"] == CORPUS_PROFILE
    assert manifest["corpus_projection_report"]["source_refresh"] == {
        "refresh_version": "corpus-refresh-test",
        "included_documents": 1,
    }
    with sqlite3.connect(Path(activated.directory, "knowledge.db")) as connection:
        assert connection.execute(
            "SELECT count(*) FROM schema_meta WHERE key LIKE 'delta:%'"
        ).fetchone() == (0,)


def test_stale_parent_cas_refuses_activation_without_changing_registry(environment):
    built = _project(environment, activate=False)
    environment["store"].upsert(
        "index_releases",
        [{"release_id": environment["parent"].release_id, "is_active": 0}],
    )
    environment["store"].upsert(
        "index_releases",
        [
            {
                "release_id": "rel-raced",
                "parent_release_id": environment["parent"].release_id,
                "knowledge_digest": built.knowledge_digest,
                "manifest_path": "raced/manifest.json",
                "validation_passed": 1,
                "is_active": 1,
                "built_at": "2026-08-11T14:00:00+08:00",
            }
        ],
    )
    environment["store"].commit()
    before = _registry(environment["store"])
    parent_hash = _sha256(environment["parent_db"])

    with pytest.raises(PublicationConflict) as caught:
        _project(environment, activate=True)

    assert caught.value.code in {"parent_not_active", "active_parent_changed"}
    assert _registry(environment["store"]) == before
    assert environment["store"].fetch(
        "SELECT release_id FROM index_releases WHERE is_active=1"
    ) == [("rel-raced",)]
    assert _sha256(environment["parent_db"]) == parent_hash


def test_activation_transaction_failure_keeps_parent_active(environment):
    parent_hash = _sha256(environment["parent_db"])
    with sqlite3.connect(environment["db"]) as connection:
        connection.executescript(
            """
            CREATE TRIGGER fail_corpus_projection_audit
            BEFORE INSERT ON audit_events
            WHEN NEW.action='release.corpus_projection_activated'
            BEGIN
              SELECT RAISE(ABORT, 'simulated corpus projection audit failure');
            END;
            """
        )

    with pytest.raises(
        sqlite3.IntegrityError, match="simulated corpus projection audit failure"
    ):
        _project(environment, activate=True)

    assert environment["store"].fetch(
        "SELECT release_id FROM index_releases WHERE is_active=1"
    ) == [(environment["parent"].release_id,)]
    assert environment["store"].fetch(
        "SELECT count(*) FROM index_releases WHERE parent_release_id=?",
        (environment["parent"].release_id,),
    ) == [(0,)]
    assert _sha256(environment["parent_db"]) == parent_hash
