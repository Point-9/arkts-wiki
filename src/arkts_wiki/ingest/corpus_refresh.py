"""Strict full-source refresh for an isolated managed corpus candidate."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..config import ConfigBundle
from ..errors import ConfigurationError
from .pipeline import IngestPipeline, PipelineResult

__all__ = [
    "CORPUS_REFRESH_VERSION",
    "CorpusRefreshError",
    "CorpusRefreshReport",
    "refresh_managed_candidate",
]

CORPUS_REFRESH_VERSION = "corpus-refresh-1.0.0"
CORPUS_INGEST_PROFILE_VERSION = "corpus-ingest-1.0.0"
_DOCUMENT_SCOPES = ("zh-cn/**/*.md", "zh-cn/**/*.markdown")
_SOURCE_ID = "openharmony_docs"
_REMOTE = "https://gitcode.com/openharmony/docs.git"


class CorpusRefreshError(RuntimeError):
    """A strict source-coverage invariant failed before publication."""

    def __init__(self, code: str, message: str, **context: Any) -> None:
        super().__init__(message)
        self.code = code
        self.context = context


@dataclass(frozen=True, slots=True)
class CorpusRefreshReport:
    refresh_version: str
    profile_version: str
    source_id: str
    repo_path: str
    source_commit: str
    snapshot_id: str
    included_manifest_digest: str
    document_paths_sha256: str
    expected_documents: int
    included_documents: int
    parsed_documents: int
    parsed_sections: int
    parsed_chunks: int
    database_documents: int
    exclusions_applied: bool
    failures: int
    deferred: int
    unrouted: int
    upstream_unresolved: int
    provenance_incomplete: int
    replaced_documents: int
    removed_sections: int
    removed_chunks: int
    removed_relations: int

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


def refresh_managed_candidate(
    configs: ConfigBundle,
    *,
    db_path: str,
    mirror_root: str,
    data_root: str,
    work_root: str,
) -> CorpusRefreshReport:
    """Upsert every configured document into an isolated candidate database.

    This function is deliberately stricter than the general ingest CLI: any
    failure, deferred file, unrouted included file, path mismatch or incomplete
    provenance aborts the managed publication.
    """

    profile = dict(configs.corpus_ingest.data)
    source = _validate_profile(profile, configs.corpus.data)
    primary = dict(configs.corpus.data["primary_documents"])
    cleanup = _purge_existing_primary_documents(
        db_path,
        repo_path=str(primary["repo_path"]),
        path_prefix=str(primary["path_prefix"]),
    )
    pipeline = IngestPipeline(
        configs,
        mirror_root=mirror_root,
        data_root=data_root,
        work_root=work_root,
        source_config=profile,
    )
    result = pipeline.run(db_path=db_path, document_exclusions={})
    report_path = os.path.join(work_root, "corpus_refresh_ingest_report.json")
    pipeline.write_run_report(result, report_path)
    return _validate_result(
        result,
        profile=profile,
        source=source,
        db_path=db_path,
        report_path=report_path,
        cleanup=cleanup,
    )


def _validate_profile(
    profile: Mapping[str, Any], corpus_profile: Mapping[str, Any]
) -> Mapping[str, Any]:
    sources = profile.get("git_sources")
    if profile.get("schema_version") != 1:
        raise ConfigurationError("corpus_ingest.schema_version 必须为 1")
    if profile.get("corpus_ingest_profile_version") != CORPUS_INGEST_PROFILE_VERSION:
        raise ConfigurationError(
            f"corpus_ingest profile 必须为 {CORPUS_INGEST_PROFILE_VERSION}"
        )
    if not isinstance(sources, list) or len(sources) != 1:
        raise ConfigurationError("corpus_ingest 必须且只能登记一个 Git 主来源")
    if profile.get("file_sources") not in ([], None):
        raise ConfigurationError("corpus_ingest 不得混入文件外部来源")
    if profile.get("apply_document_exclusions") is not False:
        raise ConfigurationError("全量中文主语料必须显式禁用历史 document exclusions")
    expected = profile.get("expected_documents")
    if not isinstance(expected, int) or expected <= 0:
        raise ConfigurationError("corpus_ingest.expected_documents 必须为正整数")
    expected_paths_digest = profile.get("expected_document_paths_sha256")
    if (
        not isinstance(expected_paths_digest, str)
        or len(expected_paths_digest) != 64
        or any(character not in "0123456789abcdef" for character in expected_paths_digest)
    ):
        raise ConfigurationError(
            "corpus_ingest.expected_document_paths_sha256 必须是 64 位小写 SHA-256"
        )

    source = sources[0]
    if not isinstance(source, Mapping):
        raise ConfigurationError("corpus_ingest Git 主来源必须是对象")
    primary = corpus_profile.get("primary_documents") or {}
    if source.get("id") != _SOURCE_ID:
        raise ConfigurationError(f"corpus_ingest source id 必须为 {_SOURCE_ID}")
    if source.get("repo_path") != primary.get("repo_path"):
        raise ConfigurationError("corpus_ingest repo_path 与 corpus_profile 不一致")
    if source.get("ref") != primary.get("source_commit"):
        raise ConfigurationError("corpus_ingest ref 与 corpus_profile 固定 commit 不一致")
    if tuple(source.get("path_scopes") or ()) != _DOCUMENT_SCOPES:
        raise ConfigurationError(
            "corpus_ingest 必须精确覆盖 zh-cn 下的 .md 与 .markdown 文档"
        )
    if source.get("remote") != _REMOTE:
        raise ConfigurationError(f"corpus_ingest remote 必须为 {_REMOTE}")
    if source.get("authority_level") != "A" or source.get("corpus_dialect") != "openharmony":
        raise ConfigurationError("corpus_ingest 必须冻结 A 级 OpenHarmony 来源属性")
    fetched_at = source.get("fetched_at")
    try:
        parsed_fetched_at = datetime.fromisoformat(str(fetched_at))
    except ValueError as exc:
        raise ConfigurationError("corpus_ingest.fetched_at 必须是 ISO 8601 时间") from exc
    if parsed_fetched_at.tzinfo is None:
        raise ConfigurationError("corpus_ingest.fetched_at 必须包含时区")
    return source


def _validate_result(
    result: PipelineResult,
    *,
    profile: Mapping[str, Any],
    source: Mapping[str, Any],
    db_path: str,
    report_path: str,
    cleanup: Mapping[str, int],
) -> CorpusRefreshReport:
    if len(result.snapshots) != 1:
        raise CorpusRefreshError(
            "snapshot_count_mismatch",
            "全量中文刷新必须产生且只产生一个来源快照",
            snapshots=len(result.snapshots),
            report_path=report_path,
        )
    snapshot = result.snapshots[0]
    if snapshot.commit != source["ref"]:
        raise CorpusRefreshError(
            "source_commit_mismatch",
            "实际解析 commit 与冻结 commit 不一致",
            expected=source["ref"],
            found=snapshot.commit,
        )

    snapshot_files = result.snapshot_files.get(snapshot.snapshot_id, [])
    included_paths = {
        str(item["path"])
        for item in snapshot_files
        if item.get("decision") == "included"
        and item.get("ingest_role") == "document"
    }
    deferred = sum(1 for item in snapshot_files if item.get("decision") == "deferred")
    parsed_documents = [
        item
        for records in result.parsed.values()
        for item in records.get("documents", [])
    ]
    parsed_paths = {str(item["file_path"]) for item in parsed_documents}
    duplicate_paths = len(parsed_documents) - len(parsed_paths)
    unrouted = sum(len(items) for items in result.unrouted.values())
    expected = int(profile["expected_documents"])
    document_paths_sha256 = _path_digest(included_paths)
    expected_paths_sha256 = str(profile["expected_document_paths_sha256"])

    failures: list[tuple[str, int]] = []
    if result.failures:
        failures.append(("failures", len(result.failures)))
    if deferred:
        failures.append(("deferred", deferred))
    if result.deferred:
        failures.append(("parser_deferred", len(result.deferred)))
    if unrouted:
        failures.append(("unrouted", unrouted))
    if not result.ok:
        failures.append(("pipeline_not_ok", 1))
    if len(included_paths) != expected:
        failures.append(("included_document_count", len(included_paths)))
    if document_paths_sha256 != expected_paths_sha256:
        failures.append(("included_document_paths_digest", 1))
    if len(parsed_paths) != expected:
        failures.append(("parsed_document_count", len(parsed_paths)))
    if duplicate_paths:
        failures.append(("duplicate_document_paths", duplicate_paths))
    if included_paths != parsed_paths:
        failures.append(("included_parsed_path_mismatch", len(included_paths ^ parsed_paths)))
    if failures:
        raise CorpusRefreshError(
            "strict_ingest_gate_failed",
            "全量中文候选摄取未满足完整覆盖门禁",
            failures=dict(failures),
            report_path=report_path,
        )

    repo_path = str(source["repo_path"])
    prefix = str(profile.get("path_prefix") or "zh-cn/").rstrip("/") + "/%"
    connection = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT file_path,upstream_url,upstream_url_status,"
            "source_commit_committed_at,fetched_at FROM documents "
            "WHERE repo_path=? AND source_commit=? AND file_path LIKE ?",
            (repo_path, source["ref"], prefix),
        ).fetchall()
        snapshot_row = connection.execute(
            "SELECT source_commit_committed_at,fetched_at,remote FROM source_snapshots "
            "WHERE snapshot_id=?",
            (snapshot.snapshot_id,),
        ).fetchone()
    finally:
        connection.close()

    database_paths = {str(row[0]) for row in rows}
    duplicate_database_paths = len(rows) - len(database_paths)
    unresolved = sum(1 for row in rows if not row[1] or row[2] != "resolved")
    incomplete = sum(1 for row in rows if not row[3] or not row[4])
    if snapshot_row is None or not all(snapshot_row):
        incomplete += 1
    if (
        database_paths != parsed_paths
        or duplicate_database_paths
        or unresolved
        or incomplete
    ):
        raise CorpusRefreshError(
            "database_coverage_mismatch",
            "候选数据库的文档路径或来源事实不完整",
            database_documents=len(database_paths),
            duplicate_database_paths=duplicate_database_paths,
            path_difference=len(database_paths ^ parsed_paths),
            upstream_unresolved=unresolved,
            provenance_incomplete=incomplete,
            report_path=report_path,
        )

    counts = result.counts()
    return CorpusRefreshReport(
        refresh_version=CORPUS_REFRESH_VERSION,
        profile_version=str(profile["corpus_ingest_profile_version"]),
        source_id=str(source["id"]),
        repo_path=repo_path,
        source_commit=str(snapshot.commit),
        snapshot_id=snapshot.snapshot_id,
        included_manifest_digest=str(snapshot.content_digest or ""),
        document_paths_sha256=document_paths_sha256,
        expected_documents=expected,
        included_documents=len(included_paths),
        parsed_documents=len(parsed_paths),
        parsed_sections=int(counts.get("sections", 0)),
        parsed_chunks=int(counts.get("chunks", 0)),
        database_documents=len(database_paths),
        exclusions_applied=False,
        failures=0,
        deferred=0,
        unrouted=0,
        upstream_unresolved=0,
        provenance_incomplete=0,
        replaced_documents=int(cleanup["documents"]),
        removed_sections=int(cleanup["sections"]),
        removed_chunks=int(cleanup["chunks"]),
        removed_relations=int(cleanup["relations"]),
    )


def _path_digest(paths: set[str]) -> str:
    """Hash the exact sorted POSIX document inventory, including the final LF."""

    payload = "".join(f"{path}\n" for path in sorted(paths)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _purge_existing_primary_documents(
    db_path: str,
    *,
    repo_path: str,
    path_prefix: str,
) -> dict[str, int]:
    """Remove the old searchable projection for the exact refresh namespace.

    A full upsert alone cannot remove chunks or sections that disappeared from a
    newer parse.  The managed caller gives us an isolated candidate, so replacing
    the current primary document projection before ingest is both safer and more
    exact.  Symbols are intentionally untouched and file-level relation endpoints
    are preserved because they may belong to that independent symbol graph.
    """

    empty = {"documents": 0, "sections": 0, "chunks": 0, "relations": 0}
    if not os.path.isfile(db_path):
        return empty

    connection = sqlite3.connect(db_path, timeout=60)
    try:
        present = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required = {
            "documents",
            "document_revisions",
            "sections",
            "chunks",
            "chunks_fts",
            "relations",
            "dedup_members",
            "dedup_not_merged",
            "dedup_clusters",
            "tombstones",
        }
        if not required <= present:
            return empty

        connection.execute("PRAGMA busy_timeout=60000")
        connection.execute("PRAGMA secure_delete=ON")
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                "CREATE TEMP TABLE corpus_refresh_documents("
                "document_id TEXT PRIMARY KEY)"
            )
            connection.execute(
                "INSERT INTO corpus_refresh_documents(document_id) "
                "SELECT document_id FROM documents WHERE repo_path=? "
                "AND file_path LIKE ? "
                "AND (lower(file_path) LIKE '%.md' "
                "OR lower(file_path) LIKE '%.markdown')",
                (repo_path, f"{path_prefix}%"),
            )
            connection.execute(
                "CREATE TEMP TABLE corpus_refresh_chunks(chunk_id TEXT PRIMARY KEY)"
            )
            connection.execute(
                "INSERT INTO corpus_refresh_chunks(chunk_id) "
                "SELECT c.chunk_id FROM chunks AS c "
                "JOIN corpus_refresh_documents AS d ON d.document_id=c.document_id"
            )
            connection.execute(
                "CREATE TEMP TABLE corpus_refresh_endpoints(endpoint TEXT PRIMARY KEY)"
            )
            for expression, table in (
                ("document_id", "corpus_refresh_documents"),
                ("'doc:' || document_id", "corpus_refresh_documents"),
                ("'document:' || document_id", "corpus_refresh_documents"),
                ("chunk_id", "corpus_refresh_chunks"),
                ("'chunk:' || chunk_id", "corpus_refresh_chunks"),
            ):
                connection.execute(
                    "INSERT OR IGNORE INTO corpus_refresh_endpoints(endpoint) "
                    f"SELECT {expression} FROM {table}"
                )

            counts = {
                "documents": _count_refresh_rows(
                    connection, "corpus_refresh_documents"
                ),
                "sections": _count_refresh_members(connection, "sections"),
                "chunks": _count_refresh_rows(connection, "corpus_refresh_chunks"),
                "relations": int(
                    connection.execute(
                        "SELECT count(*) FROM relations WHERE source IN "
                        "(SELECT endpoint FROM corpus_refresh_endpoints) "
                        "OR target IN "
                        "(SELECT endpoint FROM corpus_refresh_endpoints)"
                    ).fetchone()[0]
                ),
            }
            connection.execute(
                "DELETE FROM chunks_fts WHERE chunk_id IN "
                "(SELECT chunk_id FROM corpus_refresh_chunks)"
            )
            connection.execute(
                "DELETE FROM relations WHERE source IN "
                "(SELECT endpoint FROM corpus_refresh_endpoints) "
                "OR target IN (SELECT endpoint FROM corpus_refresh_endpoints)"
            )
            connection.execute(
                "DELETE FROM chunks WHERE document_id IN "
                "(SELECT document_id FROM corpus_refresh_documents)"
            )
            connection.execute(
                "DELETE FROM sections WHERE document_id IN "
                "(SELECT document_id FROM corpus_refresh_documents)"
            )
            connection.execute(
                "DELETE FROM document_revisions WHERE document_id IN "
                "(SELECT document_id FROM corpus_refresh_documents)"
            )
            connection.execute(
                "DELETE FROM dedup_members WHERE document_id IN "
                "(SELECT document_id FROM corpus_refresh_documents)"
            )
            connection.execute(
                "DELETE FROM dedup_not_merged WHERE document_id IN "
                "(SELECT document_id FROM corpus_refresh_documents)"
            )
            connection.execute(
                "DELETE FROM tombstones WHERE document_id IN "
                "(SELECT document_id FROM corpus_refresh_documents)"
            )
            connection.execute(
                "DELETE FROM documents WHERE document_id IN "
                "(SELECT document_id FROM corpus_refresh_documents)"
            )
            connection.execute(
                "DELETE FROM dedup_clusters WHERE cluster_id NOT IN "
                "(SELECT DISTINCT cluster_id FROM dedup_members)"
            )
            connection.commit()
            return counts
        except BaseException:
            connection.rollback()
            raise
    finally:
        connection.close()


def _count_refresh_rows(connection: sqlite3.Connection, table: str) -> int:
    return int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def _count_refresh_members(connection: sqlite3.Connection, table: str) -> int:
    return int(
        connection.execute(
            f"SELECT count(*) FROM {table} WHERE document_id IN "
            "(SELECT document_id FROM corpus_refresh_documents)"
        ).fetchone()[0]
    )
