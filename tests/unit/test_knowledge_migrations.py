from __future__ import annotations

import os
import sqlite3

import pytest

from arkts_wiki.errors import ContractViolation
from arkts_wiki.knowledge.migrations import inspect_migration, migrate_knowledge_db
from arkts_wiki.knowledge.store import KNOWLEDGE_SCHEMA_VERSION, SqliteKnowledgeStore


def _legacy_database(path: str) -> None:
    with SqliteKnowledgeStore(path) as store:
        store.upsert(
            "documents",
            [
                {
                    "document_id": "doc-before",
                    "title": "迁移前文档",
                    "snapshot_url": "/v1/documents/doc-before",
                    "normalized_hash": "hash-before",
                    "chunk_count": 0,
                }
            ],
        )
        store.upsert(
            "index_releases",
            [{"release_id": "rel-before", "validation_passed": 0, "is_active": 0}],
        )
        store.upsert(
            "audit_events",
            [{"event_id": "evt-before", "action": "before", "result": "success"}],
        )
        store.commit()
    connection = sqlite3.connect(path)
    try:
        for table in (
            "auth_sessions",
            "publication_jobs",
            "manual_publications",
            "schema_migrations",
        ):
            connection.execute(f"DROP TABLE {table}")
        connection.execute(
            "UPDATE schema_meta SET value='knowledge-1.0.0' WHERE key='schema_version'"
        )
        connection.commit()
    finally:
        connection.close()


def test_migration_dry_run_is_read_only_and_apply_preserves_facts(tmp_path):
    db_path = str(tmp_path / "knowledge.db")
    backup_dir = str(tmp_path / "backups")
    _legacy_database(db_path)

    preview = inspect_migration(db_path)
    assert preview.required is True
    assert preview.applied is False
    assert preview.backup_path is None
    assert not os.path.exists(backup_dir)

    report = migrate_knowledge_db(db_path, backup_dir=backup_dir)
    assert report.applied is True
    assert report.before == report.after
    assert report.backup_path and os.path.isfile(report.backup_path)

    with SqliteKnowledgeStore(db_path, create=False) as store:
        assert store.fetch("SELECT value FROM schema_meta WHERE key='schema_version'")[0][0] == (
            KNOWLEDGE_SCHEMA_VERSION
        )
        assert {
            "auth_sessions",
            "publication_jobs",
            "manual_publications",
            "schema_migrations",
        } <= set(store.tables())
        assert store.count("documents") == 1

    again = migrate_knowledge_db(db_path, backup_dir=backup_dir)
    assert again.required is False
    assert again.applied is False
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1


def test_migration_rejects_unknown_source_version(tmp_path):
    db_path = str(tmp_path / "knowledge.db")
    with SqliteKnowledgeStore(db_path):
        pass
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE schema_meta SET value='knowledge-0.9.0' WHERE key='schema_version'"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ContractViolation, match="不支持从"):
        inspect_migration(db_path)
