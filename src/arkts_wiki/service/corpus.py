"""Versioned document projection policy for managed RuntimeBundles.

The projection operates on an isolated candidate ``knowledge.db``.  It keeps one
explicitly pinned primary document tree plus the currently published manual
supplement, while treating the symbol graph as an independent public asset.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import ConfigurationError, ContractViolation
from ..knowledge.reconcile import reconcile_store

__all__ = [
    "CORPUS_PROFILE_VERSION",
    "CorpusPolicy",
    "CorpusProjectionReport",
    "ManualDocumentsPolicy",
    "PrimaryDocumentsPolicy",
    "apply_corpus_projection",
]


CORPUS_PROFILE_VERSION = "corpus-profile-1.0.0"
_SCHEMA_VERSION = 1
_PRIMARY_PATH_PREFIX = "zh-cn/"
_MANUAL_REPO_PATH_PREFIX = "manual/"
_MANUAL_LIFECYCLE_STATES = ("published",)
_RELEASE_NOTES_POLICY = "include_under_primary_prefix"
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")

_ROOT_KEYS = frozenset(
    {
        "schema_version",
        "corpus_profile_version",
        "primary_documents",
        "manual_documents",
        "preserve_symbols",
        "release_notes",
    }
)
_PRIMARY_KEYS = frozenset({"repo_path", "source_commit", "path_prefix"})
_MANUAL_KEYS = frozenset({"repo_path_prefix", "lifecycle_states"})
_REQUIRED_TABLES = frozenset(
    {
        "documents",
        "document_revisions",
        "sections",
        "chunks",
        "chunks_fts",
        "symbols",
        "symbols_fts",
        "relations",
        "dedup_clusters",
        "dedup_members",
        "dedup_not_merged",
        "tombstones",
        "manual_documents",
    }
)


@dataclass(frozen=True, slots=True)
class PrimaryDocumentsPolicy:
    repo_path: str
    source_commit: str
    path_prefix: str

    def to_dict(self) -> dict[str, str]:
        return {
            "repo_path": self.repo_path,
            "source_commit": self.source_commit,
            "path_prefix": self.path_prefix,
        }


@dataclass(frozen=True, slots=True)
class ManualDocumentsPolicy:
    repo_path_prefix: str
    lifecycle_states: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_path_prefix": self.repo_path_prefix,
            "lifecycle_states": list(self.lifecycle_states),
        }


@dataclass(frozen=True, slots=True)
class CorpusPolicy:
    schema_version: int
    corpus_profile_version: str
    primary_documents: PrimaryDocumentsPolicy
    manual_documents: ManualDocumentsPolicy
    preserve_symbols: bool
    release_notes: str

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> CorpusPolicy:
        if not isinstance(payload, Mapping):
            raise ConfigurationError("corpus profile 必须是 JSON 对象")
        _require_exact_keys(payload, _ROOT_KEYS, "corpus profile")

        schema_version = payload["schema_version"]
        if type(schema_version) is not int or schema_version != _SCHEMA_VERSION:
            raise ConfigurationError(
                f"corpus profile schema_version 必须为 {_SCHEMA_VERSION}"
            )
        profile_version = payload["corpus_profile_version"]
        if profile_version != CORPUS_PROFILE_VERSION:
            raise ConfigurationError(
                "corpus_profile_version 必须为 " f"{CORPUS_PROFILE_VERSION}"
            )

        primary = _require_mapping(payload["primary_documents"], "primary_documents")
        _require_exact_keys(primary, _PRIMARY_KEYS, "primary_documents")
        repo_path = _require_string(primary["repo_path"], "primary_documents.repo_path")
        if not _is_normalized_repo_path(repo_path):
            raise ConfigurationError(
                "primary_documents.repo_path 必须是严格规范化的相对 POSIX 路径"
            )
        source_commit = _require_string(
            primary["source_commit"], "primary_documents.source_commit"
        )
        if _COMMIT_RE.fullmatch(source_commit) is None:
            raise ConfigurationError(
                "primary_documents.source_commit 必须是 40 位小写十六进制 commit"
            )
        path_prefix = _require_string(
            primary["path_prefix"], "primary_documents.path_prefix"
        )
        if path_prefix != _PRIMARY_PATH_PREFIX or not _is_normalized_prefix(path_prefix):
            raise ConfigurationError(
                f"primary_documents.path_prefix 必须严格为 {_PRIMARY_PATH_PREFIX!r}"
            )

        manual = _require_mapping(payload["manual_documents"], "manual_documents")
        _require_exact_keys(manual, _MANUAL_KEYS, "manual_documents")
        manual_prefix = _require_string(
            manual["repo_path_prefix"], "manual_documents.repo_path_prefix"
        )
        if (
            manual_prefix != _MANUAL_REPO_PATH_PREFIX
            or not _is_normalized_prefix(manual_prefix)
        ):
            raise ConfigurationError(
                "manual_documents.repo_path_prefix 必须严格为 'manual/'"
            )
        lifecycle_states = manual["lifecycle_states"]
        if (
            not isinstance(lifecycle_states, list)
            or any(not isinstance(item, str) for item in lifecycle_states)
            or tuple(lifecycle_states) != _MANUAL_LIFECYCLE_STATES
        ):
            raise ConfigurationError(
                "manual_documents.lifecycle_states 必须严格为 ['published']"
            )

        if payload["preserve_symbols"] is not True:
            raise ConfigurationError("preserve_symbols 必须严格为 true")
        if payload["release_notes"] != _RELEASE_NOTES_POLICY:
            raise ConfigurationError(
                "release_notes 必须严格为 'include_under_primary_prefix'"
            )

        return cls(
            schema_version=schema_version,
            corpus_profile_version=profile_version,
            primary_documents=PrimaryDocumentsPolicy(
                repo_path=repo_path,
                source_commit=source_commit,
                path_prefix=path_prefix,
            ),
            manual_documents=ManualDocumentsPolicy(
                repo_path_prefix=manual_prefix,
                lifecycle_states=tuple(lifecycle_states),
            ),
            preserve_symbols=True,
            release_notes=_RELEASE_NOTES_POLICY,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "corpus_profile_version": self.corpus_profile_version,
            "primary_documents": self.primary_documents.to_dict(),
            "manual_documents": self.manual_documents.to_dict(),
            "preserve_symbols": self.preserve_symbols,
            "release_notes": self.release_notes,
        }

    @property
    def fingerprint(self) -> str:
        encoded = json.dumps(
            self.to_dict(),
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class CorpusProjectionReport(Mapping[str, Any]):
    policy_fingerprint: str
    before: Mapping[str, int]
    after: Mapping[str, int]
    removed: Mapping[str, int]
    retained_primary: Mapping[str, int]
    retained_manual: Mapping[str, int]
    relations_removed: int
    reconcile: Mapping[str, Any]
    secure_delete: bool
    vacuumed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_fingerprint": self.policy_fingerprint,
            "before": dict(self.before),
            "after": dict(self.after),
            "removed": dict(self.removed),
            "retained_primary": dict(self.retained_primary),
            "retained_manual": dict(self.retained_manual),
            "relations_removed": self.relations_removed,
            "reconcile": dict(self.reconcile),
            "secure_delete": self.secure_delete,
            "vacuumed": self.vacuumed,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())


def apply_corpus_projection(
    db_path: str | os.PathLike[str], policy: CorpusPolicy
) -> CorpusProjectionReport:
    """Project an isolated candidate database according to ``policy``.

    Logical mutation, reconciliation, and all pre-commit invariants share one
    ``BEGIN IMMEDIATE`` transaction.  ``VACUUM`` necessarily runs after commit;
    callers must discard the isolated candidate if it fails.
    """

    if not isinstance(policy, CorpusPolicy):
        raise TypeError("policy 必须是 CorpusPolicy")
    absolute = os.path.abspath(os.fspath(db_path))
    if not os.path.isfile(absolute):
        raise FileNotFoundError(f"候选知识库不存在: {absolute}")

    connection = sqlite3.connect(absolute, timeout=60)
    symbols_before: Counter[str]
    symbols_fts_before: Counter[str]
    report_values: dict[str, Any]
    try:
        connection.execute("PRAGMA busy_timeout=60000")
        _require_projection_tables(connection)
        connection.execute("PRAGMA secure_delete=ON")
        secure_delete = connection.execute("PRAGMA secure_delete").fetchone()
        if secure_delete is None or int(secure_delete[0]) != 1:
            raise ContractViolation("候选数据库无法启用 PRAGMA secure_delete=ON")

        connection.execute("BEGIN IMMEDIATE")
        try:
            before = _projection_counts(connection)
            symbols_before = _id_counter(connection, "symbols", "symbol_id")
            symbols_fts_before = _id_counter(
                connection, "symbols_fts", "symbol_id"
            )
            keep_primary, keep_manual, keep_manual_rows = _select_kept_documents(
                connection, policy
            )
            all_documents = {
                str(row[0])
                for row in connection.execute("SELECT document_id FROM documents")
            }
            remove_documents = all_documents - keep_primary - keep_manual

            _create_projection_sets(
                connection,
                remove_documents=remove_documents,
                keep_manual_rows=keep_manual_rows,
            )
            retained_primary = {
                "documents": len(keep_primary),
                "chunks": _count_chunks_for_ids(connection, keep_primary),
            }
            retained_manual = {
                "documents": len(keep_manual),
                "chunks": _count_chunks_for_ids(connection, keep_manual),
            }
            relations_removed = _delete_excluded_documents(connection)

            # Reconciliation owns all dedup and translation derivations.  Clear
            # stale document pointers first, including tombstones that the
            # reconciler intentionally excludes from its input.
            connection.execute(
                "UPDATE documents SET dedup_cluster_id=NULL,is_primary=0,"
                "translation_of=NULL"
            )
            reconciliation = reconcile_store(_ProjectionReconcileStore(connection))

            after = _projection_counts(connection)
            _verify_projection(
                connection,
                policy,
                symbols_before=symbols_before,
                symbols_fts_before=symbols_fts_before,
            )
            removed = {
                name: before[name] - after[name]
                for name in ("documents", "chunks", "manual_documents", "symbols")
            }
            if any(value < 0 for value in removed.values()):
                raise ContractViolation("语料投影产生了意外新增成员")
            report_values = {
                "before": before,
                "after": after,
                "removed": removed,
                "retained_primary": retained_primary,
                "retained_manual": retained_manual,
                "relations_removed": relations_removed,
                "reconcile": reconciliation.to_dict(),
            }
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
    finally:
        connection.close()

    vacuum = sqlite3.connect(absolute, timeout=60)
    try:
        vacuum.execute("PRAGMA busy_timeout=60000")
        vacuum.execute("PRAGMA secure_delete=ON")
        vacuum.execute("VACUUM")
    finally:
        vacuum.close()

    verification_uri = f"file:{Path(absolute).as_posix()}?mode=ro"
    verification = sqlite3.connect(verification_uri, uri=True, timeout=60)
    try:
        _verify_projection(
            verification,
            policy,
            symbols_before=symbols_before,
            symbols_fts_before=symbols_fts_before,
        )
        if _projection_counts(verification) != report_values["after"]:
            raise ContractViolation("VACUUM 后候选计数发生变化")
    finally:
        verification.close()

    return CorpusProjectionReport(
        policy_fingerprint=policy.fingerprint,
        before=report_values["before"],
        after=report_values["after"],
        removed=report_values["removed"],
        retained_primary=report_values["retained_primary"],
        retained_manual=report_values["retained_manual"],
        relations_removed=report_values["relations_removed"],
        reconcile=report_values["reconcile"],
        secure_delete=True,
        vacuumed=True,
    )


def _require_exact_keys(
    payload: Mapping[str, Any], expected: frozenset[str], label: str
) -> None:
    actual = set(payload)
    if actual == expected:
        return
    missing = sorted(expected - actual)
    unknown = sorted(str(key) for key in actual - expected)
    details = []
    if missing:
        details.append(f"缺少 {missing}")
    if unknown:
        details.append(f"未知 {unknown}")
    raise ConfigurationError(f"{label} 字段不合法：{'；'.join(details)}")


def _require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigurationError(f"{label} 必须是 JSON 对象")
    return value


def _require_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ConfigurationError(f"{label} 必须是非空且无首尾空白的字符串")
    return value


def _is_normalized_prefix(value: str) -> bool:
    return value.endswith("/") and _is_normalized_posix_path(value[:-1])


def _is_normalized_repo_path(value: str) -> bool:
    return _is_normalized_posix_path(value)


def _is_normalized_file_path(value: Any) -> bool:
    return isinstance(value, str) and _is_normalized_posix_path(value)


def _is_normalized_posix_path(value: str) -> bool:
    if not value or value.startswith("/") or value.endswith("/") or "\\" in value:
        return False
    if value != value.strip() or any(ord(character) < 32 for character in value):
        return False
    parts = value.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def _require_projection_tables(connection: sqlite3.Connection) -> None:
    present = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    missing = sorted(_REQUIRED_TABLES - present)
    if missing:
        raise ContractViolation(f"候选知识投影缺少表: {missing}")


def _projection_counts(connection: sqlite3.Connection) -> dict[str, int]:
    return {
        "documents": int(connection.execute("SELECT count(*) FROM documents").fetchone()[0]),
        "chunks": int(connection.execute("SELECT count(*) FROM chunks").fetchone()[0]),
        "manual_documents": int(
            connection.execute("SELECT count(*) FROM manual_documents").fetchone()[0]
        ),
        "symbols": int(connection.execute("SELECT count(*) FROM symbols").fetchone()[0]),
    }


def _select_kept_documents(
    connection: sqlite3.Connection, policy: CorpusPolicy
) -> tuple[set[str], set[str], set[str]]:
    documents = {
        str(row[0]): {
            "revision_id": row[1],
            "repo_path": row[2],
            "file_path": row[3],
            "source_commit": row[4],
            "lifecycle_state": row[5],
        }
        for row in connection.execute(
            "SELECT document_id,revision_id,repo_path,file_path,source_commit,"
            "lifecycle_state FROM documents"
        )
    }
    primary = policy.primary_documents
    keep_primary = {
        document_id
        for document_id, document in documents.items()
        if document["repo_path"] == primary.repo_path
        and document["source_commit"] == primary.source_commit
        and _is_normalized_file_path(document["file_path"])
        and str(document["file_path"]).startswith(primary.path_prefix)
    }

    keep_manual: set[str] = set()
    keep_manual_rows: set[str] = set()
    manual = policy.manual_documents
    for manual_id, document_id, raw_history in connection.execute(
        "SELECT manual_document_id,document_id,revision_history_json "
        "FROM manual_documents"
    ):
        document = documents.get(str(document_id))
        if document is None:
            continue
        current = _manual_current(raw_history)
        if not current:
            continue
        repo_path = document["repo_path"]
        keep = bool(
            isinstance(repo_path, str)
            and _is_normalized_repo_path(repo_path)
            and repo_path.startswith(manual.repo_path_prefix)
            and _is_normalized_file_path(document["file_path"])
            and document["lifecycle_state"] in manual.lifecycle_states
            and current.get("state") in manual.lifecycle_states
            and current.get("active_revision_id")
            and current.get("active_revision_id") == document["revision_id"]
        )
        if keep:
            keep_manual.add(str(document_id))
            keep_manual_rows.add(str(manual_id))
    return keep_primary, keep_manual, keep_manual_rows


def _manual_current(raw_history: Any) -> Mapping[str, Any]:
    if not isinstance(raw_history, str) or not raw_history:
        return {}
    try:
        history = json.loads(raw_history)
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(history, Mapping):
        return {}
    current = history.get("current")
    return current if isinstance(current, Mapping) else {}


def _create_projection_sets(
    connection: sqlite3.Connection,
    *,
    remove_documents: set[str],
    keep_manual_rows: set[str],
) -> None:
    connection.execute(
        "CREATE TEMP TABLE corpus_remove_documents(document_id TEXT PRIMARY KEY)"
    )
    connection.executemany(
        "INSERT INTO corpus_remove_documents(document_id) VALUES (?)",
        ((document_id,) for document_id in sorted(remove_documents)),
    )
    connection.execute(
        "CREATE TEMP TABLE corpus_keep_manual(manual_document_id TEXT PRIMARY KEY)"
    )
    connection.executemany(
        "INSERT INTO corpus_keep_manual(manual_document_id) VALUES (?)",
        ((manual_id,) for manual_id in sorted(keep_manual_rows)),
    )
    connection.execute(
        "CREATE TEMP TABLE corpus_remove_chunks(chunk_id TEXT PRIMARY KEY)"
    )
    connection.execute(
        "INSERT INTO corpus_remove_chunks(chunk_id) "
        "SELECT c.chunk_id FROM chunks AS c JOIN corpus_remove_documents AS r "
        "ON r.document_id=c.document_id"
    )
    connection.execute(
        "CREATE TEMP TABLE corpus_remove_endpoints(endpoint TEXT PRIMARY KEY)"
    )
    for expression, table in (
        ("document_id", "corpus_remove_documents"),
        ("'doc:' || document_id", "corpus_remove_documents"),
        ("'document:' || document_id", "corpus_remove_documents"),
        ("chunk_id", "corpus_remove_chunks"),
        ("'chunk:' || chunk_id", "corpus_remove_chunks"),
    ):
        connection.execute(
            "INSERT OR IGNORE INTO corpus_remove_endpoints(endpoint) "
            f"SELECT {expression} FROM {table}"
        )
    connection.execute(
        "CREATE TEMP TABLE corpus_remove_file_endpoints(endpoint TEXT PRIMARY KEY)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO corpus_remove_file_endpoints(endpoint) "
        "SELECT 'file:' || d.repo_path || '#' || d.file_path "
        "FROM documents AS d JOIN corpus_remove_documents AS r "
        "ON r.document_id=d.document_id "
        "WHERE d.repo_path IS NOT NULL AND d.file_path IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM symbols AS s "
        "WHERE s.repo_path=d.repo_path AND s.file_path=d.file_path)"
    )


def _count_chunks_for_ids(
    connection: sqlite3.Connection, document_ids: set[str]
) -> int:
    if not document_ids:
        return 0
    return _count_ids_in_batches(connection, "chunks", "document_id", document_ids)


def _count_ids_in_batches(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    values: set[str],
) -> int:
    total = 0
    ordered = sorted(values)
    for start in range(0, len(ordered), 500):
        batch = ordered[start : start + 500]
        placeholders = ",".join("?" for _ in batch)
        total += int(
            connection.execute(
                f"SELECT count(*) FROM {table} WHERE {column} IN ({placeholders})",
                batch,
            ).fetchone()[0]
        )
    return total


def _delete_excluded_documents(connection: sqlite3.Connection) -> int:
    connection.execute(
        "DELETE FROM manual_documents WHERE manual_document_id NOT IN "
        "(SELECT manual_document_id FROM corpus_keep_manual)"
    )
    connection.execute(
        "DELETE FROM chunks_fts WHERE chunk_id IN "
        "(SELECT chunk_id FROM corpus_remove_chunks)"
    )
    cursor = connection.execute(
        "DELETE FROM relations WHERE source IN "
        "(SELECT endpoint FROM corpus_remove_endpoints) "
        "OR target IN (SELECT endpoint FROM corpus_remove_endpoints) "
        "OR source IN (SELECT endpoint FROM corpus_remove_file_endpoints) "
        "OR target IN (SELECT endpoint FROM corpus_remove_file_endpoints)"
    )
    relations_removed = max(0, int(cursor.rowcount))
    connection.execute(
        "DELETE FROM chunks WHERE document_id IN "
        "(SELECT document_id FROM corpus_remove_documents)"
    )
    connection.execute(
        "DELETE FROM sections WHERE document_id IN "
        "(SELECT document_id FROM corpus_remove_documents)"
    )
    connection.execute(
        "DELETE FROM document_revisions WHERE document_id IN "
        "(SELECT document_id FROM corpus_remove_documents)"
    )
    connection.execute(
        "DELETE FROM dedup_members WHERE document_id IN "
        "(SELECT document_id FROM corpus_remove_documents)"
    )
    connection.execute(
        "DELETE FROM dedup_not_merged WHERE document_id IN "
        "(SELECT document_id FROM corpus_remove_documents)"
    )
    connection.execute(
        "DELETE FROM tombstones WHERE document_id IN "
        "(SELECT document_id FROM corpus_remove_documents)"
    )
    connection.execute(
        "DELETE FROM documents WHERE document_id IN "
        "(SELECT document_id FROM corpus_remove_documents)"
    )
    connection.execute(
        "DELETE FROM dedup_clusters WHERE cluster_id NOT IN "
        "(SELECT DISTINCT cluster_id FROM dedup_members)"
    )
    return relations_removed


def _id_counter(
    connection: sqlite3.Connection, table: str, column: str
) -> Counter[str]:
    return Counter(str(row[0]) for row in connection.execute(f"SELECT {column} FROM {table}"))


def _verify_projection(
    connection: sqlite3.Connection,
    policy: CorpusPolicy,
    *,
    symbols_before: Counter[str],
    symbols_fts_before: Counter[str],
) -> None:
    symbols_after = _id_counter(connection, "symbols", "symbol_id")
    symbols_fts_after = _id_counter(connection, "symbols_fts", "symbol_id")
    if symbols_after != symbols_before:
        raise ContractViolation("语料投影改变了 symbols ID 集合")
    if symbols_fts_after != symbols_fts_before:
        raise ContractViolation("语料投影改变了 symbols_fts ID 集合")
    if symbols_after != symbols_fts_after:
        raise ContractViolation("symbols 与 symbols_fts ID 集合不一致")

    chunks = _id_counter(connection, "chunks", "chunk_id")
    chunk_fts = _id_counter(connection, "chunks_fts", "chunk_id")
    if chunks != chunk_fts:
        raise ContractViolation("chunks 与 chunks_fts ID 集合不一致")

    keep_primary, keep_manual, keep_manual_rows = _select_kept_documents(
        connection, policy
    )
    all_documents = {
        str(row[0])
        for row in connection.execute("SELECT document_id FROM documents")
    }
    outside = sorted(all_documents - keep_primary - keep_manual)
    if outside:
        raise ContractViolation(
            f"语料投影仍包含 {len(outside)} 个越界文档: {outside[:5]}"
        )
    manual_rows = {
        str(row[0])
        for row in connection.execute(
            "SELECT manual_document_id FROM manual_documents"
        )
    }
    if manual_rows != keep_manual_rows:
        raise ContractViolation("manual_documents 包含非活动发布投影")


class _ProjectionReconcileStore:
    """Minimal store adapter that keeps reconciliation in the caller transaction."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def fetch(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return self._connection.execute(sql, params).fetchall()

    def replace_dedup(
        self,
        clusters: Sequence[Mapping[str, Any]],
        members: Sequence[Mapping[str, Any]],
        not_merged: Sequence[Mapping[str, Any]],
    ) -> None:
        self._connection.execute("DELETE FROM dedup_members")
        self._connection.execute("DELETE FROM dedup_clusters")
        self._connection.execute("DELETE FROM dedup_not_merged")
        self._connection.executemany(
            "INSERT INTO dedup_clusters(cluster_id,kind,primary_document_id,"
            "member_count,normalized_hash,decided_at) VALUES (?,?,?,?,?,?)",
            (
                (
                    item.get("cluster_id"),
                    item.get("kind"),
                    item.get("primary_document_id"),
                    item.get("member_count"),
                    item.get("normalized_hash"),
                    item.get("decided_at"),
                )
                for item in clusters
            ),
        )
        self._connection.executemany(
            "INSERT INTO dedup_members(cluster_id,document_id,is_primary,similarity) "
            "VALUES (?,?,?,?)",
            (
                (
                    item.get("cluster_id"),
                    item.get("document_id"),
                    int(bool(item.get("is_primary"))),
                    item.get("similarity"),
                )
                for item in members
            ),
        )
        self._connection.executemany(
            "INSERT INTO dedup_not_merged(normalized_hash,document_id,reason) "
            "VALUES (?,?,?)",
            (
                (
                    item.get("normalized_hash"),
                    item.get("document_id"),
                    item.get("reason"),
                )
                for item in not_merged
            ),
        )

    def apply_document_derivations(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        self._connection.executemany(
            "UPDATE documents SET dedup_cluster_id=?,is_primary=?,translation_of=? "
            "WHERE document_id=?",
            (
                (
                    row.get("dedup_cluster_id"),
                    row.get("is_primary"),
                    row.get("translation_of"),
                    row.get("document_id"),
                )
                for row in rows
            ),
        )
