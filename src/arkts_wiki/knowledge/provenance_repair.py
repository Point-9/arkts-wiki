"""从冻结快照与本地 Git 镜像修复来源事实。

这不是一个“猜值”脚本。每个写入值必须同时受以下证据约束：

* ``config/m0_sources.json`` 中管理员批准的来源登记；
* ``work/snapshots/<snapshot_id>/snapshot.json`` 与 ``files.jsonl``；
* Git 来源对应裸镜像的 commit 元数据和 ``remote.origin.url``；
* 文件外部来源的已批准附件 SHA-256、``files.jsonl`` 与冻结原文件字节。

默认入口只用 SQLite ``mode=ro`` 生成计划。只有显式 ``--apply`` 才会先创建
SQLite 在线备份，再在一个 ``BEGIN IMMEDIATE`` 事务中执行 CAS 后的计划并写入
一条审计事件。正文、稳定 ID、release 指针和索引资产不属于本模块的写入范围。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit

from ..identity import hash_parts
from ..sync import gitmirror

__all__ = [
    "ProvenanceRepairError",
    "ProvenanceRepairReport",
    "inspect_provenance_repair",
    "repair_provenance",
]


_SUPPORTED_SCHEMA_VERSIONS = frozenset({"knowledge-1.0.0", "knowledge-1.1.0"})
_ALLOWED_REMOTE_HOSTS = frozenset({"gitcode.com", "gitee.com", "github.com"})
_DEFAULT_ACTOR = "system:provenance-repair"


class ProvenanceRepairError(RuntimeError):
    """证据缺失或冲突；此异常必须发生在任何业务写入之前。"""

    def __init__(self, code: str, message: str, **context: Any) -> None:
        super().__init__(message)
        self.code = code
        self.context = context

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), "context": self.context}


@dataclass(frozen=True, slots=True)
class SourceEvidence:
    source_id: str
    repo_path: str
    source_kind: str
    snapshot_id: str
    source_commit: str | None
    source_commit_committed_at: str | None
    fetched_at: str
    remote: str
    content_digest: str
    included_manifest_digest: str
    included_paths: frozenset[str]
    asset_sha256: tuple[tuple[str, str], ...] = ()

    def digest_payload(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["included_paths"] = sorted(self.included_paths)
        return payload


@dataclass(frozen=True, slots=True)
class _EvidenceSet:
    by_snapshot: Mapping[str, SourceEvidence]
    by_repo: Mapping[str, tuple[SourceEvidence, ...]]
    digest: str


@dataclass(frozen=True, slots=True)
class _RowUpdate:
    table: str
    key_column: str
    key: str
    values: tuple[tuple[str, Any], ...]

    def payload(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "key_column": self.key_column,
            "key": self.key,
            "values": dict(self.values),
        }


@dataclass(frozen=True, slots=True)
class _RepairPlan:
    schema_version: str
    updates: tuple[_RowUpdate, ...]
    immutable_digest: str
    signature: str

    @property
    def row_counts(self) -> dict[str, int]:
        counts = {"source_snapshots": 0, "documents": 0, "symbols": 0}
        for update in self.updates:
            counts[update.table] = counts.get(update.table, 0) + 1
        return counts

    @property
    def field_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for update in self.updates:
            for field, _ in update.values:
                key = f"{update.table}.{field}"
                counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))


@dataclass(frozen=True, slots=True)
class ProvenanceRepairReport:
    database: str
    schema_version: str
    dry_run: bool
    required: bool
    applied: bool
    backup_path: str | None
    evidence_digest: str
    plan_signature: str
    immutable_digest_before: str
    immutable_digest_after: str | None
    row_counts: dict[str, int]
    field_counts: dict[str, int]
    audit_event_id: str | None
    checks: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def inspect_provenance_repair(
    db_path: str,
    *,
    sources_path: str,
    snapshots_root: str,
    mirrors_root: str,
    data_root: str,
) -> ProvenanceRepairReport:
    """只读验证所有证据并返回确定性修复计划摘要。"""

    absolute = os.path.abspath(db_path)
    if not os.path.isfile(absolute):
        raise FileNotFoundError(f"知识库不存在: {absolute}")
    evidence = _load_evidence(sources_path, snapshots_root, mirrors_root, data_root)
    connection = sqlite3.connect(_read_only_uri(absolute), uri=True)
    connection.row_factory = sqlite3.Row
    try:
        plan = _build_plan(connection, evidence)
        _require_integrity(connection, stage="dry_run")
    finally:
        connection.close()
    return _report(
        absolute,
        evidence,
        plan,
        dry_run=True,
        applied=False,
        backup_path=None,
        immutable_after=None,
        audit_event_id=None,
        checks=(
            "schema_version_supported",
            "snapshot_manifests_verified",
            "git_mirrors_verified",
            "file_assets_sha256_verified",
            "database_facts_non_conflicting",
            "immutable_facts_fingerprinted",
            "integrity_ok",
            "read_only",
        ),
    )


def repair_provenance(
    db_path: str,
    *,
    sources_path: str,
    snapshots_root: str,
    mirrors_root: str,
    data_root: str,
    backup_dir: str,
    actor: str = _DEFAULT_ACTOR,
) -> ProvenanceRepairReport:
    """创建备份并显式应用经过复核的 provenance 修复。"""

    actor = actor.strip()
    if not actor:
        raise ProvenanceRepairError("invalid_actor", "审计 actor 不能为空")
    absolute = os.path.abspath(db_path)
    evidence = _load_evidence(sources_path, snapshots_root, mirrors_root, data_root)

    preview_connection = sqlite3.connect(_read_only_uri(absolute), uri=True)
    preview_connection.row_factory = sqlite3.Row
    try:
        preview = _build_plan(preview_connection, evidence)
        _require_integrity(preview_connection, stage="pre_backup")
    finally:
        preview_connection.close()

    if not preview.updates:
        return _report(
            absolute,
            evidence,
            preview,
            dry_run=False,
            applied=False,
            backup_path=None,
            immutable_after=preview.immutable_digest,
            audit_event_id=None,
            checks=(
                "schema_version_supported",
                "snapshot_manifests_verified",
                "git_mirrors_verified",
                "file_assets_sha256_verified",
                "database_facts_non_conflicting",
                "integrity_ok",
                "already_repaired",
            ),
        )

    backup_path = _backup_database(absolute, backup_dir)
    backup_connection = sqlite3.connect(_read_only_uri(backup_path), uri=True)
    backup_connection.row_factory = sqlite3.Row
    try:
        backup_plan = _build_plan(backup_connection, evidence)
        _require_integrity(backup_connection, stage="backup")
    finally:
        backup_connection.close()
    if backup_plan.signature != preview.signature:
        raise ProvenanceRepairError(
            "backup_drift",
            "备份与 dry-run 计划不一致；未修改原数据库",
            preview=preview.signature,
            backup=backup_plan.signature,
            backup_path=backup_path,
        )

    connection = sqlite3.connect(absolute, timeout=60)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    audit_event_id: str | None = None
    immutable_after: str | None = None
    try:
        connection.execute("BEGIN IMMEDIATE")
        locked_plan = _build_plan(connection, evidence)
        if locked_plan.signature != preview.signature:
            raise ProvenanceRepairError(
                "database_drift",
                "取得写锁前数据库事实发生变化；事务已回滚",
                preview=preview.signature,
                locked=locked_plan.signature,
            )
        _apply_updates(connection, locked_plan.updates)
        immutable_after = _immutable_digest(connection)
        if immutable_after != locked_plan.immutable_digest:
            raise ProvenanceRepairError(
                "immutable_facts_changed",
                "修复触及了正文或稳定 ID；事务已回滚",
                before=locked_plan.immutable_digest,
                after=immutable_after,
            )
        audit_event_id = _write_audit(connection, actor, evidence, locked_plan)
        _require_integrity(connection, stage="post_apply")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    verify = sqlite3.connect(_read_only_uri(absolute), uri=True)
    verify.row_factory = sqlite3.Row
    try:
        remaining = _build_plan(verify, evidence)
        _require_integrity(verify, stage="verify")
        if remaining.updates:
            raise ProvenanceRepairError(
                "post_verify_incomplete",
                "事务提交后仍存在待修复字段",
                remaining_rows=remaining.row_counts,
            )
        if remaining.immutable_digest != preview.immutable_digest:
            raise ProvenanceRepairError(
                "post_verify_immutable_mismatch",
                "提交后正文或稳定 ID 摘要发生变化",
                before=preview.immutable_digest,
                after=remaining.immutable_digest,
            )
    finally:
        verify.close()

    return _report(
        absolute,
        evidence,
        preview,
        dry_run=False,
        applied=True,
        backup_path=backup_path,
        immutable_after=immutable_after,
        audit_event_id=audit_event_id,
        checks=(
            "schema_version_supported",
            "snapshot_manifests_verified",
            "git_mirrors_verified",
            "file_assets_sha256_verified",
            "database_facts_non_conflicting",
            "backup_integrity_ok",
            "transaction_committed",
            "immutable_facts_unchanged",
            "audit_recorded",
            "post_integrity_ok",
            "idempotency_verified",
        ),
    )


def _report(
    database: str,
    evidence: _EvidenceSet,
    plan: _RepairPlan,
    *,
    dry_run: bool,
    applied: bool,
    backup_path: str | None,
    immutable_after: str | None,
    audit_event_id: str | None,
    checks: tuple[str, ...],
) -> ProvenanceRepairReport:
    return ProvenanceRepairReport(
        database=database,
        schema_version=plan.schema_version,
        dry_run=dry_run,
        required=bool(plan.updates),
        applied=applied,
        backup_path=backup_path,
        evidence_digest=evidence.digest,
        plan_signature=plan.signature,
        immutable_digest_before=plan.immutable_digest,
        immutable_digest_after=immutable_after,
        row_counts=plan.row_counts,
        field_counts=plan.field_counts,
        audit_event_id=audit_event_id,
        checks=checks,
    )


def _load_evidence(
    sources_path: str,
    snapshots_root: str,
    mirrors_root: str,
    data_root: str,
) -> _EvidenceSet:
    config = _load_json(sources_path, label="来源配置")
    configured: dict[str, dict[str, Any]] = {}
    for raw in config.get("git_sources") or []:
        _register_source(configured, raw, repo_key="repo_path", kind="git")
    for raw in config.get("file_sources") or []:
        _register_source(configured, raw, repo_key="root_path", kind="file_external")
    if not configured:
        raise ProvenanceRepairError("empty_source_config", "来源配置没有登记任何来源")

    snapshot_paths = sorted(Path(snapshots_root).glob("*/snapshot.json"))
    if not snapshot_paths:
        raise ProvenanceRepairError(
            "snapshot_evidence_missing", f"快照证据目录为空: {snapshots_root}"
        )
    evidence: dict[str, SourceEvidence] = {}
    seen_sources: set[str] = set()
    for snapshot_path in snapshot_paths:
        raw = _load_json(str(snapshot_path), label="快照清单")
        source_id = _required_text(raw, "source_id", str(snapshot_path))
        spec = configured.get(source_id)
        if spec is None:
            raise ProvenanceRepairError(
                "unknown_snapshot_source",
                f"快照 {snapshot_path} 的来源 {source_id!r} 未在配置中登记",
                snapshot=str(snapshot_path),
                source_id=source_id,
            )
        item = _evidence_from_snapshot(
            raw,
            spec,
            snapshot_path.parent,
            mirrors_root=os.path.abspath(mirrors_root),
            data_root=os.path.abspath(data_root),
        )
        if item.snapshot_id in evidence:
            raise ProvenanceRepairError(
                "duplicate_snapshot_id", f"重复 snapshot_id: {item.snapshot_id}"
            )
        evidence[item.snapshot_id] = item
        seen_sources.add(source_id)

    missing = sorted(set(configured) - seen_sources)
    if missing:
        raise ProvenanceRepairError(
            "configured_snapshot_missing",
            "已登记来源缺少 snapshot.json",
            source_ids=missing,
        )
    by_repo: dict[str, list[SourceEvidence]] = {}
    for item in evidence.values():
        by_repo.setdefault(item.repo_path, []).append(item)
    frozen_by_repo = {
        repo: tuple(sorted(items, key=lambda item: item.snapshot_id))
        for repo, items in by_repo.items()
    }
    payload = [
        item.digest_payload()
        for item in sorted(evidence.values(), key=lambda item: item.snapshot_id)
    ]
    digest = hash_parts("provenance-evidence-1.0.0", payload)
    return _EvidenceSet(evidence, frozen_by_repo, digest)


def _register_source(
    configured: dict[str, dict[str, Any]],
    raw: Mapping[str, Any],
    *,
    repo_key: str,
    kind: str,
) -> None:
    source_id = _required_text(raw, "id", "来源配置")
    repo_path = _required_text(raw, repo_key, f"来源 {source_id}")
    if source_id in configured:
        raise ProvenanceRepairError("duplicate_source_id", f"来源 ID 重复: {source_id}")
    if any(item["repo_path"] == repo_path for item in configured.values()):
        raise ProvenanceRepairError(
            "duplicate_repo_path", f"来源逻辑路径重复: {repo_path}"
        )
    spec = dict(raw)
    spec.update({"repo_path": repo_path, "source_kind": kind})
    if kind == "file_external":
        declared_kind = raw.get("source_kind", kind)
        if declared_kind != kind:
            raise ProvenanceRepairError(
                "file_source_kind_invalid",
                f"文件外部来源 {source_id} 必须声明 source_kind=file_external",
            )
        spec["upstream_url"] = _validate_https_url(
            _required_text(raw, "upstream_url", f"文件外部来源 {source_id}")
        )
        assets = raw.get("release_assets")
        if not isinstance(assets, dict) or not assets:
            raise ProvenanceRepairError(
                "file_release_assets_missing",
                f"文件外部来源 {source_id} 必须以路径 -> SHA-256 登记 release_assets",
            )
        normalized_assets: dict[str, str] = {}
        for path, sha256 in assets.items():
            if not isinstance(path, str) or not isinstance(sha256, str):
                raise ProvenanceRepairError(
                    "file_release_asset_invalid",
                    f"文件外部来源 {source_id} 的 release_assets 必须是字符串映射",
                )
            relpath = _normalize_relpath(path)
            digest = _validate_digest_text(
                sha256, f"文件外部来源 {source_id}.release_assets[{relpath}]"
            )
            if relpath in normalized_assets:
                raise ProvenanceRepairError(
                    "file_release_asset_duplicate",
                    f"文件外部来源 {source_id} 重复登记附件 {relpath}",
                )
            normalized_assets[relpath] = digest
        spec["release_assets"] = normalized_assets
        _release_asset_url(spec["upstream_url"], next(iter(normalized_assets)))
    configured[source_id] = spec


def _evidence_from_snapshot(
    raw: Mapping[str, Any],
    spec: Mapping[str, Any],
    snapshot_dir: Path,
    *,
    mirrors_root: str,
    data_root: str,
) -> SourceEvidence:
    snapshot_id = _required_text(raw, "snapshot_id", str(snapshot_dir))
    source_id = _required_text(raw, "source_id", str(snapshot_dir))
    repo_path = _required_text(raw, "repo_path", str(snapshot_dir))
    if source_id != spec["id"] or repo_path != spec["repo_path"]:
        raise ProvenanceRepairError(
            "snapshot_config_conflict",
            f"快照 {snapshot_id} 与来源配置不一致",
            snapshot_source=source_id,
            configured_source=spec["id"],
            snapshot_repo=repo_path,
            configured_repo=spec["repo_path"],
        )
    fetched_at = _required_timestamp(raw, "created_at", snapshot_id)
    content_digest = _required_digest(raw, "content_digest", snapshot_id)
    manifest_digest = _required_digest(raw, "included_manifest_digest", snapshot_id)
    included_files, computed_manifest = _load_files_manifest(
        snapshot_dir / "files.jsonl"
    )
    included_paths = frozenset(included_files)
    if computed_manifest != manifest_digest or content_digest != manifest_digest:
        raise ProvenanceRepairError(
            "snapshot_manifest_digest_conflict",
            f"快照 {snapshot_id} 的 files.jsonl 摘要不匹配",
            declared=manifest_digest,
            computed=computed_manifest,
            content_digest=content_digest,
        )
    declared_count = (raw.get("counts") or {}).get("included")
    if declared_count is not None and int(declared_count) != len(included_paths):
        raise ProvenanceRepairError(
            "snapshot_manifest_count_conflict",
            f"快照 {snapshot_id} 的 included 数量不匹配",
            declared=declared_count,
            actual=len(included_paths),
        )

    if spec["source_kind"] == "git":
        if raw.get("source_kind") != "git":
            raise ProvenanceRepairError(
                "snapshot_source_kind_conflict",
                f"Git 来源 {source_id} 的 snapshot.source_kind 不是 git",
            )
        commit = _required_digest(raw, "commit", snapshot_id, lengths=(40, 64))
        committed_at = _required_timestamp(
            raw, "source_commit_committed_at", snapshot_id
        )
        mirror = os.path.join(mirrors_root, *repo_path.split("/")) + ".git"
        if not os.path.isdir(mirror):
            raise ProvenanceRepairError(
                "git_mirror_missing",
                f"Git mirror 不存在: {mirror}",
                source_id=source_id,
            )
        try:
            origin = gitmirror.run(
                mirror, ["config", "--get", "remote.origin.url"]
            ).strip()
            meta = gitmirror.commit_meta(mirror, commit)
        except gitmirror.GitMirrorError as exc:
            raise ProvenanceRepairError(
                "git_evidence_unreadable", str(exc), source_id=source_id
            ) from exc
        origin = _validate_https_url(origin)
        if meta["commit"] != commit or not _same_timestamp(
            meta["committed_at"], committed_at
        ):
            raise ProvenanceRepairError(
                "git_snapshot_conflict",
                f"Git mirror 与快照 {snapshot_id} 的 commit 事实不一致",
                snapshot_commit=commit,
                mirror_commit=meta["commit"],
                snapshot_committed_at=committed_at,
                mirror_committed_at=meta["committed_at"],
            )
        return SourceEvidence(
            source_id,
            repo_path,
            "git",
            snapshot_id,
            commit,
            committed_at,
            fetched_at,
            origin,
            content_digest,
            manifest_digest,
            included_paths,
        )

    if raw.get("source_kind") not in {"file", "file_external"}:
        raise ProvenanceRepairError(
            "snapshot_source_kind_conflict",
            f"文件来源 {source_id} 的 snapshot.source_kind 非 file/file_external",
        )
    if (
        raw.get("commit") is not None
        or raw.get("source_commit_committed_at") is not None
    ):
        raise ProvenanceRepairError(
            "file_source_git_fact_conflict",
            f"文件外部来源 {source_id} 不得伪造 Git commit",
        )
    expected_assets = spec["release_assets"]
    if included_files != expected_assets:
        raise ProvenanceRepairError(
            "file_release_assets_conflict",
            f"文件来源 {source_id} 的路径/SHA-256 与已批准 release_assets 不一致",
            expected=dict(sorted(expected_assets.items())),
            actual=dict(sorted(included_files.items())),
        )
    source_root = _safe_source_root(data_root, repo_path)
    for relpath, expected_sha256 in sorted(expected_assets.items()):
        frozen_path = _safe_frozen_file(source_root, relpath)
        actual_sha256 = _sha256_file(frozen_path)
        if actual_sha256 != expected_sha256:
            raise ProvenanceRepairError(
                "file_asset_content_conflict",
                f"冻结附件 {relpath} 的 SHA-256 与已批准事实不一致",
                path=str(frozen_path),
                expected=expected_sha256,
                actual=actual_sha256,
            )
    return SourceEvidence(
        source_id,
        repo_path,
        "file_external",
        snapshot_id,
        None,
        None,
        fetched_at,
        spec["upstream_url"],
        content_digest,
        manifest_digest,
        included_paths,
        tuple(sorted(expected_assets.items())),
    )


def _build_plan(connection: sqlite3.Connection, evidence: _EvidenceSet) -> _RepairPlan:
    schema_version = _schema_version(connection)
    updates: list[_RowUpdate] = []
    snapshot_rows = {
        str(row["snapshot_id"]): row
        for row in connection.execute(
            "SELECT snapshot_id,source_id,repo_path,source_kind,source_commit,"
            "content_digest,source_commit_committed_at,fetched_at,remote,created_at,"
            "included_manifest_digest FROM source_snapshots ORDER BY snapshot_id"
        )
    }
    for snapshot_id, item in evidence.by_snapshot.items():
        row = snapshot_rows.get(snapshot_id)
        if row is None:
            raise ProvenanceRepairError(
                "database_snapshot_missing",
                f"数据库缺少已验证 source_snapshot: {snapshot_id}",
            )
        expected = {
            "source_id": item.source_id,
            "repo_path": item.repo_path,
            "source_kind": item.source_kind,
            "source_commit": item.source_commit,
            "content_digest": item.content_digest,
            "source_commit_committed_at": item.source_commit_committed_at,
            "fetched_at": item.fetched_at,
            "remote": item.remote,
            "created_at": item.fetched_at,
            "included_manifest_digest": item.included_manifest_digest,
        }
        values = _missing_values(
            "source_snapshots",
            snapshot_id,
            row,
            expected,
            allow_legacy={"source_kind": {"file"}}
            if item.source_kind == "file_external"
            else {},
        )
        if values:
            updates.append(
                _RowUpdate("source_snapshots", "snapshot_id", snapshot_id, values)
            )

    for snapshot_id, row in snapshot_rows.items():
        repo_path = str(row["repo_path"] or "")
        if snapshot_id not in evidence.by_snapshot and _is_external_repo(repo_path):
            raise ProvenanceRepairError(
                "unknown_database_snapshot",
                f"数据库存在未登记的外部 source_snapshot: {snapshot_id}",
                repo_path=repo_path,
            )

    document_rows = connection.execute(
        "SELECT document_id,snapshot_id,repo_path,file_path,upstream_url,"
        "upstream_url_status,source_commit,source_commit_committed_at,fetched_at "
        "FROM documents ORDER BY document_id"
    )
    for row in document_rows:
        item = _evidence_for_row(row, evidence, object_type="document")
        if item is None:
            continue
        file_path = _verified_file_path(row, item, object_type="document")
        upstream = _object_upstream_url(item, file_path)
        expected = {
            "snapshot_id": item.snapshot_id,
            "upstream_url": upstream,
            "upstream_url_status": "resolved",
            "source_commit": item.source_commit,
            "source_commit_committed_at": item.source_commit_committed_at,
            "fetched_at": item.fetched_at,
        }
        values = _missing_values(
            "documents",
            str(row["document_id"]),
            row,
            expected,
            allow_legacy={"upstream_url_status": {"missing", "pending_admin"}},
        )
        if values:
            updates.append(
                _RowUpdate("documents", "document_id", str(row["document_id"]), values)
            )

    symbol_rows = connection.execute(
        "SELECT symbol_id,snapshot_id,repo_path,file_path,upstream_url "
        "FROM symbols ORDER BY symbol_id"
    )
    for row in symbol_rows:
        item = _evidence_for_row(row, evidence, object_type="symbol")
        if item is None:
            continue
        file_path = _verified_file_path(row, item, object_type="symbol")
        upstream = _object_upstream_url(item, file_path)
        values = _missing_values(
            "symbols",
            str(row["symbol_id"]),
            row,
            {"snapshot_id": item.snapshot_id, "upstream_url": upstream},
        )
        if values:
            updates.append(
                _RowUpdate("symbols", "symbol_id", str(row["symbol_id"]), values)
            )

    updates.sort(key=lambda item: (item.table, item.key, item.values))
    immutable = _immutable_digest(connection)
    signature = hash_parts(
        "provenance-repair-plan-1.0.0",
        schema_version,
        evidence.digest,
        immutable,
        [item.payload() for item in updates],
    )
    return _RepairPlan(schema_version, tuple(updates), immutable, signature)


def _evidence_for_row(
    row: sqlite3.Row, evidence: _EvidenceSet, *, object_type: str
) -> SourceEvidence | None:
    repo_path = str(row["repo_path"] or "")
    if not repo_path or repo_path.startswith("manual/"):
        return None
    candidates = evidence.by_repo.get(repo_path)
    if not candidates:
        raise ProvenanceRepairError(
            "unknown_external_source",
            f"{object_type} {row[0]} 使用未登记的外部来源 {repo_path!r}",
            object_type=object_type,
            object_id=row[0],
            repo_path=repo_path,
        )
    snapshot_id = row["snapshot_id"]
    if snapshot_id:
        item = evidence.by_snapshot.get(str(snapshot_id))
        if item is None or item.repo_path != repo_path:
            raise ProvenanceRepairError(
                "row_snapshot_conflict",
                f"{object_type} {row[0]} 的 snapshot_id 与 repo_path 不一致",
                snapshot_id=snapshot_id,
                repo_path=repo_path,
            )
        return item
    if len(candidates) != 1:
        raise ProvenanceRepairError(
            "row_snapshot_ambiguous",
            f"{object_type} {row[0]} 缺少 snapshot_id，且来源存在多个快照",
            repo_path=repo_path,
            snapshots=[item.snapshot_id for item in candidates],
        )
    return candidates[0]


def _verified_file_path(
    row: sqlite3.Row, item: SourceEvidence, *, object_type: str
) -> str:
    file_path = _normalize_relpath(str(row["file_path"] or ""))
    if file_path not in item.included_paths:
        raise ProvenanceRepairError(
            "file_not_in_snapshot",
            f"{object_type} {row[0]} 的文件不在冻结快照 included manifest 中",
            snapshot_id=item.snapshot_id,
            file_path=file_path,
        )
    return file_path


def _missing_values(
    table: str,
    key: str,
    row: sqlite3.Row,
    expected: Mapping[str, Any],
    *,
    allow_legacy: Mapping[str, set[Any]] | None = None,
) -> tuple[tuple[str, Any], ...]:
    changes: list[tuple[str, Any]] = []
    legacy = allow_legacy or {}
    for field, wanted in expected.items():
        current = row[field]
        if wanted is None:
            if current is not None:
                raise ProvenanceRepairError(
                    "provenance_conflict",
                    f"{table}.{field} 已有不可验证的非空值",
                    table=table,
                    key=key,
                    field=field,
                    current=current,
                    expected=None,
                )
            continue
        if current is None or current == "":
            changes.append((field, wanted))
            continue
        if field.endswith("_at") and _same_timestamp(str(current), str(wanted)):
            continue
        if str(current) == str(wanted):
            continue
        if current in legacy.get(field, set()):
            changes.append((field, wanted))
            continue
        raise ProvenanceRepairError(
            "provenance_conflict",
            f"{table}.{field} 与已验证证据冲突",
            table=table,
            key=key,
            field=field,
            current=current,
            expected=wanted,
        )
    return tuple(sorted(changes))


def _apply_updates(
    connection: sqlite3.Connection, updates: Iterable[_RowUpdate]
) -> None:
    for update in updates:
        assignments = ",".join(f"{field}=?" for field, _ in update.values)
        values = [value for _, value in update.values]
        cursor = connection.execute(
            f"UPDATE {update.table} SET {assignments} WHERE {update.key_column}=?",
            (*values, update.key),
        )
        if cursor.rowcount != 1:
            raise ProvenanceRepairError(
                "update_target_changed",
                f"修复目标在事务中消失: {update.table}/{update.key}",
            )


def _write_audit(
    connection: sqlite3.Connection,
    actor: str,
    evidence: _EvidenceSet,
    plan: _RepairPlan,
) -> str:
    event_id = "audit-" + hash_parts(
        "provenance_repair",
        evidence.digest,
        plan.signature,
        length=24,
    )
    occurred_at = datetime.now(UTC).isoformat()
    before = {
        "schema_version": plan.schema_version,
        "immutable_digest": plan.immutable_digest,
        "planned_rows": plan.row_counts,
        "planned_fields": plan.field_counts,
    }
    after = {
        "evidence_digest": evidence.digest,
        "plan_signature": plan.signature,
        "immutable_digest": plan.immutable_digest,
        "applied_rows": plan.row_counts,
        "verified_file_assets_sha256": {
            item.source_id: dict(item.asset_sha256)
            for item in sorted(
                evidence.by_snapshot.values(), key=lambda value: value.source_id
            )
            if item.asset_sha256
        },
    }
    connection.execute(
        "INSERT INTO audit_events(event_id,actor,action,object_type,object_id,"
        "before_json,after_json,result,related_run,occurred_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            event_id,
            actor,
            "knowledge.provenance_repaired",
            "knowledge_provenance",
            "provenance:" + evidence.digest[:24],
            json.dumps(before, ensure_ascii=False, sort_keys=True),
            json.dumps(after, ensure_ascii=False, sort_keys=True),
            "ok",
            "provenance-repair:" + evidence.digest,
            occurred_at,
        ),
    )
    return event_id


def _immutable_digest(connection: sqlite3.Connection) -> str:
    digest = hashlib.sha256()
    queries = (
        (
            "documents",
            (
                "SELECT document_id,revision_id,title,raw_hash,normalized_hash,snapshot_url "
                "FROM documents ORDER BY document_id"
            ),
        ),
        (
            "chunks",
            (
                "SELECT chunk_id,document_id,revision_id,text,embed_text,content_hash,snapshot_url "
                "FROM chunks ORDER BY chunk_id"
            ),
        ),
        (
            "symbols",
            (
                "SELECT symbol_id,name,qualified_name,signature,description,snapshot_url "
                "FROM symbols ORDER BY symbol_id"
            ),
        ),
    )
    for label, query in queries:
        digest.update(label.encode("utf-8"))
        for row in connection.execute(query):
            digest.update(
                json.dumps(list(row), ensure_ascii=True, separators=(",", ":")).encode(
                    "ascii"
                )
            )
            digest.update(b"\n")
    return digest.hexdigest()


def _backup_database(db_path: str, backup_dir: str) -> str:
    root = os.path.abspath(backup_dir)
    os.makedirs(root, exist_ok=True)
    size = os.path.getsize(db_path)
    required = max(size + 16 * 1024 * 1024, int(size * 1.10))
    free = shutil.disk_usage(root).free
    if free < required:
        raise ProvenanceRepairError(
            "backup_disk_space",
            "provenance 修复备份空间不足",
            required=required,
            available=free,
        )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    target = os.path.join(
        root, f"{Path(db_path).stem}.before-provenance-repair.{stamp}.db"
    )
    source = sqlite3.connect(db_path, timeout=60)
    backup = sqlite3.connect(target)
    try:
        source.backup(backup)
        backup.commit()
        _require_integrity(backup, stage="backup_write")
    finally:
        backup.close()
        source.close()
    return target


def _schema_version(connection: sqlite3.Connection) -> str:
    try:
        row = connection.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.Error as exc:
        raise ProvenanceRepairError(
            "schema_meta_missing", "目标不是 ArkTS Wiki 知识库"
        ) from exc
    found = str(row[0]) if row else ""
    if found not in _SUPPORTED_SCHEMA_VERSIONS:
        raise ProvenanceRepairError(
            "schema_version_unsupported",
            f"不支持修复 schema {found!r}",
            supported=sorted(_SUPPORTED_SCHEMA_VERSIONS),
        )
    return found


def _require_integrity(connection: sqlite3.Connection, *, stage: str) -> None:
    row = connection.execute("PRAGMA integrity_check").fetchone()
    if not row or row[0] != "ok":
        raise ProvenanceRepairError(
            "integrity_check_failed",
            f"{stage} 阶段数据库完整性检查失败",
            result=list(row) if row else None,
        )


def _load_files_manifest(path: Path) -> tuple[dict[str, str], str]:
    if not path.is_file():
        raise ProvenanceRepairError("files_manifest_missing", f"缺少 {path}")
    included: dict[str, str] = {}
    digest = hashlib.sha256()
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ProvenanceRepairError(
                    "files_manifest_invalid",
                    f"{path}:{line_number} 不是合法 JSON",
                ) from exc
            if row.get("decision") != "included":
                continue
            relpath = _normalize_relpath(str(row.get("path") or ""))
            blob_oid = _required_digest(
                row, "blob_oid", f"{path}:{line_number}", lengths=(40, 64)
            )
            if relpath in included:
                raise ProvenanceRepairError(
                    "files_manifest_duplicate", f"{path} 重复路径 {relpath}"
                )
            included[relpath] = blob_oid
            digest.update(f"{relpath}\0{blob_oid}\n".encode())
    if not included:
        raise ProvenanceRepairError(
            "files_manifest_empty", f"{path} 没有 included 文件"
        )
    return included, digest.hexdigest()


def _load_json(path: str, *, label: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ProvenanceRepairError(
            "evidence_unreadable", f"{label}不可读取: {path}"
        ) from exc
    if not isinstance(value, dict):
        raise ProvenanceRepairError(
            "evidence_invalid", f"{label}必须是 JSON 对象: {path}"
        )
    return value


def _required_text(value: Mapping[str, Any], field: str, label: str) -> str:
    item = value.get(field)
    if not isinstance(item, str) or not item.strip():
        raise ProvenanceRepairError(
            "evidence_field_missing", f"{label} 缺少非空字段 {field}"
        )
    return item.strip()


def _required_digest(
    value: Mapping[str, Any],
    field: str,
    label: str,
    *,
    lengths: tuple[int, ...] = (64,),
) -> str:
    item = _required_text(value, field, label).lower()
    if len(item) not in lengths or any(char not in "0123456789abcdef" for char in item):
        raise ProvenanceRepairError(
            "evidence_digest_invalid", f"{label}.{field} 不是合法十六进制摘要"
        )
    return item


def _validate_digest_text(value: str, label: str) -> str:
    item = value.strip().lower()
    if len(item) != 64 or any(char not in "0123456789abcdef" for char in item):
        raise ProvenanceRepairError(
            "evidence_digest_invalid", f"{label} 不是合法 SHA-256"
        )
    return item


def _required_timestamp(value: Mapping[str, Any], field: str, label: str) -> str:
    item = _required_text(value, field, label)
    _parse_timestamp(item, label=f"{label}.{field}")
    return item


def _parse_timestamp(value: str, *, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ProvenanceRepairError(
            "evidence_timestamp_invalid", f"{label} 不是 ISO-8601 时间"
        ) from exc
    if parsed.tzinfo is None:
        raise ProvenanceRepairError("evidence_timestamp_naive", f"{label} 必须包含时区")
    return parsed.astimezone(UTC)


def _same_timestamp(left: str, right: str) -> bool:
    try:
        return _parse_timestamp(left, label="current") == _parse_timestamp(
            right, label="expected"
        )
    except ProvenanceRepairError:
        return False


def _validate_https_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.hostname.lower() not in _ALLOWED_REMOTE_HOSTS
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ProvenanceRepairError(
            "source_url_invalid",
            "来源 URL 必须是无凭据、无 query/fragment 的受信 HTTPS 地址",
            url=value,
        )
    return value.rstrip("/")


def _normalize_relpath(value: str) -> str:
    candidate = value.replace("\\", "/").strip()
    path = PurePosixPath(candidate)
    if (
        not candidate
        or candidate.startswith("/")
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ProvenanceRepairError(
            "unsafe_source_path", f"来源文件路径不安全: {value!r}"
        )
    return path.as_posix()


def _git_blob_url(remote: str, commit: str | None, file_path: str) -> str:
    if not commit:
        raise ProvenanceRepairError("git_commit_missing", "Git blob URL 缺少 commit")
    base = remote.removesuffix(".git")
    return f"{base}/blob/{commit}/{quote(file_path, safe='/@._-~')}"


def _release_asset_url(release_url: str, file_path: str) -> str:
    """从固定 Gitee release tag 构造无令牌、可稳定引用的附件入口。"""

    parsed = urlsplit(release_url)
    parts = [part for part in parsed.path.split("/") if part]
    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname != "gitee.com"
        or len(parts) != 5
        or parts[2:4] != ["releases", "tag"]
    ):
        raise ProvenanceRepairError(
            "file_release_url_invalid",
            "file_external.upstream_url 必须是固定 Gitee release tag 页",
            url=release_url,
        )
    encoded_prefix = "/".join(quote(part, safe="@._-~") for part in parts[:2])
    encoded_tag = quote(parts[4], safe="@._-~")
    encoded_asset = "/".join(
        quote(part, safe="@._-~") for part in PurePosixPath(file_path).parts
    )
    return (
        f"https://gitee.com/{encoded_prefix}/releases/download/"
        f"{encoded_tag}/{encoded_asset}"
    )


def _object_upstream_url(item: SourceEvidence, file_path: str) -> str:
    if item.source_kind == "git":
        return _git_blob_url(item.remote, item.source_commit, file_path)
    if item.source_kind == "file_external":
        return _release_asset_url(item.remote, file_path)
    raise ProvenanceRepairError(
        "unsupported_evidence_kind", f"不支持的证据类型: {item.source_kind}"
    )


def _safe_source_root(data_root: str, repo_path: str) -> Path:
    root = Path(data_root).resolve()
    source = (root / Path(*PurePosixPath(repo_path).parts)).resolve()
    if not source.is_relative_to(root):
        raise ProvenanceRepairError(
            "unsafe_data_root", f"来源目录逃逸 data root: {source}"
        )
    if not source.is_dir():
        raise ProvenanceRepairError(
            "file_source_root_missing", f"冻结文件来源目录不存在: {source}"
        )
    return source


def _safe_frozen_file(source_root: Path, relpath: str) -> Path:
    candidate = source_root.joinpath(*PurePosixPath(relpath).parts)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ProvenanceRepairError(
            "file_asset_missing", f"冻结附件不存在: {candidate}"
        ) from exc
    if not resolved.is_relative_to(source_root) or not resolved.is_file():
        raise ProvenanceRepairError(
            "unsafe_file_asset", f"冻结附件不是 data root 内普通文件: {resolved}"
        )
    return resolved


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_external_repo(repo_path: str) -> bool:
    return bool(repo_path) and not repo_path.startswith("manual/")


def _read_only_uri(path: str) -> str:
    return f"file:{Path(path).as_posix()}?mode=ro"
