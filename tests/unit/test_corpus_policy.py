from __future__ import annotations

import copy
import hashlib
import json
import sqlite3

import pytest

from arkts_wiki.errors import ConfigurationError, ContractViolation
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.corpus import CorpusPolicy, apply_corpus_projection

COMMIT = "1" * 40
PROFILE = {
    "schema_version": 1,
    "corpus_profile_version": "corpus-profile-1.0.0",
    "primary_documents": {
        "repo_path": "official/openharmony_gitcode/docs",
        "source_commit": COMMIT,
        "path_prefix": "zh-cn/",
    },
    "manual_documents": {
        "repo_path_prefix": "manual/",
        "lifecycle_states": ["published"],
    },
    "preserve_symbols": True,
    "release_notes": "include_under_primary_prefix",
}


def test_policy_round_trip_and_fingerprint_are_canonical():
    policy = CorpusPolicy.from_mapping(PROFILE)

    assert policy.to_dict() == PROFILE
    encoded = json.dumps(
        PROFILE, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    ).encode("ascii")
    assert policy.fingerprint == hashlib.sha256(encoded).hexdigest()

    detached = policy.to_dict()
    detached["primary_documents"]["repo_path"] = "changed"
    detached["manual_documents"]["lifecycle_states"].append("draft")
    assert policy.to_dict() == PROFILE


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("schema_version",), True),
        (("corpus_profile_version",), "corpus-profile-2.0.0"),
        (("primary_documents", "source_commit"), "A" * 40),
        (("primary_documents", "path_prefix"), "zh-cn"),
        (("primary_documents", "path_prefix"), "zh-cn//"),
        (("manual_documents", "repo_path_prefix"), "manual"),
        (("manual_documents", "lifecycle_states"), ["published", "draft"]),
        (("preserve_symbols",), False),
        (("release_notes",), "exclude"),
    ],
)
def test_policy_rejects_unsafe_values(path, value):
    payload = copy.deepcopy(PROFILE)
    target = payload
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value

    with pytest.raises(ConfigurationError):
        CorpusPolicy.from_mapping(payload)


def test_policy_rejects_missing_and_unknown_fields():
    missing = copy.deepcopy(PROFILE)
    missing.pop("release_notes")
    with pytest.raises(ConfigurationError, match="缺少"):
        CorpusPolicy.from_mapping(missing)

    unknown = copy.deepcopy(PROFILE)
    unknown["allow_other_documents"] = True
    with pytest.raises(ConfigurationError, match="未知"):
        CorpusPolicy.from_mapping(unknown)

    nested_unknown = copy.deepcopy(PROFILE)
    nested_unknown["primary_documents"]["glob"] = "**"
    with pytest.raises(ConfigurationError, match="未知"):
        CorpusPolicy.from_mapping(nested_unknown)


def test_projection_keeps_primary_published_manual_and_all_symbols(tmp_path):
    path = tmp_path / "candidate.db"
    _seed_projection_database(path)
    policy = CorpusPolicy.from_mapping(PROFILE)

    report = apply_corpus_projection(path, policy)

    assert report["before"] == {
        "documents": 8,
        "chunks": 8,
        "manual_documents": 4,
        "symbols": 2,
    }
    assert report["after"] == {
        "documents": 2,
        "chunks": 2,
        "manual_documents": 1,
        "symbols": 2,
    }
    assert report["removed"] == {
        "documents": 6,
        "chunks": 6,
        "manual_documents": 3,
        "symbols": 0,
    }
    assert report["retained_primary"] == {"documents": 1, "chunks": 1}
    assert report["retained_manual"] == {"documents": 1, "chunks": 1}
    assert report["relations_removed"] == 4
    assert report["secure_delete"] is True
    assert report["vacuumed"] is True

    with sqlite3.connect(path) as connection:
        assert _ids(connection, "documents", "document_id") == {
            "doc-primary",
            "doc-manual-good",
        }
        assert _ids(connection, "chunks", "chunk_id") == {
            "chunk-primary",
            "chunk-manual-good",
        }
        assert _ids(connection, "chunks_fts", "chunk_id") == {
            "chunk-primary",
            "chunk-manual-good",
        }
        assert _ids(connection, "document_revisions", "document_id") == {
            "doc-primary",
            "doc-manual-good",
        }
        assert _ids(connection, "sections", "document_id") == {
            "doc-primary",
            "doc-manual-good",
        }
        assert _ids(connection, "manual_documents", "manual_document_id") == {
            "manual-good"
        }
        assert _ids(connection, "symbols", "symbol_id") == {
            "sym-file-backed",
            "sym-independent",
        }
        assert _ids(connection, "symbols_fts", "symbol_id") == {
            "sym-file-backed",
            "sym-independent",
        }
        assert _ids(connection, "relations", "relation_id") == {
            "rel-file-backed",
            "rel-symbols",
        }
        assert connection.execute("SELECT count(*) FROM tombstones").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM dedup_members").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM dedup_clusters").fetchone()[0] == 0


