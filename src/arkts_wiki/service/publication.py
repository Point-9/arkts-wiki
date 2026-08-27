"""人工文档的持久发布任务与隔离候选 RuntimeBundle。

本模块是 :mod:`arkts_wiki.service.manual` 与
:class:`arkts_wiki.index.builder.IndexBuilder` 之间的协调层。它刻意不改变两者的
既有同步接口，而是在外围补齐以下保证：

* 批准请求以幂等任务持久化，worker 通过可恢复 lease 领取；
* 活动知识库只作为 SQLite backup 的只读基线，人工 revision 只写候选快照；
* ``IndexBuilder`` 只能写 ``.building/<job>/<attempt>``，不能碰在线 release；
* knowledge/facet/FTS/vector/manifest 成套验证后才允许调用原子激活回调；
* 现有全局门禁失败记为 ``blocked``，绝不把 ``validation_passed`` 伪造成 true。

真正的 RuntimeRouter 交换由调用方通过 ``activate`` 回调注入。没有回调时，服务会
把已验证候选标记为 ``blocked/activation_not_configured``，而不是谎报已经上线。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import shutil
import sqlite3
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from ..identity import hash_parts
from ..index.facets import CHUNK_TERMS_TABLE, FACETS_TABLE, SYMBOL_TERMS_TABLE
from ..knowledge.reconcile import reconcile_store
from ..knowledge.store import KNOWLEDGE_SCHEMA_VERSION, SqliteKnowledgeStore
from ..locks import LockError, RepositoryLock
from .corpus import CorpusPolicy, apply_corpus_projection
from .manual import ManualDocumentService

__all__ = [
    "PUBLICATION_SERVICE_VERSION",
    "PUBLICATION_STATUSES",
    "ManagedBootstrapResult",
    "ManagedCorpusProjectionResult",
    "PublicationConflict",
    "PublicationError",
    "PublicationJob",
    "PublicationService",
    "PublicationValidationError",
]

PUBLICATION_SERVICE_VERSION = "publication-1.0.0"

PUBLICATION_STATUSES = (
    "queued",
    "snapshotting",
    "building",
    "validating",
    "activating",
    "active",
    "failed",
    "blocked",
)

_RUNNING_STATUSES = frozenset({"snapshotting", "building", "validating", "activating"})
_TERMINAL_STATUSES = frozenset({"active", "failed", "blocked"})
_LIFECYCLE_TARGET_STATES = {
    "withdraw": "withdrawn",
    "deprecate": "deprecated",
    "archive": "archived",
    "restore": "published",
}
_RETIRE_ACTIONS = frozenset({"withdraw", "deprecate", "archive"})
_RETIRED_STATES = frozenset({"withdrawn", "deprecated", "archived"})
_RETRYABLE_BLOCKED_CODES = frozenset(
    {
        "activation_not_configured",
        "baseline_digest_mismatch",
        "baseline_parent_mismatch",
        "disk_space",
        "global_release_gate_blocked",
    }
)
_BLOCKING_PUBLICATION_CODES = frozenset(
    _RETRYABLE_BLOCKED_CODES
)
_MIN_SNAPSHOT_FREE_BYTES = 512 * 1024 * 1024
_SNAPSHOT_RESERVE_BYTES = 128 * 1024 * 1024
_PUBLIC_PROJECTION_TABLES = frozenset(
    {
        # Runtime schema/profile facts.
        "schema_meta",
        "analyzer_profiles",
        "chunking_profiles",
        "release_profiles",
        # Public source and immutable provenance facts used by reading/linking.
        "repositories",
        "source_snapshots",
        "file_revisions",
        "document_revisions",
        # Public knowledge and search membership.
        "documents",
        "sections",
        "chunks",
        "symbols",
        "relations",
        "dedup_clusters",
        "dedup_members",
        "dedup_not_merged",
        "tombstones",
        # Minimal projection for the approved manual revision in this release.
        "manual_documents",
        # FTS5 virtual tables and their required shadow tables.
        "chunks_fts",
        "chunks_fts_config",
        "chunks_fts_content",
        "chunks_fts_data",
        "chunks_fts_docsize",
        "chunks_fts_idx",
        "symbols_fts",
        "symbols_fts_config",
        "symbols_fts_content",
        "symbols_fts_data",
        "symbols_fts_docsize",
        "symbols_fts_idx",
    }
)
_PUBLIC_PROJECTION_INDEXES = frozenset(
    {
        "idx_chunks_doc",
        "idx_chunks_hash",
        "idx_document_revisions_doc",
        "idx_documents_cluster",
        "idx_documents_hash",
        "idx_documents_path",
        "idx_documents_translation",
        "idx_file_revisions_path",
        "idx_relations_kind",
        "idx_relations_source",
        "idx_relations_target",
        "idx_sections_doc",
        "idx_symbols_file",
        "idx_symbols_name",
        "idx_symbols_qname",
    }
)
_BUNDLE_ASSETS = (
    "knowledge.db",
    "facets.db",
    "capabilities.json",
    "vectors.npy",
    "vector_ids.json",
)


class PublicationError(RuntimeError):
    """带稳定错误码的发布失败；正文和密钥不得放入 ``context``。"""

    def __init__(
        self,
        stage: str,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        **context: Any,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.retryable = retryable
        self.context = context

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "code": self.code,
            "message": str(self),
            "retryable": self.retryable,
            "context": dict(self.context),
        }


class PublicationConflict(PublicationError):
    """状态或幂等边界冲突。"""


class PublicationValidationError(PublicationError):
    """候选资产不完整或彼此错位。"""


class _Builder(Protocol):
    def build(
        self, db_path: str, work_root: str, *, release_id: str | None = None
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class PublicationJob:
    job_id: str
    idempotency_key: str
    manual_document_id: str
    document_id: str
    revision_id: str
    action: str
    parent_release_id: str
    candidate_release_id: str | None
    rules_fingerprint: str
    requested_by: str
    status: str
    stage: str
    attempts: int
    max_attempts: int
    lease_owner: str | None
    lease_expires_at: str | None
    progress: Mapping[str, Any]
    error_code: str | None
    error_message: str | None
    retryable: bool
    knowledge_digest: str | None
    index_input_digest: str | None
    staging_path: str | None
    created_at: str
    updated_at: str
    started_at: str | None
    finished_at: str | None
    activated_at: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "idempotency_key": self.idempotency_key,
            "manual_document_id": self.manual_document_id,
            "document_id": self.document_id,
            "revision_id": self.revision_id,
            "action": self.action,
            "parent_release_id": self.parent_release_id,
            "candidate_release_id": self.candidate_release_id,
            "rules_fingerprint": self.rules_fingerprint,
            "requested_by": self.requested_by,
            "status": self.status,
            "stage": self.stage,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "lease_owner": self.lease_owner,
            "lease_expires_at": self.lease_expires_at,
            "progress": dict(self.progress),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "retryable": self.retryable,
            "knowledge_digest": self.knowledge_digest,
            "index_input_digest": self.index_input_digest,
            "staging_path": self.staging_path,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "activated_at": self.activated_at,
        }


@dataclass(frozen=True, slots=True)
class ManagedBootstrapResult:
    """A verified first managed RuntimeBundle produced from a legacy baseline.

    ``activated`` only becomes true after the offline registry transaction commits.
    Merely constructing or promoting the immutable bundle never changes the active
    registry pointer.
    """

    bootstrap_id: str
    release_id: str
    parent_release_id: str
    directory: str
    knowledge_digest: str
    index_input_digest: str
    validation_report: Mapping[str, Any]
    activated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "bootstrap_id": self.bootstrap_id,
            "release_id": self.release_id,
            "parent_release_id": self.parent_release_id,
            "directory": self.directory,
            "knowledge_digest": self.knowledge_digest,
            "index_input_digest": self.index_input_digest,
            "validation_report": dict(self.validation_report),
            "activated": self.activated,
        }


@dataclass(frozen=True, slots=True)
class ManagedCorpusProjectionResult:
    """A verified managed successor built from a versioned corpus projection."""

    projection_id: str
    release_id: str
    parent_release_id: str
    directory: str
    knowledge_digest: str
    index_input_digest: str
    corpus_profile: Mapping[str, Any]
    projection_report: Mapping[str, Any]
    validation_report: Mapping[str, Any]
    activated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "projection_id": self.projection_id,
            "release_id": self.release_id,
            "parent_release_id": self.parent_release_id,
            "directory": self.directory,
            "knowledge_digest": self.knowledge_digest,
            "index_input_digest": self.index_input_digest,
            "corpus_profile": dict(self.corpus_profile),
            "projection_report": dict(self.projection_report),
            "validation_report": dict(self.validation_report),
            "activated": self.activated,
        }


@dataclass(frozen=True, slots=True)
class _BundleBuildContext:
    operation_id: str
    operation_kind: str
    parent_release_id: str
    index_input_digest: str
    corpus_profile: Mapping[str, Any] | None = None
    projection_report: Mapping[str, Any] | None = None


_JOB_COLUMNS = tuple(PublicationJob.__dataclass_fields__)
_DB_JOB_COLUMNS = tuple(
    "progress_json" if name == "progress" else name for name in _JOB_COLUMNS
)


class _NoCommitStore:
    """让旧 ``ManualDocumentService._persist`` 参加调用方控制的事务。"""

    def __init__(self, store: SqliteKnowledgeStore) -> None:
        self._store = store

    def commit(self) -> None:
        # PublicationService 在 materialize + reconcile 全部成功后统一 commit。
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


class PublicationService:
    """人工 revision 的持久发布协调器。

    ``control_db_path`` 保存任务和人工草稿；``baseline_db_path`` 是当前完整知识
    视图的 bootstrap 来源。managed release 就绪后，调用方应把后者指向活动 bundle
    中的 ``knowledge.db``。``builder`` 可以是一个 IndexBuilder，也可以是按 job
    生成 builder 的工厂，便于从父 manifest 恢复嵌入档案或在测试中注入 FakeEmbedder。

    ``activate(job, bundle_dir)`` 必须实现完整 RuntimeBundle 的原子交换。回调抛错时
    本服务只记录失败，不修改任务为 active；回调自身也必须遵守“失败保持旧版”。
    """

    def __init__(
        self,
        *,
        control_db_path: str,
        baseline_db_path: str,
        work_root: str,
        manual_service: ManualDocumentService,
        builder: _Builder | Callable[[PublicationJob], _Builder],
        activate: Callable[[PublicationJob, str], None] | None = None,
        lease_seconds: int = 15 * 60,
        max_attempts: int = 3,
        require_vectors: bool = True,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds 必须大于 0")
        if max_attempts <= 0:
            raise ValueError("max_attempts 必须大于 0")
        self._control_db_path = os.path.abspath(control_db_path)
        self._baseline_db_path = os.path.abspath(baseline_db_path)
        self._baseline_lock = threading.RLock()
        self._work_root = os.path.abspath(work_root)
        self._manual = manual_service
        self._builder = builder
        self._activate = activate
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._require_vectors = require_vectors
        self._ensure_schema()

    @property
    def activation_configured(self) -> bool:
        return self._activate is not None

    def bootstrap_managed(
        self,
        *,
        parent_release_id: str,
        requested_by: str,
        rules_fingerprint: str,
        activate: bool = False,
    ) -> ManagedBootstrapResult:
        """Build the first immutable managed RuntimeBundle from a legacy baseline.

        This is deliberately an offline/admin operation, not a synthetic manual
        publication job.  The control database is copied with SQLite's backup API,
        reduced to a public knowledge projection, built under ``.building`` and
        passed through the same asset/gate validator as ordinary publication.  The
        registry pointer is changed only in the final ``BEGIN IMMEDIATE``
        transaction and only when ``activate`` is explicit.
        """

        parent_release_id = parent_release_id.strip()
        requested_by = requested_by.strip()
        rules_fingerprint = rules_fingerprint.strip()
        if not parent_release_id:
            raise PublicationConflict(
                "bootstrap", "missing_parent_release", "managed bootstrap 必须绑定父 release"
            )
        if not requested_by:
            raise PublicationConflict(
                "bootstrap", "missing_actor", "managed bootstrap 必须记录管理员主体"
            )
        if not rules_fingerprint:
            raise PublicationConflict(
                "bootstrap", "missing_rules_fingerprint", "managed bootstrap 必须冻结规则指纹"
            )

        lock = RepositoryLock(
            os.path.join(self._work_root, "locks"),
            "publish-index",
            payload={
                "logical_name": "publish:index",
                "operation": "managed-bootstrap",
                "parent_release_id": parent_release_id,
            },
        )
        try:
            with lock:
                return self._bootstrap_managed_locked(
                    parent_release_id=parent_release_id,
                    requested_by=requested_by,
                    rules_fingerprint=rules_fingerprint,
                    activate=activate,
                )
        except LockError as exc:
            raise PublicationConflict(
                "bootstrap",
                "publish_lock_busy",
                "managed bootstrap 无法取得发布排他锁",
                retryable=True,
            ) from exc

    def _bootstrap_managed_locked(
        self,
        *,
        parent_release_id: str,
        requested_by: str,
        rules_fingerprint: str,
        activate: bool,
    ) -> ManagedBootstrapResult:
        builder = self._resolve_bootstrap_builder()
        with self._baseline_lock:
            baseline_db_path = self._baseline_db_path

        expected_active, parent_digest = self._verify_bootstrap_parent(
            parent_release_id, baseline_db_path
        )
        building_root = os.path.join(self._work_root, "releases", ".building")
        os.makedirs(building_root, exist_ok=True)
        self._check_snapshot_capacity(baseline_db_path, building_root)

        bootstrap_id = "bootstrap-" + hash_parts(
            "managed-runtime-bundle",
            parent_release_id,
            parent_digest,
            _utcnow(),
            str(os.getpid()),
            length=24,
        )
        attempt_root = os.path.join(building_root, bootstrap_id)
        os.makedirs(attempt_root, exist_ok=False)
        candidate_db = os.path.join(attempt_root, "knowledge.db")
        self._sqlite_backup(baseline_db_path, candidate_db)
        self._sanitize_projection(candidate_db)

        index_input_digest = self._index_input_digest(
            candidate_db, rules_fingerprint, builder
        )
        release_id = "rel-" + hash_parts(
            "managed-bootstrap-release", index_input_digest, length=16
        )
        builder_work = os.path.join(attempt_root, "builder-work")
        build_parameters = inspect.signature(builder.build).parameters
        build_options: dict[str, Any] = {"release_id": release_id}
        if "vector_cache_root" in build_parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in build_parameters.values()
        ):
            build_options["vector_cache_root"] = self._work_root
        result = builder.build(candidate_db, builder_work, **build_options)
        bundle_dir = os.path.abspath(str(result.directory))
        if not _is_within(bundle_dir, attempt_root):
            raise PublicationValidationError(
                "building",
                "builder_escaped_staging",
                "managed bootstrap 的 IndexBuilder 输出逃逸 staging",
            )
        if str(result.release_id) != release_id:
            raise PublicationValidationError(
                "building",
                "release_id_not_bound_to_index_input",
                "managed bootstrap release ID 未绑定完整索引输入摘要",
            )
        self._validate_embedding_profile(parent_release_id, result)
        context = _BundleBuildContext(
            operation_id=bootstrap_id,
            operation_kind="managed_bootstrap",
            parent_release_id=parent_release_id,
            index_input_digest=index_input_digest,
        )
        self._package_bundle(
            candidate_db,
            bundle_dir,
            context=context,
            result=result,
        )
        report = self.validate_bundle(bundle_dir, expected_context=context)
        self._finalize_manifest(
            bundle_dir,
            quality_ok=True,
            publishable=bool(result.validation_passed),
            validation_report=report,
        )
        if not bool(result.validation_passed):
            raise PublicationError(
                "validating",
                "global_release_gate_blocked",
                "managed bootstrap 候选完整，但全库发布门禁未通过；registry 未改变",
                retryable=False,
                bootstrap_id=bootstrap_id,
                staging_path=attempt_root,
                blocking_issues=list(getattr(result, "blocking_issues", ()) or ()),
            )

        # Re-read the finalized manifest before promotion.  Quality/publishability
        # are not inferred from the in-memory BuildResult.
        final_report = self.validate_bundle(bundle_dir, expected_context=context)
        manifest = _load_json_file(os.path.join(bundle_dir, "manifest.json"))
        for gate in ("validation_passed", "build_ok", "quality_ok", "publishable"):
            if manifest.get(gate) is not True:
                raise PublicationValidationError(
                    "validating",
                    "bootstrap_gate_incomplete",
                    f"managed bootstrap manifest 的 {gate} 未通过",
                )
        final_dir = self._promote_bundle(bundle_dir, release_id)
        activated = False
        if activate:
            self._activate_bootstrap_registry(
                bootstrap_id=bootstrap_id,
                release_id=release_id,
                parent_release_id=parent_release_id,
                requested_by=requested_by,
                rules_fingerprint=rules_fingerprint,
                final_dir=final_dir,
                report=final_report,
                expected_active=expected_active,
            )
            activated = True

        return ManagedBootstrapResult(
            bootstrap_id=bootstrap_id,
            release_id=release_id,
            parent_release_id=parent_release_id,
            directory=final_dir,
            knowledge_digest=str(manifest.get("knowledge_digest") or ""),
            index_input_digest=index_input_digest,
            validation_report=final_report,
            activated=activated,
        )

    def project_corpus_managed(
        self,
        *,
        parent_release_id: str,
        requested_by: str,
        rules_fingerprint: str,
        corpus_profile: Mapping[str, Any],
        candidate_refresh: Callable[[str, str], Mapping[str, Any]] | None = None,
        activate: bool = False,
    ) -> ManagedCorpusProjectionResult:
        """Build a filtered successor from the current managed RuntimeBundle.

        The active bundle and the authoring/control database are never modified.
        Activation is an explicit compare-and-swap registry transaction after the
        complete successor has passed the same gates as a manual publication.
        """

        parent_release_id = parent_release_id.strip()
        requested_by = requested_by.strip()
        rules_fingerprint = rules_fingerprint.strip()
        if not parent_release_id:
            raise PublicationConflict(
                "corpus_projection",
                "missing_parent_release",
                "语料投影必须显式绑定 managed 父 release",
            )
        if not requested_by:
            raise PublicationConflict(
                "corpus_projection",
                "missing_actor",
                "语料投影必须记录管理员主体",
            )
        if not rules_fingerprint:
            raise PublicationConflict(
                "corpus_projection",
                "missing_rules_fingerprint",
                "语料投影必须冻结规则指纹",
            )
        policy = CorpusPolicy.from_mapping(corpus_profile)

        lock = RepositoryLock(
            os.path.join(self._work_root, "locks"),
            "publish-index",
            payload={
                "logical_name": "publish:index",
                "operation": (
                    "managed-corpus-refresh"
                    if candidate_refresh is not None
                    else "managed-corpus-projection"
                ),
                "parent_release_id": parent_release_id,
                "corpus_profile": policy.fingerprint,
            },
        )
        try:
            with lock:
                return self._project_corpus_managed_locked(
                    parent_release_id=parent_release_id,
                    requested_by=requested_by,
                    rules_fingerprint=rules_fingerprint,
                    policy=policy,
                    candidate_refresh=candidate_refresh,
                    activate=activate,
                )
        except LockError as exc:
            raise PublicationConflict(
                "corpus_projection",
                "publish_lock_busy",
                "语料投影无法取得发布排他锁",
                retryable=True,
            ) from exc

    def _project_corpus_managed_locked(
        self,
        *,
        parent_release_id: str,
        requested_by: str,
        rules_fingerprint: str,
        policy: CorpusPolicy,
        candidate_refresh: Callable[[str, str], Mapping[str, Any]] | None,
        activate: bool,
    ) -> ManagedCorpusProjectionResult:
        builder = self._resolve_bootstrap_builder()
        with self._baseline_lock:
            baseline_db_path = self._baseline_db_path
        expected_active, parent_digest = self._verify_managed_projection_parent(
            parent_release_id, baseline_db_path
        )

        building_root = os.path.join(self._work_root, "releases", ".building")
        os.makedirs(building_root, exist_ok=True)
        self._check_snapshot_capacity(baseline_db_path, building_root)
        projection_id = "projection-" + hash_parts(
            "managed-corpus-projection",
            parent_release_id,
            parent_digest,
            policy.fingerprint,
            _utcnow(),
            str(os.getpid()),
            length=24,
        )
        attempt_root = os.path.join(building_root, projection_id)
        os.makedirs(attempt_root, exist_ok=False)
        candidate_db = os.path.join(attempt_root, "knowledge.db")
        self._sqlite_backup(baseline_db_path, candidate_db)
        self._sanitize_projection(candidate_db)
        refresh_report: dict[str, Any] | None = None
        if candidate_refresh is not None:
            refresh_work = os.path.join(attempt_root, "ingest-work")
            try:
                refresh_report = dict(candidate_refresh(candidate_db, refresh_work))
            except PublicationError:
                raise
            except Exception as exc:
                raise PublicationValidationError(
                    "refreshing",
                    str(getattr(exc, "code", "corpus_refresh_failed")),
                    str(exc) or "全量中文候选摄取失败",
                    refresh_context=dict(getattr(exc, "context", {}) or {}),
                    staging_path=attempt_root,
                ) from exc
            self._sanitize_refresh_runtime_metadata(candidate_db)
        projection = apply_corpus_projection(candidate_db, policy)
        projection_report = (
            projection.to_dict() if hasattr(projection, "to_dict") else dict(projection)
        )
        if refresh_report is not None:
            projection_report["source_refresh"] = refresh_report

        index_input_digest = self._index_input_digest(
            candidate_db, rules_fingerprint, builder
        )
        release_id = "rel-" + hash_parts(
            "managed-corpus-projection-release", index_input_digest, length=16
        )
        builder_work = os.path.join(attempt_root, "builder-work")
        build_parameters = inspect.signature(builder.build).parameters
        build_options: dict[str, Any] = {"release_id": release_id}
        if "vector_cache_root" in build_parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in build_parameters.values()
        ):
            build_options["vector_cache_root"] = self._work_root
        result = builder.build(candidate_db, builder_work, **build_options)
        bundle_dir = os.path.abspath(str(result.directory))
        if not _is_within(bundle_dir, attempt_root):
            raise PublicationValidationError(
                "building",
                "builder_escaped_staging",
                "语料投影的 IndexBuilder 输出逃逸 staging",
            )
        if str(result.release_id) != release_id:
            raise PublicationValidationError(
                "building",
                "release_id_not_bound_to_index_input",
                "语料投影 release ID 未绑定完整索引输入摘要",
            )
        self._validate_embedding_profile(parent_release_id, result)
        context = _BundleBuildContext(
            operation_id=projection_id,
            # Source refresh is a stricter input stage of the existing corpus
            # projection contract.  Keeping this operation kind preserves all
            # manifest, validation and activation invariants; the nested
            # source_refresh report identifies the extra stage durably.
            operation_kind="corpus_projection",
            parent_release_id=parent_release_id,
            index_input_digest=index_input_digest,
            corpus_profile=policy.to_dict(),
            projection_report=projection_report,
        )
        self._package_bundle(candidate_db, bundle_dir, context=context, result=result)
        report = self.validate_bundle(bundle_dir, expected_context=context)
        self._finalize_manifest(
            bundle_dir,
            quality_ok=True,
            publishable=bool(result.validation_passed),
            validation_report=report,
        )
        if not bool(result.validation_passed):
            raise PublicationError(
                "validating",
                "global_release_gate_blocked",
                "语料投影候选完整，但全库发布门禁未通过；registry 未改变",
                retryable=False,
                projection_id=projection_id,
                staging_path=attempt_root,
                blocking_issues=list(getattr(result, "blocking_issues", ()) or ()),
            )

        final_report = self.validate_bundle(bundle_dir, expected_context=context)
        manifest = _load_json_file(os.path.join(bundle_dir, "manifest.json"))
        for gate in ("validation_passed", "build_ok", "quality_ok", "publishable"):
            if manifest.get(gate) is not True:
                raise PublicationValidationError(
                    "validating",
                    "corpus_projection_gate_incomplete",
                    f"语料投影 manifest 的 {gate} 未通过",
                )
        final_dir = self._promote_bundle(bundle_dir, release_id)
        # A build-only run can be repeated with ``activate=True``.  In that case
        # promotion reuses the byte-identical immutable bundle, whose original
        # operation ID is the durable audit identity.
        promoted_manifest = _load_json_file(os.path.join(final_dir, "manifest.json"))
        if promoted_manifest.get("corpus_profile") != policy.to_dict():
            raise PublicationValidationError(
                "activating",
                "promoted_corpus_profile_mismatch",
                "已提升的同名 release 使用了不同语料策略",
            )
        projection_id = str(
            promoted_manifest.get("corpus_projection_id") or projection_id
        )
        projection_report = dict(
            promoted_manifest.get("corpus_projection_report") or projection_report
        )
        manifest = promoted_manifest
        activated = False
        if activate:
            self._activate_corpus_projection_registry(
                projection_id=projection_id,
                release_id=release_id,
                parent_release_id=parent_release_id,
                requested_by=requested_by,
                rules_fingerprint=rules_fingerprint,
                final_dir=final_dir,
                report=final_report,
                expected_active=expected_active,
                policy=policy,
                projection_report=projection_report,
            )
            activated = True

        return ManagedCorpusProjectionResult(
            projection_id=projection_id,
            release_id=release_id,
            parent_release_id=parent_release_id,
            directory=final_dir,
            knowledge_digest=str(manifest.get("knowledge_digest") or ""),
            index_input_digest=index_input_digest,
            corpus_profile=policy.to_dict(),
            projection_report=projection_report,
            validation_report=final_report,
            activated=activated,
        )

    def set_baseline_db_path(self, path: str) -> str:
        """更新后续任务的 managed knowledge 基线。

        已领取任务的 parent/baseline 不得在构建中途漂移，因此存在 running job 时
        明确拒绝。queued job 尚未取得高水位，可以使用新激活 bundle 作为基线。
        """
        resolved = os.path.abspath(path)
        if not os.path.isfile(resolved):
            raise PublicationConflict(
                "baseline",
                "baseline_missing",
                f"候选发布基线不存在: {resolved}",
            )
        try:
            connection = sqlite3.connect(
                f"file:{Path(resolved).as_posix()}?mode=ro", uri=True, timeout=30
            )
            try:
                row = connection.execute(
                    "SELECT value FROM schema_meta WHERE key='schema_version'"
                ).fetchone()
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise PublicationConflict(
                "baseline",
                "baseline_invalid",
                "候选发布基线不是可读取的知识数据库",
            ) from exc
        found = row[0] if row else None
        if found != KNOWLEDGE_SCHEMA_VERSION:
            raise PublicationConflict(
                "baseline",
                "baseline_schema_mismatch",
                "候选发布基线 schema 版本不匹配",
                expected=KNOWLEDGE_SCHEMA_VERSION,
                found=found,
            )
        with self._baseline_lock, self._connect() as control:
            placeholders = ",".join("?" for _ in _RUNNING_STATUSES)
            running = control.execute(
                f"SELECT job_id FROM publication_jobs WHERE status IN ({placeholders}) "
                "LIMIT 1",
                tuple(sorted(_RUNNING_STATUSES)),
            ).fetchone()
            if running is not None:
                raise PublicationConflict(
                    "baseline",
                    "baseline_update_while_running",
                    "存在运行中的发布任务，不能切换知识基线",
                    job_id=running["job_id"],
                )
            self._baseline_db_path = resolved
        return resolved

    def is_active_member(self, document_id: str, revision_id: str) -> bool:
        """Return membership from the current complete knowledge bundle itself."""
        if not document_id or not revision_id:
            return False
        with self._baseline_lock:
            baseline = self._baseline_db_path
            with self._connect() as control:
                active = control.execute(
                    "SELECT release_id FROM index_releases WHERE is_active=1 "
                    "ORDER BY activated_at DESC,release_id LIMIT 1"
                ).fetchone()
            if active is not None:
                registered = os.path.join(
                    self._work_root,
                    "releases",
                    str(active["release_id"]),
                    "knowledge.db",
                )
                if os.path.isfile(registered):
                    baseline = registered
            if not os.path.isfile(baseline):
                return False
            connection = sqlite3.connect(
                f"file:{Path(baseline).as_posix()}?mode=ro",
                uri=True,
                timeout=30,
            )
            try:
                row = connection.execute(
                    "SELECT 1 FROM documents AS d WHERE d.document_id=? "
                    "AND d.revision_id=? AND d.lifecycle_state='published' "
                    "AND EXISTS(SELECT 1 FROM chunks AS c "
                    "WHERE c.document_id=d.document_id AND c.revision_id=d.revision_id) "
                    "LIMIT 1",
                    (document_id, revision_id),
                ).fetchone()
            finally:
                connection.close()
        return row is not None

    # ------------------------------------------------------------------
    # 批准请求 / 读取
    # ------------------------------------------------------------------

    def request_publish(
        self,
        manual_document_id: str,
        *,
        requested_by: str,
        parent_release_id: str,
        rules_fingerprint: str,
        authorization_decision: str,
        authorization_basis: str,
    ) -> PublicationJob:
        """原子写入批准事实与唯一 outbox job；相同请求返回原任务。"""
        if not requested_by:
            raise PublicationConflict(
                "approval", "missing_actor", "批准请求必须记录服务端认证主体"
            )
        if not parent_release_id:
            raise PublicationConflict(
                "approval", "missing_parent_release", "发布任务必须绑定父 release"
            )
        if authorization_decision != "approved" or not authorization_basis.strip():
            raise PublicationConflict(
                "approval",
                "authorization_not_approved",
                "发布必须有服务端批准的授权决定与依据",
            )

        now = _utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT document_id, revision_history_json FROM manual_documents "
                "WHERE manual_document_id = ?",
                (manual_document_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise PublicationConflict(
                    "approval",
                    "manual_document_not_found",
                    f"人工文档不存在: {manual_document_id}",
                )
            history = _decode_json(row["revision_history_json"], {})
            current = history.get("current") or {}
            revision_id = str(current.get("revision_id") or "")
            if current.get("state") != "in_review" or not revision_id:
                connection.rollback()
                raise PublicationConflict(
                    "approval",
                    "not_in_review",
                    f"当前状态为 {current.get('state') or 'draft'}，不能批准发布",
                )

            key = hash_parts(
                "manual_publication",
                manual_document_id,
                revision_id,
                "publish",
                parent_release_id,
                rules_fingerprint,
                length=32,
            )
            existing = connection.execute(
                "SELECT * FROM publication_jobs WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if existing is not None:
                connection.commit()
                return _job_from_row(existing)

            other = connection.execute(
                "SELECT job_id FROM manual_publications "
                "WHERE manual_document_id = ? AND revision_id = ?",
                (manual_document_id, revision_id),
            ).fetchone()
            if other is not None:
                connection.rollback()
                raise PublicationConflict(
                    "approval",
                    "revision_already_queued",
                    "同一人工 revision 已绑定另一发布任务",
                    existing_job_id=other["job_id"],
                )

            job_id = "publish-job-" + hash_parts("publish-job", key, length=24)
            metadata = dict(current.get("metadata") or {})
            previous_authorization = metadata.get("authorization")
            metadata["authorization"] = "approved"
            current["metadata"] = metadata
            current["state"] = "in_review"
            history["current"] = current
            history.setdefault("history", []).append(
                {
                    "revision_id": revision_id,
                    "content_hash": current.get("content_hash"),
                    "state": "in_review",
                    "action": "publish_requested",
                    "actor": requested_by,
                    "at": now,
                    "note": "授权审批通过，已排队构建候选 release",
                    "authorization_basis": authorization_basis.strip(),
                }
            )
            values = (
                job_id,
                key,
                manual_document_id,
                row["document_id"],
                revision_id,
                "publish",
                parent_release_id,
                rules_fingerprint,
                requested_by,
                "queued",
                "queued",
                self._max_attempts,
                "{}",
                now,
                now,
            )
            connection.execute(
                "INSERT INTO publication_jobs("
                "job_id,idempotency_key,manual_document_id,document_id,revision_id,"
                "action,parent_release_id,rules_fingerprint,requested_by,status,stage,"
                "max_attempts,progress_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                values,
            )
            connection.execute(
                "INSERT INTO manual_publications("
                "manual_document_id,revision_id,document_id,job_id,status,"
                "parent_release_id,approved_by,approved_at,authorization_decision,"
                "authorization_basis,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    manual_document_id,
                    revision_id,
                    row["document_id"],
                    job_id,
                    "queued",
                    parent_release_id,
                    requested_by,
                    now,
                    authorization_decision,
                    authorization_basis.strip(),
                    now,
                    now,
                ),
            )
            connection.execute(
                "UPDATE manual_documents SET authorization='approved',reviewer=?,"
                "revision_history_json=?,edited_at=COALESCE(edited_at,?) "
                "WHERE manual_document_id=?",
                (
                    requested_by,
                    json.dumps(history, ensure_ascii=False),
                    now,
                    manual_document_id,
                ),
            )
            connection.execute(
                "INSERT INTO audit_events(event_id,actor,action,object_type,object_id,"
                "before_json,after_json,result,related_run,occurred_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "audit-"
                    + hash_parts("manual_publish_requested", job_id, length=24),
                    requested_by,
                    "manual_document.publish_requested",
                    "manual_document",
                    manual_document_id,
                    json.dumps(
                        {
                            "state": "in_review",
                            "revision_id": revision_id,
                            "authorization": previous_authorization,
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "state": "in_review",
                            "revision_id": revision_id,
                            "authorization": "approved",
                            "job_id": job_id,
                        },
                        ensure_ascii=False,
                    ),
                    "accepted",
                    job_id,
                    now,
                ),
            )
            connection.commit()
        return self.get_job(job_id)

    enqueue_publish = request_publish

    def request_lifecycle(
        self,
        manual_document_id: str,
        *,
        action: str,
        requested_by: str,
        parent_release_id: str,
        rules_fingerprint: str,
        note: str = "",
    ) -> PublicationJob:
        """Queue a release-bound retire/restore operation without mutating online data.

        The manual state remains unchanged until the candidate bundle is validated and
        activated.  The request history, audit row, durable job and publication pointer
        are committed in one control-database transaction.
        """
        target_state = _LIFECYCLE_TARGET_STATES.get(action)
        if target_state is None:
            raise PublicationConflict(
                "lifecycle",
                "invalid_lifecycle_action",
                f"Unsupported manual lifecycle action: {action}",
                action=action,
            )
        if not requested_by:
            raise PublicationConflict(
                "lifecycle", "missing_actor", "Lifecycle requests require an actor"
            )
        if not parent_release_id:
            raise PublicationConflict(
                "lifecycle",
                "missing_parent_release",
                "Lifecycle requests must be bound to the active parent release",
            )

        now = _utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT document_id,revision_history_json FROM manual_documents "
                "WHERE manual_document_id=?",
                (manual_document_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise PublicationConflict(
                    "lifecycle",
                    "manual_document_not_found",
                    f"Manual document does not exist: {manual_document_id}",
                )

            history = _decode_json(row["revision_history_json"], {})
            current = dict(history.get("current") or {})
            revision_id = str(current.get("revision_id") or "")
            source_state = str(current.get("state") or "draft")
            valid_source = (
                source_state == "published"
                if action in _RETIRE_ACTIONS
                else source_state in _RETIRED_STATES
            )
            if not revision_id or not valid_source:
                connection.rollback()
                raise PublicationConflict(
                    "lifecycle",
                    "invalid_manual_transition",
                    f"Manual document cannot perform {action} from {source_state}",
                    before=source_state,
                    requested=target_state,
                )

            key = hash_parts(
                "manual_publication",
                manual_document_id,
                revision_id,
                action,
                parent_release_id,
                rules_fingerprint,
                length=32,
            )
            existing = connection.execute(
                "SELECT * FROM publication_jobs WHERE idempotency_key=?", (key,)
            ).fetchone()
            if existing is not None:
                connection.commit()
                return _job_from_row(existing)

            placeholders = ",".join("?" for _ in ("queued", *_RUNNING_STATUSES))
            active_job = connection.execute(
                "SELECT job_id,action FROM publication_jobs "
                f"WHERE manual_document_id=? AND status IN ({placeholders}) LIMIT 1",
                (manual_document_id, "queued", *sorted(_RUNNING_STATUSES)),
            ).fetchone()
            if active_job is not None:
                connection.rollback()
                raise PublicationConflict(
                    "lifecycle",
                    "lifecycle_already_queued",
                    "This manual document already has a pending publication job",
                    existing_job_id=active_job["job_id"],
                    existing_action=active_job["action"],
                )

            publication = connection.execute(
                "SELECT * FROM manual_publications "
                "WHERE manual_document_id=? AND revision_id=?",
                (manual_document_id, revision_id),
            ).fetchone()
            if publication is None:
                connection.rollback()
                raise PublicationConflict(
                    "lifecycle",
                    "active_publication_missing",
                    "The active manual revision has no managed publication record",
                )

            job_id = "lifecycle-job-" + hash_parts("lifecycle-job", key, length=24)
            connection.execute(
                "INSERT INTO publication_jobs("
                "job_id,idempotency_key,manual_document_id,document_id,revision_id,"
                "action,parent_release_id,rules_fingerprint,requested_by,status,stage,"
                "max_attempts,progress_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    key,
                    manual_document_id,
                    row["document_id"],
                    revision_id,
                    action,
                    parent_release_id,
                    rules_fingerprint,
                    requested_by,
                    "queued",
                    "queued",
                    self._max_attempts,
                    "{}",
                    now,
                    now,
                ),
            )
            connection.execute(
                "UPDATE manual_publications SET job_id=?,status='queued',"
                "parent_release_id=?,candidate_release_id=NULL,activated_at=NULL,"
                "updated_at=? WHERE manual_document_id=? AND revision_id=?",
                (
                    job_id,
                    parent_release_id,
                    now,
                    manual_document_id,
                    revision_id,
                ),
            )
            history["current"] = current
            history.setdefault("history", []).append(
                {
                    "revision_id": revision_id,
                    "content_hash": current.get("content_hash"),
                    "state": source_state,
                    "action": f"{action}_requested",
                    "actor": requested_by,
                    "at": now,
                    "note": note,
                    "requested_state": target_state,
                    "job_id": job_id,
                }
            )
            connection.execute(
                "UPDATE manual_documents SET revision_history_json=? "
                "WHERE manual_document_id=?",
                (json.dumps(history, ensure_ascii=False), manual_document_id),
            )
            connection.execute(
                "INSERT INTO audit_events(event_id,actor,action,object_type,object_id,"
                "before_json,after_json,result,related_run,occurred_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "audit-"
                    + hash_parts(f"manual_{action}_requested", job_id, length=24),
                    requested_by,
                    f"manual_document.{action}_requested",
                    "manual_document",
                    manual_document_id,
                    json.dumps(
                        {"state": source_state, "revision_id": revision_id},
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "state": source_state,
                            "requested_state": target_state,
                            "revision_id": revision_id,
                            "job_id": job_id,
                        },
                        ensure_ascii=False,
                    ),
                    "accepted",
                    job_id,
                    now,
                ),
            )
            connection.commit()
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> PublicationJob:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM publication_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise PublicationConflict(
                "job", "publication_job_not_found", f"发布任务不存在: {job_id}"
            )
        return _job_from_row(row)

    def list_jobs(
        self,
        *,
        manual_document_id: str | None = None,
        limit: int = 100,
    ) -> list[PublicationJob]:
        safe_limit = max(1, min(int(limit), 500))
        sql = "SELECT * FROM publication_jobs"
        params: list[Any] = []
        if manual_document_id:
            sql += " WHERE manual_document_id = ?"
            params.append(manual_document_id)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(safe_limit)
        with self._connect() as connection:
            return [
                _job_from_row(row)
                for row in connection.execute(sql, tuple(params)).fetchall()
            ]

    def recover_committed_activations(self) -> list[PublicationJob]:
        """Finish control-plane bookkeeping after a committed runtime swap.

        The activation callback commits ``index_releases`` together with the runtime
        exchange.  A process crash immediately afterwards can leave the publication
        job at ``activating``.  On restart, only a candidate that is already the
        registry's active release is eligible; the callback must never run twice.
        """
        lock = RepositoryLock(
            os.path.join(self._work_root, "locks"),
            "publish-index",
            payload={"logical_name": "publish:index", "operation": "recover"},
        )
        try:
            with lock:
                with self._connect() as connection:
                    rows = connection.execute(
                        "SELECT j.job_id FROM publication_jobs AS j "
                        "JOIN index_releases AS r "
                        "ON r.release_id=j.candidate_release_id "
                        "WHERE j.status='activating' AND r.is_active=1 "
                        "ORDER BY j.created_at,j.job_id"
                    ).fetchall()

                recovered: list[PublicationJob] = []
                for row in rows:
                    job = self.get_job(row["job_id"])
                    release_id = str(job.candidate_release_id or "")
                    final_dir = os.path.abspath(
                        os.path.join(self._work_root, "releases", release_id)
                    )
                    if not release_id or (
                        job.staging_path
                        and os.path.abspath(job.staging_path) != final_dir
                    ):
                        raise PublicationValidationError(
                            "activating",
                            "recovery_path_mismatch",
                            "Committed publication recovery path does not match its release",
                            job_id=job.job_id,
                            release_id=release_id,
                        )
                    manifest = _load_json_file(os.path.join(final_dir, "manifest.json"))
                    if not bool(manifest.get("quality_ok")) or not bool(
                        manifest.get("publishable")
                    ):
                        raise PublicationValidationError(
                            "activating",
                            "recovery_bundle_not_publishable",
                            "Registry points to a candidate without a publishable manifest",
                            job_id=job.job_id,
                            release_id=release_id,
                        )
                    report = self.validate_bundle(final_dir, expected_job=job)
                    recovered.append(
                        self._complete(job.job_id, release_id, final_dir, report)
                    )
                return recovered
        except LockError as exc:
            raise PublicationConflict(
                "activating",
                "publish_lock_busy",
                "Publication recovery could not acquire the release lock",
                retryable=True,
            ) from exc

    def _registry_release_is_active(self, release_id: str) -> bool:
        if not release_id:
            return False
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM index_releases WHERE release_id=? AND is_active=1",
                (release_id,),
            ).fetchone()
        return row is not None

    def _mark_activation_completion_pending(
        self,
        job_id: str,
        release_id: str,
        final_dir: str,
        error: Exception,
    ) -> PublicationJob:
        now = _utcnow()
        diagnostic = f"{type(error).__name__}: {error}"[:1000]
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status,manual_document_id,requested_by FROM publication_jobs "
                "WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise PublicationConflict(
                    "activating",
                    "publication_job_not_found",
                    f"Publication job does not exist: {job_id}",
                )
            if row["status"] == "active":
                connection.commit()
                return self.get_job(job_id)
            cursor = connection.execute(
                "UPDATE publication_jobs SET status='activating',stage='committed',"
                "candidate_release_id=?,staging_path=?,error_code=?,error_message=?,"
                "retryable=0,lease_owner=NULL,lease_expires_at=NULL,finished_at=NULL,"
                "progress_json=?,updated_at=? WHERE job_id=? AND status='activating'",
                (
                    release_id,
                    final_dir,
                    "activation_completion_pending",
                    diagnostic,
                    json.dumps(
                        {
                            "step": "control_completion_pending",
                            "registry_committed": True,
                            "release_id": release_id,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    now,
                    job_id,
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise PublicationConflict(
                    "activating",
                    "activation_state_changed",
                    "Publication state changed while recording committed activation",
                    job_id=job_id,
                )
            connection.execute(
                "UPDATE manual_publications SET status='activating',"
                "candidate_release_id=?,updated_at=? WHERE job_id=?",
                (release_id, now, job_id),
            )
            connection.execute(
                "INSERT OR IGNORE INTO audit_events(event_id,actor,action,object_type,"
                "object_id,before_json,after_json,result,related_run,occurred_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "audit-"
                    + hash_parts(
                        "activation_completion_pending", job_id, release_id, length=24
                    ),
                    row["requested_by"],
                    "manual_document.activation_completion_pending",
                    "manual_document",
                    row["manual_document_id"],
                    json.dumps({"status": "activating"}, ensure_ascii=False),
                    json.dumps(
                        {
                            "status": "activating",
                            "stage": "committed",
                            "release_id": release_id,
                        },
                        ensure_ascii=False,
                    ),
                    "recovery_required",
                    job_id,
                    now,
                ),
            )
            connection.commit()
        return self.get_job(job_id)

    # ------------------------------------------------------------------
    # lease / retry
    # ------------------------------------------------------------------

    def claim_next(self, worker_id: str) -> PublicationJob | None:
        """CAS 领取最早任务；崩溃遗留的过期 lease 可被安全回收。"""
        if not worker_id:
            raise ValueError("worker_id 不能为空")
        now = _utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            committed = connection.execute(
                "SELECT j.job_id FROM publication_jobs AS j "
                "JOIN index_releases AS r ON r.release_id=j.candidate_release_id "
                "WHERE j.status='activating' AND r.is_active=1 LIMIT 1"
            ).fetchone()
            if committed is not None:
                connection.commit()
                return None
            live = connection.execute(
                "SELECT job_id FROM publication_jobs WHERE status IN "
                "('snapshotting','building','validating','activating') "
                "AND lease_expires_at IS NOT NULL AND lease_expires_at>? LIMIT 1",
                (now,),
            ).fetchone()
            if live is not None:
                connection.commit()
                return None
            row = connection.execute(
                "SELECT * FROM publication_jobs WHERE "
                "status = 'queued' OR "
                "(status IN ('snapshotting','building','validating','activating') "
                " AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?) "
                "ORDER BY created_at LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            claimed = self._claim_row(connection, row, worker_id, now)
            connection.commit()
            return claimed

    def claim(self, job_id: str, worker_id: str) -> PublicationJob:
        if not worker_id:
            raise ValueError("worker_id 不能为空")
        now = _utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            committed = connection.execute(
                "SELECT j.job_id FROM publication_jobs AS j "
                "JOIN index_releases AS r ON r.release_id=j.candidate_release_id "
                "WHERE j.status='activating' AND r.is_active=1 AND j.job_id<>? LIMIT 1",
                (job_id,),
            ).fetchone()
            if committed is not None:
                connection.rollback()
                raise PublicationConflict(
                    "claim",
                    "activation_completion_pending",
                    "A committed activation must be recovered before another job can run",
                    blocking_job_id=committed["job_id"],
                )
            live = connection.execute(
                "SELECT job_id FROM publication_jobs WHERE status IN "
                "('snapshotting','building','validating','activating') "
                "AND lease_expires_at IS NOT NULL AND lease_expires_at>? "
                "AND job_id<>? LIMIT 1",
                (now, job_id),
            ).fetchone()
            if live is not None:
                connection.rollback()
                raise PublicationConflict(
                    "claim",
                    "publication_pipeline_busy",
                    "Another publication job owns the serial build pipeline",
                    blocking_job_id=live["job_id"],
                )
            row = connection.execute(
                "SELECT * FROM publication_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise PublicationConflict(
                    "claim", "publication_job_not_found", f"发布任务不存在: {job_id}"
                )
            status = row["status"]
            expired = bool(row["lease_expires_at"] and row["lease_expires_at"] <= now)
            if status != "queued" and not (status in _RUNNING_STATUSES and expired):
                connection.rollback()
                raise PublicationConflict(
                    "claim",
                    "job_not_claimable",
                    f"任务 {job_id} 当前状态 {status}，不可领取",
                )
            claimed = self._claim_row(connection, row, worker_id, now)
            connection.commit()
            return claimed

    def _claim_row(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        worker_id: str,
        now: str,
    ) -> PublicationJob:
        attempts = int(row["attempts"] or 0) + 1
        if attempts > int(row["max_attempts"]):
            connection.execute(
                "UPDATE publication_jobs SET status='failed',stage='claim',"
                "error_code='attempts_exhausted',error_message=?,retryable=0,"
                "finished_at=?,updated_at=? WHERE job_id=?",
                ("发布任务重试次数已耗尽", now, now, row["job_id"]),
            )
            connection.execute(
                "UPDATE manual_publications SET status='failed',updated_at=? "
                "WHERE job_id=?",
                (now, row["job_id"]),
            )
            # 异常离开 sqlite context 会 rollback；先提交耗尽事实，避免任务永远
            # 停在可领取状态并反复触发同一分支。
            connection.commit()
            raise PublicationConflict(
                "claim", "attempts_exhausted", "发布任务重试次数已耗尽"
            )
        expires = _after_seconds(self._lease_seconds)
        connection.execute(
            "UPDATE publication_jobs SET status='snapshotting',stage='snapshotting',"
            "attempts=?,lease_owner=?,lease_expires_at=?,started_at=COALESCE(started_at,?),"
            "finished_at=NULL,error_code=NULL,error_message=NULL,retryable=0,updated_at=? "
            "WHERE job_id=?",
            (attempts, worker_id, expires, now, now, row["job_id"]),
        )
        connection.execute(
            "UPDATE manual_publications SET status='snapshotting',updated_at=? WHERE job_id=?",
            (now, row["job_id"]),
        )
        fresh = connection.execute(
            "SELECT * FROM publication_jobs WHERE job_id=?", (row["job_id"],)
        ).fetchone()
        assert fresh is not None
        return _job_from_row(fresh)

    def heartbeat(self, job_id: str, worker_id: str) -> PublicationJob:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE publication_jobs SET lease_expires_at=?,updated_at=? "
                "WHERE job_id=? AND lease_owner=? AND status IN "
                "('snapshotting','building','validating','activating')",
                (_after_seconds(self._lease_seconds), _utcnow(), job_id, worker_id),
            )
            if cursor.rowcount != 1:
                raise PublicationConflict(
                    "lease", "lease_lost", f"任务 {job_id} 的 worker lease 已失效"
                )
            connection.commit()
        return self.get_job(job_id)

    def retry(self, job_id: str, *, requested_by: str) -> PublicationJob:
        """Explicitly re-run a failed or externally blocked job through all gates."""
        if not requested_by:
            raise PublicationConflict("retry", "missing_actor", "重试必须记录操作人")
        now = _utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM publication_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise PublicationConflict(
                    "retry", "publication_job_not_found", f"发布任务不存在: {job_id}"
                )
            failed_retry = bool(
                row["status"] == "failed"
                and row["retryable"]
                and int(row["attempts"]) < int(row["max_attempts"])
            )
            blocked_retry = bool(
                row["status"] == "blocked"
                and row["error_code"] in _RETRYABLE_BLOCKED_CODES
            )
            if not (failed_retry or blocked_retry):
                connection.rollback()
                raise PublicationConflict(
                    "retry",
                    "job_not_retryable",
                    f"任务 {job_id} 当前不可重试",
                )
            # A blocked attempt is an operator-visible pause, not an automatic retry.
            # An explicit audited retry grants exactly one additional attempt when the
            # configured budget was already consumed; every validation gate still runs.
            max_attempts = max(
                int(row["max_attempts"]),
                int(row["attempts"]) + (1 if blocked_retry else 0),
            )
            connection.execute(
                "UPDATE publication_jobs SET status='queued',stage='queued',"
                "lease_owner=NULL,lease_expires_at=NULL,error_code=NULL,error_message=NULL,"
                "retryable=0,finished_at=NULL,candidate_release_id=NULL,knowledge_digest=NULL,"
                "index_input_digest=NULL,staging_path=NULL,progress_json='{}',"
                "max_attempts=?,updated_at=? WHERE job_id=?",
                (max_attempts, now, job_id),
            )
            connection.execute(
                "UPDATE manual_publications SET status='queued',candidate_release_id=NULL,"
                "activated_at=NULL,updated_at=? WHERE job_id=?",
                (now, job_id),
            )
            connection.execute(
                "INSERT INTO audit_events(event_id,actor,action,object_type,object_id,"
                "before_json,after_json,result,related_run,occurred_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "audit-"
                    + hash_parts(
                        "manual_publication_retry",
                        job_id,
                        str(row["attempts"]),
                        now,
                        length=24,
                    ),
                    requested_by,
                    "manual_document.publication_retry_requested",
                    "manual_document",
                    row["manual_document_id"],
                    json.dumps(
                        {
                            "status": row["status"],
                            "error_code": row["error_code"],
                            "attempts": row["attempts"],
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "status": "queued",
                            "attempts": row["attempts"],
                            "gates_bypassed": False,
                        },
                        ensure_ascii=False,
                    ),
                    "accepted",
                    job_id,
                    now,
                ),
            )
            connection.commit()
        return self.get_job(job_id)

    # ------------------------------------------------------------------
    # worker
    # ------------------------------------------------------------------

    def run_next(self, worker_id: str) -> PublicationJob | None:
        job = self.claim_next(worker_id)
        return None if job is None else self.run_job(job.job_id, worker_id=worker_id)

    def run_job(self, job_id: str, *, worker_id: str) -> PublicationJob:
        """执行已领取任务；所有异常都持久化，旧 RuntimeBundle 保持不变。"""
        job = self.get_job(job_id)
        if job.status == "queued":
            job = self.claim(job_id, worker_id)
        if job.status not in _RUNNING_STATUSES or job.lease_owner != worker_id:
            raise PublicationConflict(
                "worker",
                "lease_not_owned",
                f"worker {worker_id} 未持有任务 {job_id} 的有效 lease",
            )

        lock = RepositoryLock(
            os.path.join(self._work_root, "locks"),
            "publish-index",
            payload={"logical_name": "publish:index", "job_id": job_id},
        )
        try:
            with lock:
                return self._run_claimed(job, worker_id)
        except LockError as exc:
            return self._fail(
                job_id,
                PublicationError(
                    "claim", "publish_lock_busy", str(exc), retryable=True
                ),
            )
        except PublicationError as exc:
            committed = self._preserve_committed_activation(job_id, exc)
            if committed is not None:
                return committed
            if exc.code in _BLOCKING_PUBLICATION_CODES:
                return self._block(job_id, exc)
            return self._fail(job_id, exc)
        except Exception as exc:  # noqa: BLE001 - worker 必须持久化未知失败
            committed = self._preserve_committed_activation(job_id, exc)
            if committed is not None:
                return committed
            return self._fail(
                job_id,
                PublicationError(
                    self.get_job(job_id).stage,
                    "publication_failed",
                    f"候选发布失败: {type(exc).__name__}: {exc}",
                    retryable=True,
                ),
            )

    def _preserve_committed_activation(
        self, job_id: str, error: Exception
    ) -> PublicationJob | None:
        current = self.get_job(job_id)
        release_id = str(current.candidate_release_id or "")
        if current.status != "activating" or not self._registry_release_is_active(
            release_id
        ):
            return None
        if current.stage == "committed":
            return current
        final_dir = current.staging_path or os.path.join(
            self._work_root, "releases", release_id
        )
        try:
            return self._mark_activation_completion_pending(
                job_id, release_id, final_dir, error
            )
        except Exception:  # noqa: BLE001 - registry commit forbids ordinary failure
            # The registry is authoritative once committed.  Even if recording the
            # diagnostic itself fails, never rewrite the job as an ordinary failure;
            # startup recovery can still identify it by registry membership.
            return self.get_job(job_id)

    def _run_claimed(self, job: PublicationJob, worker_id: str) -> PublicationJob:
        record = self._manual._load(job.manual_document_id)
        if job.action == "publish":
            valid_state = record["state"] == "in_review"
        elif job.action in _RETIRE_ACTIONS:
            valid_state = record["state"] == "published"
        elif job.action == "restore":
            valid_state = record["state"] in _RETIRED_STATES
        else:
            raise PublicationConflict(
                "snapshotting",
                "invalid_lifecycle_action",
                f"Unsupported publication action: {job.action}",
                action=job.action,
            )
        if record["revision_id"] != job.revision_id or not valid_state:
            raise PublicationConflict(
                "snapshotting",
                "manual_revision_changed",
                "人工文档当前 revision/state 已变化，拒绝构建过期批准",
            )

        building_root = os.path.join(self._work_root, "releases", ".building")
        os.makedirs(building_root, exist_ok=True)
        attempt_root = os.path.join(
            building_root,
            job.job_id,
            f"attempt-{job.attempts}",
        )
        self._advance(
            job.job_id,
            worker_id,
            "snapshotting",
            staging_path=attempt_root,
            progress={"step": "sqlite_backup"},
        )
        with self._baseline_lock:
            baseline_db_path = self._baseline_db_path
            job = self._bind_job_to_snapshot_parent(job, worker_id, baseline_db_path)
            self._check_snapshot_capacity(baseline_db_path, building_root)
            os.makedirs(attempt_root, exist_ok=False)
            candidate_db = os.path.join(attempt_root, "knowledge.db")
            self._sqlite_backup(baseline_db_path, candidate_db)
        if job.action in _RETIRE_ACTIONS:
            baseline_digest = self._retire_revision(candidate_db, record, job)
        else:
            baseline_digest = self._materialize_revision(candidate_db, record, job)

        builder = self._resolve_builder(self.get_job(job.job_id))
        index_input_digest = self._index_input_digest(
            candidate_db, job.rules_fingerprint, builder
        )
        self._advance(
            job.job_id,
            worker_id,
            "building",
            index_input_digest=index_input_digest,
            progress={"step": "index_builder", "baseline_digest": baseline_digest},
        )
        builder_work = os.path.join(attempt_root, "builder-work")
        expected_release_id = "rel-" + hash_parts(
            "publication-release", index_input_digest, length=16
        )
        build_parameters = inspect.signature(builder.build).parameters
        build_options: dict[str, Any] = {"release_id": expected_release_id}
        if "vector_cache_root" in build_parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in build_parameters.values()
        ):
            # release 资产仍写 staging；跨 release 的内容寻址向量缓存在全局 work。
            build_options["vector_cache_root"] = self._work_root
        result = builder.build(candidate_db, builder_work, **build_options)
        bundle_dir = os.path.abspath(str(result.directory))
        if not _is_within(bundle_dir, attempt_root):
            raise PublicationValidationError(
                "building",
                "builder_escaped_staging",
                "IndexBuilder 输出逃逸 staging，拒绝继续",
            )

        release_id = str(result.release_id)
        if release_id != expected_release_id:
            raise PublicationValidationError(
                "building",
                "release_id_not_bound_to_index_input",
                "候选 release ID 未绑定完整索引输入摘要",
            )
        self._validate_parent_embedding_profile(job, result)
        self._advance(
            job.job_id,
            worker_id,
            "validating",
            candidate_release_id=release_id,
            knowledge_digest=str(result.knowledge_digest),
            progress={"step": "package_bundle"},
        )
        self._package_bundle(
            candidate_db,
            bundle_dir,
            context=_BundleBuildContext(
                operation_id=job.job_id,
                operation_kind="manual_publication",
                parent_release_id=job.parent_release_id,
                index_input_digest=index_input_digest,
            ),
            result=result,
        )
        report = self.validate_bundle(bundle_dir, expected_job=self.get_job(job.job_id))
        self._finalize_manifest(
            bundle_dir,
            quality_ok=True,
            publishable=bool(result.validation_passed),
            validation_report=report,
        )

        if not bool(result.validation_passed):
            issues = list(getattr(result, "blocking_issues", ()) or ())
            raise PublicationError(
                "validating",
                "global_release_gate_blocked",
                "候选资产完整，但现有全局 release 门禁未通过；未执行激活",
                retryable=False,
                blocking_issues=issues,
            )
        if self._activate is None:
            raise PublicationError(
                "activating",
                "activation_not_configured",
                "候选验证通过，但尚未配置 RuntimeBundle 原子激活器；"
                "配置服务进程激活器后使用管理员 retry 重新运行全部门禁",
                retryable=True,
                recovery_action="configure_activator_then_retry",
            )

        final_dir = self._promote_bundle(bundle_dir, release_id)
        activating = self._advance(
            job.job_id,
            worker_id,
            "activating",
            staging_path=final_dir,
            progress={"step": "runtime_swap", "validation": report},
        )
        self._activate(activating, final_dir)
        try:
            return self._complete(job.job_id, release_id, final_dir, report)
        except Exception as exc:
            # RuntimeRouter commits the registry before returning.  If that durable
            # pointer already names this candidate, turning the job into ``failed``
            # would lie about the online release and permit an unsafe rebuild.  Keep
            # a recovery-only committed state instead; startup recovery replays only
            # the idempotent control-plane completion, never the runtime swap.
            if self._registry_release_is_active(release_id):
                return self._mark_activation_completion_pending(
                    job.job_id, release_id, final_dir, exc
                )
            raise

    # ------------------------------------------------------------------
    # snapshot / materialize
    # ------------------------------------------------------------------

    def _bind_job_to_snapshot_parent(
        self,
        job: PublicationJob,
        worker_id: str,
        baseline_path: str,
    ) -> PublicationJob:
        """Prove the baseline's active release and rebase a queued successor safely."""
        baseline_release = self._release_id_for_knowledge_path(baseline_path)
        with self._connect() as connection:
            active_rows = connection.execute(
                "SELECT release_id,knowledge_digest FROM index_releases "
                "WHERE is_active=1 ORDER BY release_id"
            ).fetchall()
        if len(active_rows) > 1:
            raise PublicationError(
                "snapshotting",
                "baseline_parent_mismatch",
                "Registry contains more than one active release",
                retryable=False,
                active_releases=[row["release_id"] for row in active_rows],
            )
        registry_release = str(active_rows[0]["release_id"]) if active_rows else None
        registry_digest = active_rows[0]["knowledge_digest"] if active_rows else None
        if (
            baseline_release
            and registry_release
            and baseline_release != registry_release
        ):
            raise PublicationError(
                "snapshotting",
                "baseline_parent_mismatch",
                "Candidate baseline directory and active registry release disagree",
                retryable=False,
                baseline_release=baseline_release,
                registry_release=registry_release,
            )

        actual_parent = baseline_release or registry_release
        if registry_release and registry_digest:
            with SqliteKnowledgeStore(
                baseline_path, create=False, read_only=True
            ) as baseline_store:
                actual_digest = baseline_store.knowledge_digest()
            if actual_digest != registry_digest:
                raise PublicationError(
                    "snapshotting",
                    "baseline_digest_mismatch",
                    "Candidate baseline digest does not match the active registry",
                    retryable=False,
                    registry_release=registry_release,
                    expected_digest=registry_digest,
                    actual_digest=actual_digest,
                )

        # Legacy bootstrap databases have no managed release directory/registry
        # binding.  Their request parent remains the explicit deployment boundary.
        if not actual_parent or actual_parent == job.parent_release_id:
            return job

        now = _utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE publication_jobs SET parent_release_id=?,updated_at=? "
                "WHERE job_id=? AND lease_owner=? AND status='snapshotting' "
                "AND parent_release_id=?",
                (
                    actual_parent,
                    now,
                    job.job_id,
                    worker_id,
                    job.parent_release_id,
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise PublicationConflict(
                    "lease",
                    "lease_lost",
                    f"Worker lease was lost while rebasing {job.job_id}",
                )
            connection.execute(
                "UPDATE manual_publications SET parent_release_id=?,updated_at=? "
                "WHERE job_id=?",
                (actual_parent, now, job.job_id),
            )
            connection.execute(
                "INSERT OR IGNORE INTO audit_events(event_id,actor,action,object_type,"
                "object_id,before_json,after_json,result,related_run,occurred_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "audit-"
                    + hash_parts(
                        "publication_parent_rebased",
                        job.job_id,
                        actual_parent,
                        length=24,
                    ),
                    job.requested_by,
                    "manual_document.publication_parent_rebased",
                    "manual_document",
                    job.manual_document_id,
                    json.dumps(
                        {"parent_release_id": job.parent_release_id},
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "parent_release_id": actual_parent,
                            "baseline_path": os.path.abspath(baseline_path),
                        },
                        ensure_ascii=False,
                    ),
                    "accepted",
                    job.job_id,
                    now,
                ),
            )
            connection.commit()
        return self.get_job(job.job_id)

    def _release_id_for_knowledge_path(self, path: str) -> str | None:
        resolved = os.path.abspath(path)
        if os.path.basename(resolved) != "knowledge.db":
            return None
        release_dir_path = os.path.dirname(resolved)
        release_root = os.path.abspath(os.path.join(self._work_root, "releases"))
        if os.path.dirname(release_dir_path) != release_root:
            return None
        release_id = os.path.basename(release_dir_path)
        return release_id if release_id and release_id != ".building" else None

    @staticmethod
    def _check_snapshot_capacity(baseline_path: str, building_root: str) -> None:
        if not os.path.isfile(baseline_path):
            raise PublicationError(
                "snapshotting",
                "baseline_missing",
                f"Baseline knowledge database does not exist: {baseline_path}",
                retryable=False,
            )
        baseline_bytes = os.path.getsize(baseline_path)
        required = max(
            _MIN_SNAPSHOT_FREE_BYTES,
            baseline_bytes * 2 + _SNAPSHOT_RESERVE_BYTES,
        )
        free = int(shutil.disk_usage(building_root).free)
        if free < required:
            raise PublicationError(
                "snapshotting",
                "disk_space",
                "Insufficient free space for an isolated candidate release",
                retryable=False,
                required=required,
                free=free,
                baseline_size=baseline_bytes,
            )

    @staticmethod
    def _sqlite_backup(source_path: str, destination_path: str) -> None:
        if not os.path.exists(source_path):
            raise PublicationError(
                "snapshotting",
                "baseline_missing",
                f"基准知识库不存在: {source_path}",
                retryable=False,
            )
        os.makedirs(os.path.dirname(destination_path), exist_ok=True)
        source_uri = f"file:{Path(source_path).as_posix()}?mode=ro"
        source = sqlite3.connect(source_uri, uri=True, timeout=30)
        destination = sqlite3.connect(destination_path, timeout=30)
        try:
            source.backup(destination)
            destination.commit()
        finally:
            destination.close()
            source.close()

    def _materialize_revision(
        self,
        candidate_db: str,
        record: Mapping[str, Any],
        job: PublicationJob,
    ) -> str:
        self._sanitize_projection(candidate_db)
        content = self._manual._read_revision(
            record["document_id"], record["content_hash"]
        )
        parsed = self._manual._parse(
            record["repo_path"],
            record["file_path"],
            content,
            record["document_id"],
            record["revision_id"],
            record["metadata"],
        )

        with SqliteKnowledgeStore(candidate_db, create=False) as candidate:
            baseline_digest = candidate.knowledge_digest()
            # 人工解析复用当前 chunking profile；legacy/空基线未必登记过该档案。
            # 先把真实配置事实写入候选，不能为通过完整性检查而清空 chunk 上的版本。
            chunking = self._manual._chunking
            candidate.upsert(
                "chunking_profiles",
                [
                    {
                        "profile_version": chunking["chunking_profile_version"],
                        "target_chars": chunking.get("target_max_chars"),
                        "hard_max_chars": chunking.get("hard_max_chars"),
                        "min_chars": chunking.get("min_chars"),
                        "overlap_chars": chunking.get("overlap_chars"),
                        "atomic_cap_chars": chunking.get("atomic_hard_cap_chars"),
                        "embed_max_chars": chunking.get("embed_text_max_chars"),
                        "atomic_rules_json": chunking.get("rules") or {},
                        "created_at": _utcnow(),
                    }
                ],
            )
            wrapper = _NoCommitStore(candidate)
            candidate_manual = ManualDocumentService(
                wrapper,
                self._manual._chunking,
                work_root=os.path.dirname(self._manual._root),
            )
            try:
                candidate_manual._check_duplicate(
                    parsed["document"]["normalized_hash"], record["document_id"]
                )
                candidate.upsert(
                    "manual_documents",
                    [self._published_projection(record, job)],
                )
                candidate_manual._persist(record, parsed)
                reconcile_store(candidate)
                problems = {
                    name: count
                    for name, count in candidate.check_integrity().items()
                    if count
                }
                if problems:
                    raise PublicationValidationError(
                        "snapshotting",
                        "candidate_integrity_failed",
                        "候选知识快照完整性校验失败",
                        integrity=problems,
                    )
                candidate.commit()
            except Exception:
                candidate.rollback()
                raise
        _checkpoint(candidate_db)
        return baseline_digest

    def _retire_revision(
        self,
        candidate_db: str,
        record: Mapping[str, Any],
        job: PublicationJob,
    ) -> str:
        """Remove one active manual revision from a private candidate snapshot."""
        target_state = _LIFECYCLE_TARGET_STATES[job.action]
        self._sanitize_projection(candidate_db)
        with SqliteKnowledgeStore(candidate_db, create=False) as candidate:
            baseline_digest = candidate.knowledge_digest()
            document = candidate.fetch(
                "SELECT revision_id FROM documents WHERE document_id=?",
                (job.document_id,),
            )
            if not document or document[0][0] != job.revision_id:
                raise PublicationConflict(
                    "snapshotting",
                    "active_revision_missing",
                    "The active parent release does not contain the requested revision",
                    document_id=job.document_id,
                    revision_id=job.revision_id,
                )
            try:
                candidate.remove_file_artifacts(
                    record["repo_path"], [record["file_path"]]
                )
                candidate.upsert(
                    "documents",
                    [
                        {
                            "document_id": job.document_id,
                            "lifecycle_state": target_state,
                            "chunk_count": 0,
                            "edited_at": _utcnow(),
                        }
                    ],
                )
                candidate.upsert(
                    "manual_documents",
                    [self._manual_projection(record, job, target_state)],
                )
                reconcile_store(candidate)
                problems = {
                    name: count
                    for name, count in candidate.check_integrity().items()
                    if count
                }
                if problems:
                    raise PublicationValidationError(
                        "snapshotting",
                        "candidate_integrity_failed",
                        "Retired candidate knowledge snapshot failed integrity checks",
                        integrity=problems,
                    )
                candidate.commit()
            except Exception:
                candidate.rollback()
                raise
        _checkpoint(candidate_db)
        return baseline_digest

    def _published_projection(
        self, record: Mapping[str, Any], job: PublicationJob
    ) -> dict[str, Any]:
        return self._manual_projection(record, job, "published")

    def _manual_projection(
        self,
        record: Mapping[str, Any],
        job: PublicationJob,
        state: str,
    ) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT original_filename,author,authorization,internal_links_json,"
                "uploaded_at,edited_at,revision_history_json FROM manual_documents "
                "WHERE manual_document_id=?",
                (job.manual_document_id,),
            ).fetchone()
        if row is None:
            raise PublicationConflict(
                "snapshotting",
                "manual_document_not_found",
                "人工文档在候选构建前消失",
            )
        source_history = _decode_json(row["revision_history_json"], {})
        current = dict(source_history.get("current") or {})
        current["state"] = state
        current["active_revision_id"] = job.revision_id
        current["active_lifecycle_state"] = state
        # RuntimeBundle 只保留当前已批准 revision，不携带草稿历史/审核意见。
        return {
            "manual_document_id": job.manual_document_id,
            "document_id": job.document_id,
            "original_filename": row["original_filename"],
            "uploaded_by": None,
            "author": row["author"],
            "authorization": row["authorization"],
            "reviewer": None,
            "internal_links_json": row["internal_links_json"],
            "revision_history_json": json.dumps(
                {"current": current, "history": []}, ensure_ascii=False
            ),
            "uploaded_at": row["uploaded_at"],
            "edited_at": row["edited_at"],
        }

    @staticmethod
    def _sanitize_projection(candidate_db: str) -> None:
        connection = sqlite3.connect(candidate_db)
        removed_documents = False
        try:
            # Row deletion alone can leave credentials/private AI text in SQLite
            # freelist pages.  secure_delete plus a final VACUUM makes the bundle a
            # physical public projection, not merely a logically filtered copy.
            connection.execute("PRAGMA secure_delete=ON")
            _drop_non_public_projection_objects(connection)
            if _table_exists(connection, "manual_documents"):
                rows = connection.execute(
                    "SELECT m.manual_document_id,m.document_id,m.revision_history_json,"
                    "d.revision_id,d.lifecycle_state,d.repo_path,d.file_path "
                    "FROM manual_documents AS m LEFT JOIN documents AS d "
                    "ON d.document_id=m.document_id"
                ).fetchall()
                for manual_id, document_id, raw, revision_id, lifecycle, repo_path, file_path in rows:
                    history = _decode_json(raw, {})
                    current = dict(history.get("current") or {})
                    state = current.get("active_lifecycle_state") or current.get("state")
                    active_revision = current.get("active_revision_id") or current.get(
                        "revision_id"
                    )
                    keep = bool(
                        document_id
                        and repo_path
                        and str(repo_path).startswith("manual/")
                        and state in ({"published"} | set(_RETIRED_STATES))
                        and lifecycle == state
                        and active_revision
                        and active_revision == revision_id
                    )
                    if not keep:
                        connection.execute(
                            "DELETE FROM manual_documents WHERE manual_document_id=?",
                            (manual_id,),
                        )
                        if document_id:
                            _delete_projected_document(
                                connection,
                                str(document_id),
                                str(repo_path or ""),
                                str(file_path or ""),
                            )
                            removed_documents = True
                        continue
                    connection.execute(
                        "UPDATE manual_documents SET uploaded_by=NULL,reviewer=NULL,"
                        "revision_history_json=? WHERE manual_document_id=?",
                        (
                            json.dumps(
                                {"current": current, "history": []},
                                ensure_ascii=False,
                            ),
                            manual_id,
                        ),
                    )
                # A manual namespace document without the corresponding approved
                # projection is never public knowledge.  Remove it rather than
                # carrying an orphaned draft into the first managed bundle.
                orphans = connection.execute(
                    "SELECT d.document_id,d.repo_path,d.file_path FROM documents AS d "
                    "LEFT JOIN manual_documents AS m ON m.document_id=d.document_id "
                    "WHERE d.repo_path LIKE 'manual/%' AND m.manual_document_id IS NULL"
                ).fetchall()
                for document_id, repo_path, file_path in orphans:
                    _delete_projected_document(
                        connection,
                        str(document_id),
                        str(repo_path),
                        str(file_path or ""),
                    )
                    removed_documents = True
            connection.commit()
            connection.execute("VACUUM")
        finally:
            connection.close()
        if removed_documents:
            with SqliteKnowledgeStore(candidate_db, create=False) as projection:
                reconcile_store(projection)
                projection.commit()

    @staticmethod
    def _sanitize_refresh_runtime_metadata(candidate_db: str) -> None:
        """Remove ingest-run timestamps that are not public release state.

        ``DeltaWriter`` records an application timestamp under ``delta:*``.
        Keeping it would make two builds from the same parent and frozen source
        byte-different, preventing the supported build-only then CAS-activate
        workflow from reusing the immutable release directory.
        """

        connection = sqlite3.connect(candidate_db)
        try:
            connection.execute("PRAGMA secure_delete=ON")
            connection.execute("DELETE FROM schema_meta WHERE key LIKE 'delta:%'")
            connection.commit()
            connection.execute("VACUUM")
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # package / validation / promotion
    # ------------------------------------------------------------------

    def _package_bundle(
        self,
        candidate_db: str,
        bundle_dir: str,
        *,
        context: _BundleBuildContext,
        result: Any,
    ) -> None:
        knowledge_target = os.path.join(bundle_dir, "knowledge.db")
        if os.path.exists(knowledge_target):
            raise PublicationValidationError(
                "building",
                "unexpected_knowledge_asset",
                "builder 输出目录意外含 knowledge.db，拒绝覆盖",
            )
        _checkpoint(candidate_db)
        os.replace(candidate_db, knowledge_target)
        manifest_path = os.path.join(bundle_dir, "manifest.json")
        manifest = _load_json_file(manifest_path)
        if manifest.get("validation_passed") != bool(result.validation_passed):
            raise PublicationValidationError(
                "validating",
                "manifest_gate_mismatch",
                "builder 结果与 manifest 门禁结论不一致",
            )
        manifest.update(
            {
                "knowledge_db": "knowledge.db",
                "build_operation_id": context.operation_id,
                "build_operation_kind": context.operation_kind,
                "parent_release_id": context.parent_release_id,
                "index_input_digest": context.index_input_digest,
                "build_ok": True,
                "quality_ok": False,
                "publishable": False,
            }
        )
        if context.operation_kind == "manual_publication":
            manifest["publication_job_id"] = context.operation_id
        elif context.operation_kind == "managed_bootstrap":
            manifest["bootstrap_id"] = context.operation_id
        elif context.operation_kind == "corpus_projection":
            manifest["corpus_projection_id"] = context.operation_id
            manifest["corpus_profile"] = dict(context.corpus_profile or {})
            manifest["corpus_projection_report"] = dict(
                context.projection_report or {}
            )
        manifest["assets"] = _asset_manifest(bundle_dir, self._require_vectors)
        _write_json_atomic(manifest_path, manifest)

    def validate_bundle(
        self,
        bundle_dir: str,
        *,
        expected_job: PublicationJob | None = None,
        expected_context: _BundleBuildContext | None = None,
    ) -> dict[str, Any]:
        """严格验证成套知识、FTS、facet、向量及 manifest 一致性。"""
        import numpy as np

        if expected_job is not None and expected_context is not None:
            raise ValueError("expected_job 与 expected_context 不能同时提供")
        if expected_job is not None:
            expected_context = _BundleBuildContext(
                operation_id=expected_job.job_id,
                operation_kind="manual_publication",
                parent_release_id=expected_job.parent_release_id,
                index_input_digest=str(expected_job.index_input_digest or ""),
            )

        bundle_dir = os.path.abspath(bundle_dir)
        manifest_path = os.path.join(bundle_dir, "manifest.json")
        manifest = _load_json_file(manifest_path)
        release_id = str(manifest.get("release_id") or "")
        if not release_id or os.path.basename(bundle_dir) != release_id:
            raise PublicationValidationError(
                "validating",
                "release_id_mismatch",
                "manifest、目录名与候选 release ID 不一致",
            )
        if expected_context is not None:
            if manifest.get("build_operation_id") != expected_context.operation_id:
                raise PublicationValidationError(
                    "validating", "operation_id_mismatch", "manifest 未绑定当前构建操作"
                )
            if (
                manifest.get("build_operation_kind")
                != expected_context.operation_kind
            ):
                raise PublicationValidationError(
                    "validating", "operation_kind_mismatch", "manifest 构建操作类型不一致"
                )
            if expected_context.operation_kind == "manual_publication" and (
                manifest.get("publication_job_id") != expected_context.operation_id
            ):
                raise PublicationValidationError(
                    "validating", "job_id_mismatch", "manifest 未绑定当前发布任务"
                )
            if expected_context.operation_kind == "managed_bootstrap" and (
                manifest.get("bootstrap_id") != expected_context.operation_id
            ):
                raise PublicationValidationError(
                    "validating", "bootstrap_id_mismatch", "manifest 未绑定当前 bootstrap"
                )
            if expected_context.operation_kind == "corpus_projection":
                if manifest.get("corpus_projection_id") != expected_context.operation_id:
                    raise PublicationValidationError(
                        "validating",
                        "corpus_projection_id_mismatch",
                        "manifest 未绑定当前语料投影",
                    )
                if manifest.get("corpus_profile") != dict(
                    expected_context.corpus_profile or {}
                ):
                    raise PublicationValidationError(
                        "validating",
                        "corpus_profile_mismatch",
                        "manifest 语料投影策略不一致",
                    )
                if manifest.get("corpus_projection_report") != dict(
                    expected_context.projection_report or {}
                ):
                    raise PublicationValidationError(
                        "validating",
                        "corpus_projection_report_mismatch",
                        "manifest 语料投影报告不一致",
                    )
            if manifest.get("parent_release_id") != expected_context.parent_release_id:
                raise PublicationValidationError(
                    "validating", "parent_release_mismatch", "候选父 release 不一致"
                )
            if (
                manifest.get("index_input_digest")
                != expected_context.index_input_digest
            ):
                raise PublicationValidationError(
                    "validating", "index_input_digest_mismatch", "索引输入摘要不一致"
                )

        assets = manifest.get("assets") or {}
        expected_assets = _asset_manifest(bundle_dir, self._require_vectors)
        if assets != expected_assets:
            raise PublicationValidationError(
                "validating",
                "asset_digest_mismatch",
                "RuntimeBundle 资产大小或摘要不一致",
            )

        knowledge_path = os.path.join(bundle_dir, "knowledge.db")
        facets_path = os.path.join(bundle_dir, "facets.db")
        retiring = bool(
            expected_job is not None and expected_job.action in _RETIRE_ACTIONS
        )
        projection_connection = sqlite3.connect(
            f"file:{Path(knowledge_path).as_posix()}?mode=ro", uri=True
        )
        try:
            projection_object_leaks = _projection_object_violations(
                projection_connection
            )
        finally:
            projection_connection.close()
        with SqliteKnowledgeStore(
            knowledge_path, create=False, read_only=True
        ) as store:
            integrity = store.check_integrity()
            broken = {name: count for name, count in integrity.items() if count}
            if broken:
                raise PublicationValidationError(
                    "validating",
                    "knowledge_integrity_failed",
                    "候选知识库完整性校验失败",
                    integrity=broken,
                )
            actual_digest = store.knowledge_digest()
            chunk_rows = store.fetch(
                "SELECT chunk_id,revision_id FROM chunks ORDER BY chunk_id"
            )
            knowledge_chunk_terms = [
                row[0] for row in store.fetch("SELECT chunk_id FROM chunks_fts")
            ]
            symbol_ids = {
                row[0] for row in store.fetch("SELECT symbol_id FROM symbols")
            }
            knowledge_symbol_terms = [
                row[0] for row in store.fetch("SELECT symbol_id FROM symbols_fts")
            ]
            existing_tables = {
                row[0]
                for row in store.fetch(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            manual_projection_leaks: list[str] = []
            if "manual_documents" in existing_tables:
                for manual_id, document_id, raw, revision_id, lifecycle in store.fetch(
                    "SELECT m.manual_document_id,m.document_id,m.revision_history_json,"
                    "d.revision_id,d.lifecycle_state FROM manual_documents AS m "
                    "LEFT JOIN documents AS d ON d.document_id=m.document_id"
                ):
                    current = _decode_json(raw, {}).get("current") or {}
                    state = current.get("active_lifecycle_state") or current.get("state")
                    active_revision = current.get("active_revision_id") or current.get(
                        "revision_id"
                    )
                    if (
                        state not in ({"published"} | set(_RETIRED_STATES))
                        or lifecycle != state
                        or not active_revision
                        or active_revision != revision_id
                    ):
                        manual_projection_leaks.append(str(manual_id))
                orphaned_manual_documents = store.fetch(
                    "SELECT d.document_id FROM documents AS d "
                    "LEFT JOIN manual_documents AS m ON m.document_id=d.document_id "
                    "WHERE d.repo_path LIKE 'manual/%' AND m.manual_document_id IS NULL"
                )
                manual_projection_leaks.extend(str(row[0]) for row in orphaned_manual_documents)
            document_revision = None
            document_lifecycle = None
            target_chunks: set[str] = set()
            document_chunks: set[str] = set()
            manual_projection: Mapping[str, Any] = {}
            if expected_job is not None:
                document = store.fetch(
                    "SELECT revision_id,lifecycle_state FROM documents WHERE document_id=?",
                    (expected_job.document_id,),
                )
                if document:
                    document_revision = document[0][0]
                    document_lifecycle = document[0][1]
                target_chunks = {
                    row[0]
                    for row in store.fetch(
                        "SELECT chunk_id FROM chunks WHERE document_id=? AND revision_id=?",
                        (expected_job.document_id, expected_job.revision_id),
                    )
                }
                document_chunks = {
                    row[0]
                    for row in store.fetch(
                        "SELECT chunk_id FROM chunks WHERE document_id=?",
                        (expected_job.document_id,),
                    )
                }
                manual_rows = store.fetch(
                    "SELECT revision_history_json FROM manual_documents "
                    "WHERE manual_document_id=? AND document_id=?",
                    (expected_job.manual_document_id, expected_job.document_id),
                )
                if manual_rows:
                    manual_projection = _decode_json(manual_rows[0][0], {}).get(
                        "current", {}
                    )
        chunk_ids = {row[0] for row in chunk_rows}
        if (
            len(knowledge_chunk_terms) != len(chunk_ids)
            or set(knowledge_chunk_terms) != chunk_ids
            or len(knowledge_symbol_terms) != len(symbol_ids)
            or set(knowledge_symbol_terms) != symbol_ids
        ):
            raise PublicationValidationError(
                "validating",
                "knowledge_fts_membership_mismatch",
                "基础 FTS 的 ID 集合与候选知识实体不一致",
            )
        if projection_object_leaks:
            raise PublicationValidationError(
                "validating",
                "projection_object_not_allowed",
                "RuntimeBundle knowledge.db 包含正式投影白名单外的 SQLite 对象",
                objects=[
                    {"type": kind, "name": name, "table": table}
                    for kind, name, table in projection_object_leaks[:50]
                ],
            )
        if manual_projection_leaks:
            raise PublicationValidationError(
                "validating",
                "unpublished_manual_projection_leaked",
                "RuntimeBundle 包含未发布或无法证明 revision 的人工文档",
                manual_documents=sorted(set(manual_projection_leaks))[:20],
            )
        if manifest.get("knowledge_digest") != actual_digest:
            raise PublicationValidationError(
                "validating",
                "knowledge_digest_mismatch",
                "候选知识摘要与 manifest 不一致",
            )
        if expected_job is not None:
            expected_lifecycle = _LIFECYCLE_TARGET_STATES.get(
                expected_job.action, "published"
            )
            if document_revision != expected_job.revision_id:
                raise PublicationValidationError(
                    "validating",
                    "target_revision_missing",
                    "The requested manual revision is missing from candidate knowledge",
                )
            if document_lifecycle != expected_lifecycle:
                raise PublicationValidationError(
                    "validating",
                    "target_lifecycle_mismatch",
                    "Candidate document lifecycle does not match the requested action",
                    expected=expected_lifecycle,
                    found=document_lifecycle,
                )
            if (
                manual_projection.get("revision_id") != expected_job.revision_id
                or manual_projection.get("state") != expected_lifecycle
            ):
                raise PublicationValidationError(
                    "validating",
                    "manual_projection_mismatch",
                    "Candidate manual projection does not match the requested lifecycle",
                    expected_state=expected_lifecycle,
                )
            if retiring and document_chunks:
                raise PublicationValidationError(
                    "validating",
                    "retired_target_still_searchable",
                    "A retired manual revision still has candidate chunks",
                    target_chunks=len(document_chunks),
                )
            if not retiring and not target_chunks:
                raise PublicationValidationError(
                    "validating",
                    "target_revision_missing",
                    "The requested manual revision was not materialized into candidate chunks",
                )

        facets = sqlite3.connect(
            f"file:{Path(facets_path).as_posix()}?mode=ro", uri=True
        )
        try:
            facet_list = list(
                facets.execute(
                    f"SELECT result_kind,primary_id,manual_revision FROM {FACETS_TABLE}"
                )
            )
            term_chunk_list = [
                row[0]
                for row in facets.execute(f"SELECT chunk_id FROM {CHUNK_TERMS_TABLE}")
            ]
            term_symbol_list = [
                row[0]
                for row in facets.execute(f"SELECT symbol_id FROM {SYMBOL_TERMS_TABLE}")
            ]
        finally:
            facets.close()
        facet_rows = {(row[0], row[1]) for row in facet_list}
        term_chunks = set(term_chunk_list)
        term_symbols = set(term_symbol_list)
        expected_facets = {("chunk", item) for item in chunk_ids} | {
            ("symbol", item) for item in symbol_ids
        }
        if (
            len(facet_list) != len(expected_facets)
            or facet_rows != expected_facets
            or len(term_chunk_list) != len(chunk_ids)
            or term_chunks != chunk_ids
            or len(term_symbol_list) != len(symbol_ids)
            or term_symbols != symbol_ids
        ):
            raise PublicationValidationError(
                "validating",
                "facet_fts_mismatch",
                "facet 或分析后倒排与候选知识实体不一致",
            )
        if not retiring and not target_chunks.issubset(term_chunks):
            raise PublicationValidationError(
                "validating", "target_terms_missing", "目标 revision 未进入关键词倒排"
            )
        if expected_job is not None and not retiring:
            target_manual_revisions = {
                row[2]
                for row in facet_list
                if row[0] == "chunk" and row[1] in target_chunks
            }
            if not target_manual_revisions or None in target_manual_revisions:
                raise PublicationValidationError(
                    "validating",
                    "target_manual_revision_missing",
                    "目标人工切片的 facet 未绑定 manual revision",
                )

        vectors_path = os.path.join(bundle_dir, "vectors.npy")
        ids_path = os.path.join(bundle_dir, "vector_ids.json")
        vector_ids: list[str] = []
        dimension: int | None = None
        if os.path.exists(vectors_path) or os.path.exists(ids_path):
            if not (os.path.exists(vectors_path) and os.path.exists(ids_path)):
                raise PublicationValidationError(
                    "validating",
                    "vector_assets_incomplete",
                    "向量矩阵与 ID 清单必须成对存在",
                )
            payload = _load_json_file(ids_path)
            vector_ids = [str(item) for item in payload.get("ids") or []]
            matrix = np.load(vectors_path, allow_pickle=False)
            dimension = int(matrix.shape[1]) if matrix.ndim == 2 else None
            profile = manifest.get("embedding_profile") or {}
            expected_dimension = int(profile.get("dimension") or 0)
            if (
                matrix.ndim != 2
                or matrix.dtype != np.float32
                or matrix.shape[0] != len(vector_ids)
                or len(vector_ids) != len(set(vector_ids))
                or set(vector_ids) != chunk_ids
                or (expected_dimension and matrix.shape[1] != expected_dimension)
                or not np.isfinite(matrix).all()
            ):
                raise PublicationValidationError(
                    "validating",
                    "vector_alignment_failed",
                    "vector_ids、矩阵与候选 chunks 未严格一一对齐",
                )
            if len(matrix):
                norms = np.linalg.norm(matrix, axis=1)
                if not np.allclose(norms, 1.0, rtol=1e-4, atol=1e-4):
                    raise PublicationValidationError(
                        "validating", "vectors_not_normalized", "候选向量未做 L2 归一化"
                    )
            if not retiring and not target_chunks.issubset(vector_ids):
                raise PublicationValidationError(
                    "validating",
                    "target_vectors_missing",
                    "目标 revision 未进入向量索引",
                )
        elif self._require_vectors:
            raise PublicationValidationError(
                "validating", "vectors_missing", "正式人工发布要求完整向量资产"
            )

        capabilities = _load_json_file(os.path.join(bundle_dir, "capabilities.json"))
        if capabilities.get("index_release_id") != release_id:
            raise PublicationValidationError(
                "validating",
                "capabilities_release_mismatch",
                "能力声明未绑定候选 release",
            )
        channels = set(capabilities.get("supported_channels") or [])
        required_channels = {"keyword", "symbol"}
        if self._require_vectors:
            required_channels.add("vector")
        if not required_channels.issubset(channels):
            raise PublicationValidationError(
                "validating",
                "capabilities_incomplete",
                "候选能力声明缺少实际必需检索通道",
            )
        blocking_issues = list(manifest.get("blocking_issues") or [])
        if bool(manifest.get("validation_passed")) != (not blocking_issues):
            raise PublicationValidationError(
                "validating",
                "manifest_gate_inconsistent",
                "manifest 门禁结论与 blocking_issues 不一致",
            )
        counts = manifest.get("counts") or {}
        if int(counts.get("chunk", 0)) != len(chunk_ids) or int(
            counts.get("symbol", 0)
        ) != len(symbol_ids):
            raise PublicationValidationError(
                "validating",
                "manifest_count_mismatch",
                "manifest 实体计数与候选知识库不一致",
            )

        return {
            "release_id": release_id,
            "knowledge_digest": actual_digest,
            "chunks": len(chunk_ids),
            "symbols": len(symbol_ids),
            "facets": len(facet_rows),
            "vectors": len(vector_ids),
            "vector_dimension": dimension,
            "target_chunks": len(target_chunks),
            "global_gate_passed": bool(manifest.get("validation_passed")),
        }

    def _finalize_manifest(
        self,
        bundle_dir: str,
        *,
        quality_ok: bool,
        publishable: bool,
        validation_report: Mapping[str, Any],
    ) -> None:
        path = os.path.join(bundle_dir, "manifest.json")
        manifest = _load_json_file(path)
        # ``validation_passed`` 和 blocking_issues 只来自 IndexBuilder，绝不覆盖。
        manifest["quality_ok"] = bool(quality_ok)
        manifest["publishable"] = bool(
            publishable and manifest.get("validation_passed")
        )
        manifest["validation_report"] = dict(validation_report)
        _write_json_atomic(path, manifest)

    def _promote_bundle(self, bundle_dir: str, release_id: str) -> str:
        final_dir = os.path.join(self._work_root, "releases", release_id)
        if os.path.exists(final_dir):
            if not self._same_bundle(bundle_dir, final_dir):
                raise PublicationConflict(
                    "activating",
                    "release_directory_conflict",
                    f"release {release_id} 已存在但内容不一致，拒绝覆盖",
                )
            return final_dir
        os.makedirs(os.path.dirname(final_dir), exist_ok=True)
        os.replace(bundle_dir, final_dir)
        return final_dir

    @staticmethod
    def _same_bundle(left: str, right: str) -> bool:
        try:
            a = _load_json_file(os.path.join(left, "manifest.json"))
            b = _load_json_file(os.path.join(right, "manifest.json"))
        except (OSError, ValueError):
            return False
        keys = ("release_id", "knowledge_digest", "index_input_digest", "assets")
        return all(a.get(key) == b.get(key) for key in keys)

    # ------------------------------------------------------------------
    # job state persistence
    # ------------------------------------------------------------------

    def _advance(
        self,
        job_id: str,
        worker_id: str,
        status: str,
        *,
        progress: Mapping[str, Any] | None = None,
        **fields: Any,
    ) -> PublicationJob:
        if status not in _RUNNING_STATUSES:
            raise ValueError(f"非法运行阶段: {status}")
        now = _utcnow()
        assignments = [
            "status=?",
            "stage=?",
            "updated_at=?",
            "lease_expires_at=?",
        ]
        values: list[Any] = [
            status,
            status,
            now,
            _after_seconds(self._lease_seconds),
        ]
        allowed = {
            "candidate_release_id",
            "knowledge_digest",
            "index_input_digest",
            "staging_path",
        }
        for name, value in fields.items():
            if name not in allowed:
                raise ValueError(f"不可更新发布任务字段: {name}")
            assignments.append(f"{name}=?")
            values.append(value)
        if progress is not None:
            assignments.append("progress_json=?")
            values.append(
                json.dumps(dict(progress), ensure_ascii=False, sort_keys=True)
            )
        values.extend([job_id, worker_id])
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"UPDATE publication_jobs SET {','.join(assignments)} "
                "WHERE job_id=? AND lease_owner=? AND status IN "
                "('snapshotting','building','validating','activating')",
                tuple(values),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise PublicationConflict(
                    "lease", "lease_lost", f"任务 {job_id} 的 worker lease 已失效"
                )
            connection.execute(
                "UPDATE manual_publications SET status=?,candidate_release_id="
                "COALESCE(?,candidate_release_id),updated_at=? WHERE job_id=?",
                (status, fields.get("candidate_release_id"), now, job_id),
            )
            connection.commit()
        return self.get_job(job_id)

    def _block(self, job_id: str, error: PublicationError) -> PublicationJob:
        return self._finish(
            job_id,
            "blocked",
            error,
            retryable=error.code in _RETRYABLE_BLOCKED_CODES,
        )

    def _fail(self, job_id: str, error: PublicationError) -> PublicationJob:
        job = self.get_job(job_id)
        retryable = bool(error.retryable and job.attempts < job.max_attempts)
        return self._finish(job_id, "failed", error, retryable=retryable)

    def _finish(
        self,
        job_id: str,
        status: str,
        error: PublicationError,
        *,
        retryable: bool,
    ) -> PublicationJob:
        now = _utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE publication_jobs SET status=?,stage=?,error_code=?,error_message=?,"
                "retryable=?,lease_owner=NULL,lease_expires_at=NULL,finished_at=?,updated_at=?,"
                "progress_json=? WHERE job_id=?",
                (
                    status,
                    error.stage,
                    error.code,
                    str(error),
                    int(retryable),
                    now,
                    now,
                    json.dumps(error.context, ensure_ascii=False, sort_keys=True),
                    job_id,
                ),
            )
            connection.execute(
                "UPDATE manual_publications SET status=?,updated_at=? WHERE job_id=?",
                (status, now, job_id),
            )
            connection.commit()
        return self.get_job(job_id)

    def _complete(
        self,
        job_id: str,
        release_id: str,
        final_dir: str,
        report: Mapping[str, Any],
    ) -> PublicationJob:
        now = _utcnow()
        next_baseline = os.path.join(final_dir, "knowledge.db")
        if not os.path.isfile(next_baseline):
            raise PublicationValidationError(
                "activating",
                "activated_knowledge_missing",
                "激活后的 RuntimeBundle 缺少 knowledge.db，拒绝提交 active 事实",
            )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT manual_document_id,document_id,revision_id,action,requested_by "
                "FROM publication_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if job is None:
                connection.rollback()
                raise PublicationConflict(
                    "activating",
                    "publication_job_not_found",
                    f"发布任务不存在: {job_id}",
                )
            manual = connection.execute(
                "SELECT revision_history_json FROM manual_documents "
                "WHERE manual_document_id=?",
                (job["manual_document_id"],),
            ).fetchone()
            if manual is None:
                connection.rollback()
                raise PublicationConflict(
                    "activating",
                    "manual_document_not_found",
                    "激活时人工文档控制事实不存在",
                )
            history = _decode_json(manual["revision_history_json"], {})
            current = dict(history.get("current") or {})
            action = str(job["action"])
            target_state = _LIFECYCLE_TARGET_STATES.get(action, "published")
            before_state = str(current.get("state") or "draft")
            expected_source = (
                before_state == "in_review"
                if action == "publish"
                else before_state == "published"
                if action in _RETIRE_ACTIONS
                else before_state in _RETIRED_STATES
                if action == "restore"
                else False
            )
            if current.get("revision_id") != job["revision_id"] or not expected_source:
                connection.rollback()
                raise PublicationConflict(
                    "activating",
                    "manual_revision_changed",
                    "激活时人工文档 revision/state 已变化，拒绝错误回写",
                )
            current.update(
                {
                    "state": target_state,
                    "active_revision_id": job["revision_id"],
                    "active_release_id": release_id,
                    "active_lifecycle_state": target_state,
                }
            )
            history["current"] = current
            history.setdefault("history", []).append(
                {
                    "revision_id": job["revision_id"],
                    "content_hash": current.get("content_hash"),
                    "state": target_state,
                    "action": "active" if action == "publish" else f"{action}_active",
                    "actor": job["requested_by"],
                    "at": now,
                    "note": "候选 RuntimeBundle 已验证并激活",
                    "release_id": release_id,
                }
            )
            connection.execute(
                "UPDATE publication_jobs SET status='active',stage='active',"
                "candidate_release_id=?,staging_path=?,progress_json=?,retryable=0,"
                "lease_owner=NULL,lease_expires_at=NULL,activated_at=?,finished_at=?,updated_at=? "
                "WHERE job_id=?",
                (
                    release_id,
                    final_dir,
                    json.dumps(dict(report), ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                    now,
                    job_id,
                ),
            )
            connection.execute(
                "UPDATE manual_publications SET status='active',candidate_release_id=?,"
                "activated_at=?,updated_at=? WHERE job_id=?",
                (release_id, now, now, job_id),
            )
            connection.execute(
                "UPDATE manual_documents SET revision_history_json=?,reviewer=? "
                "WHERE manual_document_id=?",
                (
                    json.dumps(history, ensure_ascii=False),
                    job["requested_by"],
                    job["manual_document_id"],
                ),
            )
            connection.execute(
                "INSERT INTO audit_events(event_id,actor,action,object_type,object_id,"
                "before_json,after_json,result,related_run,occurred_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "audit-"
                    + hash_parts(
                        f"manual_{action}_activated", job_id, release_id, length=24
                    ),
                    job["requested_by"],
                    (
                        "manual_document.publication_activated"
                        if action == "publish"
                        else f"manual_document.{action}_activated"
                    ),
                    "manual_document",
                    job["manual_document_id"],
                    json.dumps(
                        {
                            "state": before_state,
                            "revision_id": job["revision_id"],
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "state": target_state,
                            "active_revision_id": job["revision_id"],
                            "active_release_id": release_id,
                        },
                        ensure_ascii=False,
                    ),
                    "ok",
                    job_id,
                    now,
                ),
            )
            connection.commit()
        # active 控制事实已持久化后再更新进程内高水位；下一 queued job 会从新
        # RuntimeBundle 备份，当前 job 已不再属于 running，运维 setter 约束不变。
        with self._baseline_lock:
            self._baseline_db_path = os.path.abspath(next_baseline)
        return self.get_job(job_id)

    # ------------------------------------------------------------------

    def _resolve_builder(self, job: PublicationJob) -> _Builder:
        if hasattr(self._builder, "build"):
            return self._builder  # type: ignore[return-value]
        resolved = self._builder(job)  # type: ignore[operator]
        if not hasattr(resolved, "build"):
            raise PublicationError(
                "building",
                "builder_not_configured",
                "发布 builder 工厂没有返回可用 IndexBuilder",
            )
        return resolved

    def _resolve_bootstrap_builder(self) -> _Builder:
        if hasattr(self._builder, "build"):
            return self._builder  # type: ignore[return-value]
        raise PublicationError(
            "building",
            "bootstrap_builder_factory_unsupported",
            "managed bootstrap 必须显式装配冻结档案的 IndexBuilder，不能依赖 publication job 工厂",
        )

    def _verify_bootstrap_parent(
        self, parent_release_id: str, baseline_db_path: str
    ) -> tuple[str | None, str]:
        if not os.path.isfile(baseline_db_path):
            raise PublicationError(
                "bootstrap",
                "baseline_missing",
                f"managed bootstrap 基线不存在: {baseline_db_path}",
            )
        if self._release_id_for_knowledge_path(baseline_db_path) is not None:
            raise PublicationConflict(
                "bootstrap",
                "parent_already_managed",
                "当前基线已经属于 managed RuntimeBundle，不得再次执行首次 bootstrap",
            )
        with self._connect() as connection:
            placeholders = ",".join("?" for _ in _RUNNING_STATUSES)
            running = connection.execute(
                f"SELECT job_id FROM publication_jobs WHERE status IN ({placeholders}) "
                "ORDER BY created_at,job_id LIMIT 1",
                tuple(sorted(_RUNNING_STATUSES)),
            ).fetchone()
            if running is not None:
                raise PublicationConflict(
                    "bootstrap",
                    "publication_job_running",
                    "存在运行中的人工发布任务，拒绝 managed bootstrap",
                    job_id=running["job_id"],
                )
            parent = connection.execute(
                "SELECT release_id,knowledge_digest,validation_passed "
                "FROM index_releases WHERE release_id=?",
                (parent_release_id,),
            ).fetchone()
            active = connection.execute(
                "SELECT release_id FROM index_releases WHERE is_active=1 ORDER BY release_id"
            ).fetchall()
        if parent is None:
            raise PublicationConflict(
                "bootstrap",
                "parent_release_not_registered",
                f"父 release 未登记: {parent_release_id}",
            )
        if not bool(parent["validation_passed"]):
            raise PublicationConflict(
                "bootstrap",
                "parent_release_not_validated",
                "managed bootstrap requires a parent that passed the global release gates",
                parent_release_id=parent_release_id,
            )
        if len(active) > 1:
            raise PublicationConflict(
                "bootstrap",
                "multiple_active_releases",
                "registry 存在多个 active release，拒绝 bootstrap",
                active_releases=[str(row["release_id"]) for row in active],
            )
        expected_active = str(active[0]["release_id"]) if active else None
        if expected_active != parent_release_id:
            raise PublicationConflict(
                "bootstrap",
                "parent_not_active",
                "显式父 release 与当前 active registry 不一致",
                expected_parent=parent_release_id,
                active_release=expected_active,
            )
        with SqliteKnowledgeStore(
            baseline_db_path, create=False, read_only=True
        ) as baseline:
            actual_digest = baseline.knowledge_digest()
        recorded_digest = str(parent["knowledge_digest"] or "")
        if not recorded_digest:
            raise PublicationConflict(
                "bootstrap",
                "parent_digest_missing",
                "managed bootstrap parent has no registered knowledge digest",
                parent_release_id=parent_release_id,
            )
        if recorded_digest != actual_digest:
            raise PublicationConflict(
                "bootstrap",
                "baseline_digest_mismatch",
                "legacy 基线摘要与父 release 登记不一致；来源修复后必须先执行 "
                "release build --embed 并激活该 validation_passed=true 的新 legacy "
                "release，再把它作为 managed bootstrap parent",
                parent_release_id=parent_release_id,
                expected_digest=recorded_digest,
                actual_digest=actual_digest,
            )
        return expected_active, actual_digest

    def _verify_managed_projection_parent(
        self, parent_release_id: str, baseline_db_path: str
    ) -> tuple[str, str]:
        """Bind a corpus successor to the one complete active managed parent."""

        expected_path = os.path.abspath(
            os.path.join(
                self._work_root, "releases", parent_release_id, "knowledge.db"
            )
        )
        resolved_baseline = os.path.abspath(baseline_db_path)
        if resolved_baseline != expected_path or not os.path.isfile(resolved_baseline):
            raise PublicationConflict(
                "corpus_projection",
                "managed_parent_path_mismatch",
                "语料投影基线必须是显式 managed 父 release 的 knowledge.db",
                expected=expected_path,
                found=resolved_baseline,
            )
        if self._release_id_for_knowledge_path(resolved_baseline) != parent_release_id:
            raise PublicationConflict(
                "corpus_projection",
                "parent_not_managed",
                "语料投影只允许从 managed RuntimeBundle 创建 successor",
            )

        with self._connect() as connection:
            placeholders = ",".join("?" for _ in _RUNNING_STATUSES)
            running = connection.execute(
                f"SELECT job_id FROM publication_jobs WHERE status IN ({placeholders}) "
                "ORDER BY created_at,job_id LIMIT 1",
                tuple(sorted(_RUNNING_STATUSES)),
            ).fetchone()
            if running is not None:
                raise PublicationConflict(
                    "corpus_projection",
                    "publication_job_running",
                    "存在运行中的人工发布任务，拒绝语料投影",
                    job_id=running["job_id"],
                )
            parent = connection.execute(
                "SELECT release_id,knowledge_digest,manifest_path,validation_passed "
                "FROM index_releases WHERE release_id=?",
                (parent_release_id,),
            ).fetchone()
            active = connection.execute(
                "SELECT release_id FROM index_releases WHERE is_active=1 "
                "ORDER BY release_id"
            ).fetchall()
        if parent is None:
            raise PublicationConflict(
                "corpus_projection",
                "parent_release_not_registered",
                f"父 release 未登记: {parent_release_id}",
            )
        if not bool(parent["validation_passed"]):
            raise PublicationConflict(
                "corpus_projection",
                "parent_release_not_validated",
                "managed 父 release 未通过发布门禁",
            )
        active_ids = [str(row["release_id"]) for row in active]
        if active_ids != [parent_release_id]:
            raise PublicationConflict(
                "corpus_projection",
                "parent_not_active",
                "显式 managed 父 release 必须是唯一活动版本",
                expected=[parent_release_id],
                found=active_ids,
            )

        manifest_path = os.path.abspath(
            str(parent["manifest_path"] or os.path.join(os.path.dirname(expected_path), "manifest.json"))
        )
        expected_manifest = os.path.join(os.path.dirname(expected_path), "manifest.json")
        if manifest_path != os.path.abspath(expected_manifest) or not os.path.isfile(
            manifest_path
        ):
            raise PublicationConflict(
                "corpus_projection",
                "parent_manifest_mismatch",
                "managed 父 release manifest 路径缺失或不一致",
            )
        manifest = _load_json_file(manifest_path)
        if manifest.get("release_id") != parent_release_id:
            raise PublicationConflict(
                "corpus_projection",
                "parent_manifest_release_mismatch",
                "managed 父 release manifest 标识不一致",
            )
        incomplete = [
            gate
            for gate in ("validation_passed", "build_ok", "quality_ok", "publishable")
            if manifest.get(gate) is not True
        ]
        if incomplete:
            raise PublicationConflict(
                "corpus_projection",
                "parent_gate_incomplete",
                "managed 父 release 门禁不完整",
                gates=incomplete,
            )
        with SqliteKnowledgeStore(
            resolved_baseline, create=False, read_only=True
        ) as baseline:
            actual_digest = baseline.knowledge_digest()
        recorded_digest = str(parent["knowledge_digest"] or "")
        if (
            not recorded_digest
            or recorded_digest != actual_digest
            or str(manifest.get("knowledge_digest") or "") != actual_digest
        ):
            raise PublicationConflict(
                "corpus_projection",
                "baseline_digest_mismatch",
                "managed 父 release 的 registry、manifest 与知识摘要不一致",
                expected=recorded_digest,
                actual=actual_digest,
            )
        return parent_release_id, actual_digest

    def _activate_bootstrap_registry(
        self,
        *,
        bootstrap_id: str,
        release_id: str,
        parent_release_id: str,
        requested_by: str,
        rules_fingerprint: str,
        final_dir: str,
        report: Mapping[str, Any],
        expected_active: str | None,
    ) -> None:
        manifest_path = os.path.join(final_dir, "manifest.json")
        manifest = _load_json_file(manifest_path)
        for gate in ("validation_passed", "build_ok", "quality_ok", "publishable"):
            if manifest.get(gate) is not True:
                raise PublicationValidationError(
                    "activating",
                    "bootstrap_not_publishable",
                    f"managed bootstrap 的 {gate} 未通过，拒绝 registry 激活",
                )
        if manifest.get("release_id") != release_id:
            raise PublicationValidationError(
                "activating", "release_id_mismatch", "promoted manifest release ID 不一致"
            )
        now = _utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                active_rows = connection.execute(
                    "SELECT release_id FROM index_releases WHERE is_active=1 ORDER BY release_id"
                ).fetchall()
                active_ids = [str(row["release_id"]) for row in active_rows]
                if active_ids == [release_id]:
                    connection.commit()
                    with self._baseline_lock:
                        self._baseline_db_path = os.path.join(final_dir, "knowledge.db")
                    return
                expected_ids = [expected_active] if expected_active else []
                if active_ids != expected_ids:
                    raise PublicationConflict(
                        "activating",
                        "active_release_changed",
                        "bootstrap 构建期间 active registry 已变化，拒绝切换",
                        expected=expected_ids,
                        found=active_ids,
                    )
                parent = connection.execute(
                    "SELECT release_id FROM index_releases WHERE release_id=?",
                    (parent_release_id,),
                ).fetchone()
                if parent is None:
                    raise PublicationConflict(
                        "activating",
                        "parent_release_disappeared",
                        "bootstrap 构建期间父 release 登记消失",
                    )
                existing = connection.execute(
                    "SELECT knowledge_digest,manifest_path,validation_passed,is_active "
                    "FROM index_releases WHERE release_id=?",
                    (release_id,),
                ).fetchone()
                if existing is not None and (
                    str(existing["knowledge_digest"] or "")
                    != str(manifest.get("knowledge_digest") or "")
                    or not bool(existing["validation_passed"])
                ):
                    raise PublicationConflict(
                        "activating",
                        "release_registry_conflict",
                        "registry 已存在同名但内容或门禁不同的 release",
                        release_id=release_id,
                    )
                connection.execute("UPDATE index_releases SET is_active=0 WHERE is_active=1")
                connection.execute(
                    "INSERT INTO index_releases("
                    "release_id,parent_release_id,knowledge_digest,rules_fingerprint,"
                    "manifest_path,quality_metrics_json,validation_passed,is_active,"
                    "built_at,activated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(release_id) DO UPDATE SET "
                    "parent_release_id=excluded.parent_release_id,"
                    "knowledge_digest=excluded.knowledge_digest,"
                    "rules_fingerprint=excluded.rules_fingerprint,"
                    "manifest_path=excluded.manifest_path,"
                    "quality_metrics_json=excluded.quality_metrics_json,"
                    "validation_passed=excluded.validation_passed,is_active=1,"
                    "built_at=excluded.built_at,activated_at=excluded.activated_at",
                    (
                        release_id,
                        parent_release_id,
                        manifest.get("knowledge_digest"),
                        rules_fingerprint,
                        manifest_path,
                        json.dumps(dict(report), ensure_ascii=False, sort_keys=True),
                        1,
                        1,
                        manifest.get("built_at") or now,
                        now,
                    ),
                )
                event_id = "audit-" + hash_parts(
                    "managed_bootstrap_activated", release_id, length=24
                )
                connection.execute(
                    "INSERT OR IGNORE INTO audit_events(event_id,actor,action,object_type,"
                    "object_id,before_json,after_json,result,related_run,occurred_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        event_id,
                        requested_by,
                        "release.managed_bootstrap_activated",
                        "index_release",
                        release_id,
                        json.dumps(
                            {"active_release_id": expected_active}, ensure_ascii=False
                        ),
                        json.dumps(
                            {
                                "active_release_id": release_id,
                                "parent_release_id": parent_release_id,
                                "manifest_path": manifest_path,
                                "gates_bypassed": False,
                            },
                            ensure_ascii=False,
                        ),
                        "ok",
                        bootstrap_id,
                        now,
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        with self._baseline_lock:
            self._baseline_db_path = os.path.join(final_dir, "knowledge.db")

    def _activate_corpus_projection_registry(
        self,
        *,
        projection_id: str,
        release_id: str,
        parent_release_id: str,
        requested_by: str,
        rules_fingerprint: str,
        final_dir: str,
        report: Mapping[str, Any],
        expected_active: str,
        policy: CorpusPolicy,
        projection_report: Mapping[str, Any],
    ) -> None:
        manifest_path = os.path.join(final_dir, "manifest.json")
        manifest = _load_json_file(manifest_path)
        for gate in ("validation_passed", "build_ok", "quality_ok", "publishable"):
            if manifest.get(gate) is not True:
                raise PublicationValidationError(
                    "activating",
                    "corpus_projection_not_publishable",
                    f"语料投影候选的 {gate} 未通过，拒绝 registry 激活",
                )
        if manifest.get("release_id") != release_id:
            raise PublicationValidationError(
                "activating",
                "release_id_mismatch",
                "语料投影 manifest release ID 不一致",
            )
        if manifest.get("corpus_profile") != policy.to_dict():
            raise PublicationValidationError(
                "activating",
                "corpus_profile_mismatch",
                "待激活候选的语料策略不一致",
            )
        if manifest.get("corpus_projection_report") != dict(projection_report):
            raise PublicationValidationError(
                "activating",
                "corpus_projection_report_mismatch",
                "待激活候选的语料投影报告不一致",
            )

        now = _utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                active_rows = connection.execute(
                    "SELECT release_id FROM index_releases WHERE is_active=1 "
                    "ORDER BY release_id"
                ).fetchall()
                active_ids = [str(row["release_id"]) for row in active_rows]
                if active_ids == [release_id]:
                    connection.commit()
                    with self._baseline_lock:
                        self._baseline_db_path = os.path.join(
                            final_dir, "knowledge.db"
                        )
                    return
                if active_ids != [expected_active]:
                    raise PublicationConflict(
                        "activating",
                        "active_release_changed",
                        "语料投影构建期间 active registry 已变化，拒绝切换",
                        expected=[expected_active],
                        found=active_ids,
                    )
                parent = connection.execute(
                    "SELECT release_id FROM index_releases WHERE release_id=?",
                    (parent_release_id,),
                ).fetchone()
                if parent is None:
                    raise PublicationConflict(
                        "activating",
                        "parent_release_disappeared",
                        "语料投影构建期间父 release 登记消失",
                    )
                existing = connection.execute(
                    "SELECT knowledge_digest,manifest_path,validation_passed,is_active "
                    "FROM index_releases WHERE release_id=?",
                    (release_id,),
                ).fetchone()
                if existing is not None and (
                    str(existing["knowledge_digest"] or "")
                    != str(manifest.get("knowledge_digest") or "")
                    or not bool(existing["validation_passed"])
                ):
                    raise PublicationConflict(
                        "activating",
                        "release_registry_conflict",
                        "registry 已存在同名但内容或门禁不同的语料投影 release",
                        release_id=release_id,
                    )
                connection.execute(
                    "UPDATE index_releases SET is_active=0 WHERE is_active=1"
                )
                connection.execute(
                    "INSERT INTO index_releases("
                    "release_id,parent_release_id,knowledge_digest,rules_fingerprint,"
                    "manifest_path,quality_metrics_json,validation_passed,is_active,"
                    "built_at,activated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(release_id) DO UPDATE SET "
                    "parent_release_id=excluded.parent_release_id,"
                    "knowledge_digest=excluded.knowledge_digest,"
                    "rules_fingerprint=excluded.rules_fingerprint,"
                    "manifest_path=excluded.manifest_path,"
                    "quality_metrics_json=excluded.quality_metrics_json,"
                    "validation_passed=excluded.validation_passed,is_active=1,"
                    "built_at=excluded.built_at,activated_at=excluded.activated_at",
                    (
                        release_id,
                        parent_release_id,
                        manifest.get("knowledge_digest"),
                        rules_fingerprint,
                        manifest_path,
                        json.dumps(dict(report), ensure_ascii=False, sort_keys=True),
                        1,
                        1,
                        manifest.get("built_at") or now,
                        now,
                    ),
                )
                event_id = "audit-" + hash_parts(
                    "managed_corpus_projection_activated", release_id, length=24
                )
                connection.execute(
                    "INSERT OR IGNORE INTO audit_events(event_id,actor,action,object_type,"
                    "object_id,before_json,after_json,result,related_run,occurred_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        event_id,
                        requested_by,
                        "release.corpus_projection_activated",
                        "index_release",
                        release_id,
                        json.dumps(
                            {"active_release_id": expected_active},
                            ensure_ascii=False,
                        ),
                        json.dumps(
                            {
                                "active_release_id": release_id,
                                "parent_release_id": parent_release_id,
                                "manifest_path": manifest_path,
                                "corpus_profile": policy.to_dict(),
                                "projection_report": dict(projection_report),
                                "gates_bypassed": False,
                            },
                            ensure_ascii=False,
                        ),
                        "ok",
                        projection_id,
                        now,
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        with self._baseline_lock:
            self._baseline_db_path = os.path.join(final_dir, "knowledge.db")

    def _index_input_digest(
        self, db_path: str, rules_fingerprint: str, builder: _Builder
    ) -> str:
        digest = hashlib.sha256()
        digest.update(b"index-input-1.0.0\n")
        connection = sqlite3.connect(
            f"file:{Path(db_path).as_posix()}?mode=ro", uri=True
        )
        try:
            for table, order in (
                ("documents", "document_id"),
                ("chunks", "chunk_id"),
                ("symbols", "symbol_id"),
                ("manual_documents", "manual_document_id"),
            ):
                columns = [
                    row[1]
                    for row in connection.execute(f'PRAGMA table_info("{table}")')
                ]
                digest.update((table + "\0" + "\0".join(columns) + "\n").encode())
                for row in connection.execute(
                    f'SELECT * FROM "{table}" ORDER BY "{order}"'
                ):
                    digest.update(_canonical_row(row))
        finally:
            connection.close()
        profile = {
            "rules_fingerprint": rules_fingerprint,
            "builder": type(builder).__qualname__,
            # IndexBuilder exposes these stable identity inputs.  ``getattr`` keeps
            # legacy/test builders source-compatible while still making their
            # absence explicit in the digest profile rather than inventing values.
            "index_builder_version": getattr(builder, "index_builder_version", None),
            "search_contract_version": getattr(
                builder, "search_contract_version", None
            ),
        }
        profile.update(
            {
                "config": getattr(builder, "_config", None),
                "sources": getattr(builder, "_sources", None),
                "retrieval_profile_version": getattr(
                    builder, "_retrieval_profile_version", None
                ),
                "analyzer_profile": getattr(
                    getattr(builder, "_analyzer", None), "profile", None
                ),
                "embedding_profile": (
                    builder._embedder.profile()
                    if getattr(builder, "_embedder", None) is not None
                    else None
                ),
            }
        )
        digest.update(
            json.dumps(
                profile,
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("ascii")
        )
        return digest.hexdigest()

    def _validate_parent_embedding_profile(
        self, job: PublicationJob, result: Any
    ) -> None:
        """managed 父 release 存在时禁止静默更换嵌入模型、维度或截断规则。"""
        self._validate_embedding_profile(job.parent_release_id, result)

    def _validate_embedding_profile(
        self, parent_release_id: str, result: Any
    ) -> None:
        """Do not silently change vector space relative to a managed parent."""
        path = os.path.join(
            self._work_root, "releases", parent_release_id, "manifest.json"
        )
        if not os.path.exists(path):
            # legacy bootstrap 没有 managed manifest；部署层必须显式选择该模式。
            return
        parent = _load_json_file(path)
        parent_profile = dict(parent.get("embedding_profile") or {})
        candidate_profile = dict(getattr(result, "embedding_profile", None) or {})
        # vector_count describes release membership, not the frozen model contract.
        parent_profile.pop("vector_count", None)
        candidate_profile.pop("vector_count", None)
        if parent_profile != candidate_profile:
            raise PublicationValidationError(
                "building",
                "embedding_profile_changed",
                "候选嵌入档案与父 release 不一致，拒绝静默换模",
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._control_db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    def _ensure_schema(self) -> None:
        """只验证正式 migration 结果，不在服务启动时偷偷改 schema。"""
        required = {
            "publication_jobs": set(_DB_JOB_COLUMNS),
            "manual_publications": {
                "manual_document_id",
                "revision_id",
                "document_id",
                "job_id",
                "status",
                "parent_release_id",
                "candidate_release_id",
                "approved_by",
                "approved_at",
                "authorization_decision",
                "authorization_basis",
                "activated_at",
                "created_at",
                "updated_at",
            },
            "manual_documents": {
                "manual_document_id",
                "document_id",
                "authorization",
                "reviewer",
                "revision_history_json",
            },
            "audit_events": {
                "event_id",
                "actor",
                "action",
                "object_type",
                "object_id",
                "before_json",
                "after_json",
                "result",
                "related_run",
                "occurred_at",
            },
        }
        with self._connect() as connection:
            version = connection.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
            found_version = version[0] if version else None
            missing: dict[str, list[str]] = {}
            for table, expected in required.items():
                actual = {
                    row[1]
                    for row in connection.execute(f'PRAGMA table_info("{table}")')
                }
                absent = sorted(expected - actual)
                if absent:
                    missing[table] = absent
        if found_version != KNOWLEDGE_SCHEMA_VERSION or missing:
            raise PublicationError(
                "migration",
                "schema_migration_required",
                "控制库未完成 publication schema 正式迁移",
                retryable=False,
                expected_version=KNOWLEDGE_SCHEMA_VERSION,
                found_version=found_version,
                missing_columns=missing,
            )


# ----------------------------------------------------------------------


def _job_from_row(row: sqlite3.Row) -> PublicationJob:
    values: dict[str, Any] = {}
    for field_name, column_name in zip(_JOB_COLUMNS, _DB_JOB_COLUMNS):
        raw = row[column_name]
        if field_name == "progress":
            values[field_name] = _decode_json(raw, {})
        elif field_name == "retryable":
            values[field_name] = bool(raw)
        else:
            values[field_name] = raw
    values["attempts"] = int(values["attempts"] or 0)
    values["max_attempts"] = int(values["max_attempts"] or 0)
    return PublicationJob(**values)


def _decode_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return default


def _load_json_file(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise PublicationValidationError(
            "validating",
            "manifest_invalid",
            f"JSON 资产不可读取: {os.path.basename(path)}",
        ) from exc
    if not isinstance(payload, dict):
        raise PublicationValidationError(
            "validating",
            "manifest_invalid",
            f"JSON 资产不是对象: {os.path.basename(path)}",
        )
    return payload


def _write_json_atomic(path: str, payload: Mapping[str, Any]) -> None:
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _asset_manifest(
    bundle_dir: str, require_vectors: bool
) -> dict[str, dict[str, Any]]:
    names = list(_BUNDLE_ASSETS)
    if not require_vectors:
        names = [
            name
            for name in names
            if name not in ("vectors.npy", "vector_ids.json")
            or os.path.exists(os.path.join(bundle_dir, name))
        ]
    assets: dict[str, dict[str, Any]] = {}
    for name in names:
        path = os.path.join(bundle_dir, name)
        if not os.path.isfile(path):
            raise PublicationValidationError(
                "validating", "asset_missing", f"RuntimeBundle 缺少资产: {name}"
            )
        assets[name] = {
            "path": name,
            "size": os.path.getsize(path),
            "sha256": _sha256(path),
        }
    return assets


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _canonical_row(row: Sequence[Any]) -> bytes:
    values = []
    for value in row:
        if isinstance(value, bytes):
            values.append({"bytes": value.hex()})
        elif isinstance(value, float) and not math.isfinite(value):
            values.append(repr(value))
        else:
            values.append(value)
    return (
        json.dumps(values, ensure_ascii=True, separators=(",", ":"), default=str) + "\n"
    ).encode("ascii")


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def _projection_object_violations(
    connection: sqlite3.Connection,
) -> list[tuple[str, str, str]]:
    """Return non-internal SQLite objects outside the public projection schema."""

    violations: list[tuple[str, str, str]] = []
    rows = connection.execute(
        r"SELECT type,name,tbl_name FROM sqlite_master "
        r"WHERE name NOT LIKE 'sqlite\_%' ESCAPE '\' "
        "ORDER BY type,name"
    ).fetchall()
    for object_type, name, table_name in rows:
        allowed = bool(
            (object_type == "table" and name in _PUBLIC_PROJECTION_TABLES)
            or (
                object_type == "index"
                and name in _PUBLIC_PROJECTION_INDEXES
                and table_name in _PUBLIC_PROJECTION_TABLES
            )
        )
        if not allowed:
            violations.append((str(object_type), str(name), str(table_name or "")))
    return violations


def _drop_non_public_projection_objects(connection: sqlite3.Connection) -> None:
    """Apply the default-deny public RuntimeBundle object allowlist."""

    # Drop non-table objects first so a future view/trigger cannot retain SQL text
    # or dependencies after its private backing table is removed.
    for object_type, name, _ in _projection_object_violations(connection):
        if object_type not in {"index", "trigger", "view"}:
            continue
        keyword = {"index": "INDEX", "trigger": "TRIGGER", "view": "VIEW"}[
            object_type
        ]
        connection.execute(f"DROP {keyword} IF EXISTS {_quote_identifier(name)}")

    tables = connection.execute(
        r"SELECT name,coalesce(sql,'') FROM sqlite_master "
        r"WHERE type='table' AND name NOT LIKE 'sqlite\_%' ESCAPE '\'"
    ).fetchall()
    # Dropping an unknown FTS virtual table also drops its shadow tables.  Process
    # virtual parents first, then skip shadow names that disappeared with them.
    tables = sorted(
        tables,
        key=lambda row: (
            0 if "CREATE VIRTUAL TABLE" in str(row[1]).upper() else 1,
            str(row[0]),
        ),
    )
    for name, _ in tables:
        if name in _PUBLIC_PROJECTION_TABLES or not _table_exists(connection, str(name)):
            continue
        connection.execute(f"DROP TABLE {_quote_identifier(str(name))}")


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _delete_projected_document(
    connection: sqlite3.Connection,
    document_id: str,
    repo_path: str,
    file_path: str,
) -> None:
    """Remove an unpublished manual document from a private projection only."""

    chunk_ids = [
        str(row[0])
        for row in connection.execute(
            "SELECT chunk_id FROM chunks WHERE document_id=?", (document_id,)
        )
    ]
    for start in range(0, len(chunk_ids), 500):
        batch = chunk_ids[start : start + 500]
        placeholders = ",".join("?" for _ in batch)
        connection.execute(
            f"DELETE FROM chunks_fts WHERE chunk_id IN ({placeholders})", batch
        )
        connection.execute(
            f"DELETE FROM relations WHERE source IN ({placeholders}) "
            f"OR target IN ({placeholders})",
            [*batch, *batch],
        )
    connection.execute("DELETE FROM chunks WHERE document_id=?", (document_id,))
    connection.execute("DELETE FROM sections WHERE document_id=?", (document_id,))
    connection.execute(
        "DELETE FROM document_revisions WHERE document_id=?", (document_id,)
    )
    connection.execute("DELETE FROM dedup_members WHERE document_id=?", (document_id,))
    connection.execute(
        "DELETE FROM dedup_not_merged WHERE document_id=?", (document_id,)
    )
    connection.execute("DELETE FROM tombstones WHERE document_id=?", (document_id,))
    symbol_ids = [
        str(row[0])
        for row in connection.execute(
            "SELECT symbol_id FROM symbols WHERE repo_path=? AND file_path=?",
            (repo_path, file_path),
        )
    ]
    for start in range(0, len(symbol_ids), 500):
        batch = symbol_ids[start : start + 500]
        placeholders = ",".join("?" for _ in batch)
        connection.execute(
            f"DELETE FROM symbols_fts WHERE symbol_id IN ({placeholders})", batch
        )
    connection.execute(
        "DELETE FROM symbols WHERE repo_path=? AND file_path=?", (repo_path, file_path)
    )
    file_endpoint = f"file:{repo_path}#{file_path}"
    connection.execute(
        "DELETE FROM relations WHERE source IN (?,?) OR target IN (?,?)",
        (document_id, file_endpoint, document_id, file_endpoint),
    )
    connection.execute("DELETE FROM documents WHERE document_id=?", (document_id,))
    connection.execute(
        "DELETE FROM dedup_clusters WHERE cluster_id NOT IN "
        "(SELECT DISTINCT cluster_id FROM dedup_members)"
    )


def _checkpoint(path: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.commit()
    finally:
        connection.close()


def _is_within(path: str, parent: str) -> bool:
    try:
        return os.path.commonpath(
            (os.path.abspath(path), os.path.abspath(parent))
        ) == os.path.abspath(parent)
    except ValueError:
        return False


def _utcnow() -> str:
    # 项目既有审计/发布事实统一保存本地时区偏移；保持同一偏移后 ISO 文本排序
    # 才与真实时间顺序一致（混用 +00:00/+08:00 会把后写事件排到前面）。
    return datetime.now(UTC).astimezone().isoformat(timespec="microseconds")


def _after_seconds(seconds: int) -> str:
    return (
        (datetime.now(UTC) + timedelta(seconds=seconds))
        .astimezone()
        .isoformat(timespec="microseconds")
    )
