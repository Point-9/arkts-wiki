"""知识库模式的显式、可恢复迁移。

服务启动不会自动改写已有知识库。管理员先执行 dry-run，再显式 ``--apply``；
应用前使用 SQLite backup API 生成一致备份，并在提交后核对既有知识事实没有变化。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..errors import ContractViolation
from .store import KNOWLEDGE_SCHEMA_VERSION

__all__ = ["MigrationReport", "inspect_migration", "migrate_knowledge_db"]

_FROM_VERSION = "knowledge-1.0.0"
_MIGRATION_ID = "knowledge-1.0.0-to-knowledge-1.1.0"

_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS auth_sessions(
      session_id TEXT PRIMARY KEY,
      token_hash TEXT NOT NULL UNIQUE,
      principal_id TEXT NOT NULL,
      roles_json TEXT NOT NULL,
      created_at TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      last_seen_at TEXT NOT NULL,
      revoked_at TEXT,
      revoked_reason TEXT
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_auth_sessions_principal "
        "ON auth_sessions(principal_id, revoked_at)"
    ),
    "CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions(expires_at)",
    """
    CREATE TABLE IF NOT EXISTS publication_jobs(
      job_id TEXT PRIMARY KEY,
      idempotency_key TEXT NOT NULL UNIQUE,
      manual_document_id TEXT NOT NULL,
      document_id TEXT NOT NULL,
      revision_id TEXT NOT NULL,
      action TEXT NOT NULL,
      parent_release_id TEXT NOT NULL,
      candidate_release_id TEXT,
      rules_fingerprint TEXT NOT NULL,
      requested_by TEXT NOT NULL,
      status TEXT NOT NULL,
      stage TEXT NOT NULL,
      attempts INTEGER NOT NULL DEFAULT 0,
      max_attempts INTEGER NOT NULL DEFAULT 3,
      lease_owner TEXT,
      lease_expires_at TEXT,
      progress_json TEXT NOT NULL DEFAULT '{}',
      error_code TEXT,
      error_message TEXT,
      retryable INTEGER NOT NULL DEFAULT 0,
      knowledge_digest TEXT,
      index_input_digest TEXT,
      staging_path TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      started_at TEXT,
      finished_at TEXT,
      activated_at TEXT
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_publication_jobs_manual "
        "ON publication_jobs(manual_document_id, created_at)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_publication_jobs_claim "
        "ON publication_jobs(status, lease_expires_at, created_at)"
    ),
    """
    CREATE TABLE IF NOT EXISTS manual_publications(
      manual_document_id TEXT NOT NULL,
      revision_id TEXT NOT NULL,
      document_id TEXT NOT NULL,
      job_id TEXT NOT NULL UNIQUE,
      status TEXT NOT NULL,
      parent_release_id TEXT NOT NULL,
      candidate_release_id TEXT,
      approved_by TEXT NOT NULL,
      approved_at TEXT NOT NULL,
      authorization_decision TEXT NOT NULL,
      authorization_basis TEXT NOT NULL,
      activated_at TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      PRIMARY KEY(manual_document_id, revision_id)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_manual_publications_active "
        "ON manual_publications(manual_document_id, status, activated_at)"
    ),
    """
    CREATE TABLE IF NOT EXISTS schema_migrations(
      migration_id TEXT PRIMARY KEY,
      from_version TEXT NOT NULL,
      to_version TEXT NOT NULL,
      backup_path TEXT,
      applied_at TEXT NOT NULL
    )
    """,
)

_FACT_QUERIES = (
    ("documents", "SELECT document_id, normalized_hash, chunk_count FROM documents ORDER BY document_id"),
    ("chunks", "SELECT chunk_id, content_hash FROM chunks ORDER BY chunk_id"),
    ("symbols", "SELECT symbol_id, qualified_name, kind FROM symbols ORDER BY symbol_id"),
    ("relations", "SELECT relation_id, confidence FROM relations ORDER BY relation_id"),
    (
        "releases",
        (
            "SELECT release_id, knowledge_digest, validation_passed, is_active, manifest_path "
            "FROM index_releases ORDER BY release_id"
        ),
    ),
    (
        "audit",
        (
            "SELECT event_id, actor, action, object_type, object_id, result "
            "FROM audit_events ORDER BY event_id"
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class MigrationReport:
    database: str
    found_version: str | None
    target_version: str
    dry_run: bool
    required: bool
    applied: bool
    backup_path: str | None
    before: dict[str, Any]
    after: dict[str, Any] | None
    checks: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def inspect_migration(db_path: str) -> MigrationReport:
    """只读检查迁移是否需要执行，不创建文件也不取得写锁。"""
    absolute = os.path.abspath(db_path)
    if not os.path.isfile(absolute):
        raise FileNotFoundError(f"知识库不存在: {absolute}")
    connection = sqlite3.connect(f"file:{Path(absolute).as_posix()}?mode=ro", uri=True)
    try:
        version = _schema_version(connection)
        _require_supported(version)
        before = _facts(connection)
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise ContractViolation(f"迁移前完整性检查失败: {integrity}")
    finally:
        connection.close()
    return MigrationReport(
        database=absolute,
        found_version=version,
        target_version=KNOWLEDGE_SCHEMA_VERSION,
        dry_run=True,
        required=version != KNOWLEDGE_SCHEMA_VERSION,
        applied=False,
        backup_path=None,
        before=before,
        after=None,
        checks=("schema_version_supported", "integrity_ok", "facts_fingerprinted"),
    )


def migrate_knowledge_db(db_path: str, *, backup_dir: str) -> MigrationReport:
    """把 1.0.0 显式迁移到当前版本；成功前始终保留可恢复备份。"""
    preview = inspect_migration(db_path)
    if not preview.required:
        return MigrationReport(
            **{
                **preview.to_dict(),
                "dry_run": False,
                "checks": (*preview.checks, "already_current"),
            }
        )

    absolute = preview.database
    backup_root = os.path.abspath(backup_dir)
    os.makedirs(backup_root, exist_ok=True)
    size = os.path.getsize(absolute)
    free = shutil.disk_usage(backup_root).free
    required_free = max(size + 16 * 1024 * 1024, int(size * 1.10))
    if free < required_free:
        raise ContractViolation(
            f"迁移备份空间不足: 需要至少 {required_free} 字节，可用 {free} 字节"
        )

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_path = os.path.join(
        backup_root, f"{Path(absolute).stem}.before-knowledge-1.1.0.{stamp}.db"
    )
    if os.path.exists(backup_path):
        raise FileExistsError(f"备份目标已存在: {backup_path}")

    source = sqlite3.connect(absolute, timeout=60)
    backup = sqlite3.connect(backup_path)
    backup_facts: dict[str, Any]
    try:
        source.backup(backup)
        backup.commit()
        integrity = backup.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise ContractViolation(f"迁移备份完整性检查失败: {integrity}")
        backup_facts = _facts(backup)
    finally:
        backup.close()

    try:
        source.execute("BEGIN IMMEDIATE")
        if _schema_version(source) != _FROM_VERSION:
            raise ContractViolation("取得写锁后模式版本发生变化，迁移已中止")
        # dry-run、在线 backup 与取得写锁之间可能有其它写入。只有备份与即将
        # 迁移的精确事实快照一致时才继续，避免留下“能恢复但少了刚写数据”的备份。
        migration_before = _facts(source)
        if migration_before != backup_facts:
            raise ContractViolation(
                "迁移备份完成后知识事实发生变化；未修改数据库，请停止写入后重试"
            )
        for statement in _STATEMENTS:
            source.execute(statement)
        applied_at = _utcnow()
        source.execute(
            "UPDATE schema_meta SET value=? WHERE key='schema_version'",
            (KNOWLEDGE_SCHEMA_VERSION,),
        )
        source.execute(
            "INSERT OR REPLACE INTO schema_migrations"
            " (migration_id, from_version, to_version, backup_path, applied_at)"
            " VALUES (?,?,?,?,?)",
            (_MIGRATION_ID, _FROM_VERSION, KNOWLEDGE_SCHEMA_VERSION, backup_path, applied_at),
        )
        source.commit()
    except Exception:
        source.rollback()
        raise
    finally:
        source.close()

    verify = sqlite3.connect(absolute)
    try:
        after = _facts(verify)
        integrity = verify.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise ContractViolation(f"迁移后完整性检查失败: {integrity}")
        if after != migration_before:
            raise ContractViolation(
                "迁移后既有知识事实发生变化；请停止启动服务并从备份恢复"
            )
    finally:
        verify.close()

    return MigrationReport(
        database=absolute,
        found_version=preview.found_version,
        target_version=KNOWLEDGE_SCHEMA_VERSION,
        dry_run=False,
        required=True,
        applied=True,
        backup_path=backup_path,
        before=migration_before,
        after=after,
        checks=(
            "schema_version_supported",
            "pre_integrity_ok",
            "backup_integrity_ok",
            "post_integrity_ok",
            "existing_facts_unchanged",
        ),
    )


def _schema_version(connection: sqlite3.Connection) -> str | None:
    try:
        row = connection.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        raise ContractViolation("不是可迁移的 ArkTS Wiki 知识库：缺少 schema_meta") from exc
    return str(row[0]) if row else None


def _require_supported(version: str | None) -> None:
    if version not in {_FROM_VERSION, KNOWLEDGE_SCHEMA_VERSION}:
        raise ContractViolation(
            f"不支持从 {version!r} 迁移；仅支持 {_FROM_VERSION} → {KNOWLEDGE_SCHEMA_VERSION}"
        )


def _facts(connection: sqlite3.Connection) -> dict[str, Any]:
    counts = {
        table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in ("documents", "chunks", "symbols", "index_releases", "audit_events")
    }
    digest = hashlib.sha256()
    for label, query in _FACT_QUERIES:
        digest.update(label.encode("utf-8"))
        for row in connection.execute(query):
            digest.update(
                json.dumps(list(row), ensure_ascii=False, separators=(",", ":"), default=str).encode(
                    "utf-8"
                )
            )
            digest.update(b"\n")
    return {"counts": counts, "facts_sha256": digest.hexdigest()}


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()