def test_projection_rolls_back_if_symbol_fts_parent_is_inconsistent(tmp_path):
    path = tmp_path / "candidate.db"
    _seed_projection_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "DELETE FROM symbols_fts WHERE symbol_id='sym-independent'"
        )

    with pytest.raises(ContractViolation, match="symbols 与 symbols_fts"):
        apply_corpus_projection(path, CorpusPolicy.from_mapping(PROFILE))

    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM documents").fetchone()[0] == 8
        assert connection.execute("SELECT count(*) FROM chunks").fetchone()[0] == 8
        assert connection.execute("SELECT count(*) FROM chunks_fts").fetchone()[0] == 8


def _seed_projection_database(path) -> None:
    with SqliteKnowledgeStore(str(path)):
        pass

    documents = [
        (
            "doc-primary",
            "rev-primary",
            "official/openharmony_gitcode/docs",
            "zh-cn/application-dev/keep.md",
            COMMIT,
            "active",
        ),
        (
            "doc-wrong-commit",
            "rev-wrong-commit",
            "official/openharmony_gitcode/docs",
            "zh-cn/application-dev/old.md",
            "2" * 40,
            "active",
        ),
        (
            "doc-english",
            "rev-english",
            "official/openharmony_gitcode/docs",
            "en/application-dev/guide.md",
            COMMIT,
            "active",
        ),
        (
            "doc-file-backed",
            "rev-file-backed",
            "other/repository",
            "zh-cn/file-backed.md",
            COMMIT,
            "active",
        ),
        (
            "doc-manual-good",
            "rev-manual-good",
            "manual/internal",
            "guides/good.md",
            None,
            "published",
        ),
        (
            "doc-manual-state",
            "rev-manual-state",
            "manual/internal",
            "guides/state.md",
            None,
            "published",
        ),
        (
            "doc-manual-revision",
            "rev-manual-revision",
            "manual/internal",
            "guides/revision.md",
            None,
            "published",
        ),
        (
            "doc-manual-orphan",
            "rev-manual-orphan",
            "manual/internal",
            "guides/orphan.md",
            None,
            "published",
        ),
    ]
    with sqlite3.connect(path) as connection:
        connection.executemany(
            "INSERT INTO documents(document_id,revision_id,repo_path,file_path,title,"
            "source_commit,lifecycle_state,snapshot_url,normalized_hash,language,"
            "corpus_dialect,authority_level,chunk_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                (
                    document_id,
                    revision_id,
                    repo_path,
                    file_path,
                    document_id,
                    commit,
                    lifecycle,
                    f"/documents/{document_id}",
                    f"hash-{document_id}",
                    "zh-CN",
                    "arkts",
                    "A",
                )
                for document_id, revision_id, repo_path, file_path, commit, lifecycle in documents
            ),
        )
        connection.executemany(
            "INSERT INTO document_revisions(revision_id,document_id,raw_hash,"
            "normalized_hash) VALUES (?,?,?,?)",
            (
                (revision_id, document_id, f"raw-{document_id}", f"hash-{document_id}")
                for document_id, revision_id, *_ in documents
            ),
        )
        connection.executemany(
            "INSERT INTO sections(section_id,document_id,revision_id,title) "
            "VALUES (?,?,?,?)",
            (
                (f"section-{document_id[4:]}", document_id, revision_id, document_id)
                for document_id, revision_id, *_ in documents
            ),
        )
        connection.executemany(
            "INSERT INTO chunks(chunk_id,document_id,revision_id,chunk_index,text,"
            "embed_text,content_hash,snapshot_url) VALUES (?,?,?,0,?,?,?,?)",
            (
                (
                    f"chunk-{document_id[4:]}",
                    document_id,
                    revision_id,
                    document_id,
                    document_id,
                    f"chunk-hash-{document_id}",
                    f"/chunks/{document_id}",
                )
                for document_id, revision_id, *_ in documents
            ),
        )
        connection.executemany(
            "INSERT INTO chunks_fts(chunk_id,embed_text) VALUES (?,?)",
            (
                (f"chunk-{document_id[4:]}", document_id)
                for document_id, *_ in documents
            ),
        )
        connection.executemany(
            "INSERT INTO manual_documents(manual_document_id,document_id,"
            "revision_history_json) VALUES (?,?,?)",
            [
                (
                    "manual-good",
                    "doc-manual-good",
                    _history("published", "rev-manual-good"),
                ),
                (
                    "manual-state",
                    "doc-manual-state",
                    _history("draft", "rev-manual-state"),
                ),
                (
                    "manual-revision",
                    "doc-manual-revision",
                    _history("published", "rev-other"),
                ),
                (
                    "manual-missing-document",
                    "doc-does-not-exist",
                    _history("published", "rev-missing"),
                ),
            ],
        )
        connection.executemany(
            "INSERT INTO symbols(symbol_id,repo_path,file_path,name,qualified_name,"
            "signature,snapshot_url) VALUES (?,?,?,?,?,?,?)",
            [
                (
                    "sym-file-backed",
                    "other/repository",
                    "zh-cn/file-backed.md",
                    "FileBacked",
                    "FileBacked",
                    "class FileBacked",
                    "/symbols/file-backed",
                ),
                (
                    "sym-independent",
                    "sdk/interface",
                    "api/index.d.ts",
                    "Independent",
                    "Independent",
                    "class Independent",
                    "/symbols/independent",
                ),
            ],
        )
        connection.executemany(
            "INSERT INTO symbols_fts(symbol_id,name,qualified_name,signature) "
            "VALUES (?,?,?,?)",
            [
                ("sym-file-backed", "FileBacked", "FileBacked", "class FileBacked"),
                ("sym-independent", "Independent", "Independent", "class Independent"),
            ],
        )
        connection.execute(
            "INSERT INTO dedup_clusters(cluster_id,kind,primary_document_id,"
            "member_count,normalized_hash) VALUES ('cluster-old','exact',"
            "'doc-english',1,'old')"
        )
        connection.execute(
            "INSERT INTO dedup_members(cluster_id,document_id,is_primary,similarity) "
            "VALUES ('cluster-old','doc-english',1,100)"
        )
        connection.execute(
            "INSERT INTO dedup_not_merged(normalized_hash,document_id,reason) "
            "VALUES ('old','doc-english','fixture')"
        )
        connection.execute(
            "INSERT INTO tombstones(document_id,repo_path,file_path,reason) VALUES "
            "('doc-english','official/openharmony_gitcode/docs',"
            "'en/application-dev/guide.md','fixture')"
        )
        connection.executemany(
            "INSERT INTO relations(relation_id,kind,source,target) VALUES (?,?,?,?)",
            [
                ("rel-document", "ref", "doc-english", "sym-independent"),
                (
                    "rel-document-prefixed",
                    "ref",
                    "document:doc-wrong-commit",
                    "sym-independent",
                ),
                (
                    "rel-chunk",
                    "ref",
                    "sym-independent",
                    "chunk-wrong-commit",
                ),
                (
                    "rel-file-unbacked",
                    "ref",
                    "file:official/openharmony_gitcode/docs#en/application-dev/guide.md",
                    "sym-independent",
                ),
                (
                    "rel-file-backed",
                    "ref",
                    "file:other/repository#zh-cn/file-backed.md",
                    "sym-file-backed",
                ),
                (
                    "rel-symbols",
                    "ref",
                    "sym-file-backed",
                    "sym-independent",
                ),
            ],
        )


def _history(state: str, active_revision_id: str) -> str:
    return json.dumps(
        {
            "current": {
                "state": state,
                "revision_id": active_revision_id,
                "active_revision_id": active_revision_id,
            },
            "history": [],
        }
    )


def _ids(connection, table: str, column: str) -> set[str]:
    return {str(row[0]) for row in connection.execute(f"SELECT {column} FROM {table}")}
