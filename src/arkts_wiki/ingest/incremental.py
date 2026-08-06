"""增量摄取（ARCHITECTURE.md §10 P3）。

只处理变更集里的文件，未变更文件的知识行原样留在库中。

**I3 由构造保证**：增量与全量共用同一批解析器、同一个装配器、同一段全局对账，
差别只在"喂给装配器多少文件"。若两条路径各写一份逻辑，摘要迟早不等，
而且不等时只知道结果不同，看不出是哪一边错了。

三件容易被忽略的事：

* **删除要清干净**。墓碑只处理文档与切片；符号与关系必须按文件整体清除，
  否则被删掉的声明文件的符号会永远留在检索结果里。
* **修改要先清后写**。改动后的文件可能产出更少的切片或符号，
  只覆盖不删除会留下上一版的残余记录。
* **重命名产出低置信度关系**。路径变化必然是新身份（§4.7），
  旧路径立碑、新路径新建，``superseded_by`` 只承载"可能是同一份内容"的线索。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..identity import document_id, relation_id
from ..knowledge.delta import KnowledgeDelta, Tombstone
from ..knowledge.reconcile import ReconcileReport, reconcile_store
from ..knowledge.relations import SymbolIndex
from ..knowledge.store import SqliteKnowledgeStore
from ..knowledge.writer import ApplyResult, DeltaWriter
from ..logging_setup import StageLogger
from ..metrics import metrics, timed
from ..sync.changeset import ChangeSet
from .contracts import ParseContext, ParseResult, SnapshotFile

__all__ = ["IncrementalIngest", "IncrementalResult", "INCREMENTAL_VERSION"]

INCREMENTAL_VERSION = "incremental-1.0.0"

_SUPERSEDED_KIND = "superseded_by"


def _utcnow() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class IncrementalResult:
    snapshot_id: str
    parsed_files: int = 0
    removed_files: int = 0
    tombstoned: int = 0
    removed_artifacts: dict[str, int] = field(default_factory=dict)
    failures: list[dict] = field(default_factory=list)
    deferred: list[dict] = field(default_factory=list)
    applied: ApplyResult | None = None
    reconcile: ReconcileReport | None = None

    def to_dict(self) -> dict:
        return {
            "incremental_version": INCREMENTAL_VERSION,
            "snapshot_id": self.snapshot_id,
            "parsed_files": self.parsed_files,
            "removed_files": self.removed_files,
            "tombstoned": self.tombstoned,
            "removed_artifacts": self.removed_artifacts,
            "failures": len(self.failures),
            "deferred": len(self.deferred),
            "applied": self.applied.to_dict() if self.applied else None,
            "reconcile": self.reconcile.to_dict() if self.reconcile else None,
        }


class IncrementalIngest:
    """把一个变更集应用到已有知识库。"""

    def __init__(self, registry, assembler, *, log_name: str = "ingest.incremental") -> None:
        self._registry = registry
        self._assembler = assembler
        self._log = StageLogger(log_name)

    def apply(
        self,
        changeset: ChangeSet,
        snapshot,
        ctx: ParseContext,
        db_path: str,
        *,
        profiles: dict | None = None,
        snapshot_files: list[dict] | None = None,
    ) -> IncrementalResult:
        result = IncrementalResult(snapshot_id=snapshot.snapshot_id)
        repo_path = snapshot.repo_path

        touched = set(changeset.paths("A", "M"))
        removed = changeset.paths("D")
        targets = [item for item in ctx.files if item.included and item.path in touched]

        with timed("ingest.incremental"):
            parsed = self._registry.parse_all(ctx, targets)
            result.parsed_files = len(targets)
            result.failures.extend(parsed.failures)
            result.deferred.extend(parsed.deferred)

            delta, assembly = self._assembler.assemble(
                [_snapshot_dict(snapshot)],
                {snapshot.snapshot_id: {
                    section: list(parsed.records(section)) for section in ParseResult.SECTIONS
                }},
                snapshot_files={snapshot.snapshot_id: snapshot_files or []},
                profiles=profiles,
                symbol_index=None,
            )
            self._add_tombstones(delta, changeset, repo_path)
            self._add_superseded_relations(delta, changeset, repo_path)

            with SqliteKnowledgeStore(db_path) as store:
                # 先清后写：改动后的文件可能产出更少的记录，只覆盖会留下上一版残余
                stale = sorted(touched | set(removed))
                result.removed_artifacts = store.remove_file_artifacts(repo_path, stale)
                result.applied = DeltaWriter(store).apply(delta)
                result.tombstoned = result.applied.tombstoned
                result.reconcile = reconcile_store(store)
                store.commit()

        result.removed_files = len(removed)
        metrics.increment("ingest.incremental_runs")
        self._log.info(
            "incremental_applied",
            snapshot_id=snapshot.snapshot_id,
            parsed=result.parsed_files,
            removed=result.removed_files,
            tombstoned=result.tombstoned,
            failures=len(result.failures),
        )
        return result

    # -- 内部 -----------------------------------------------------------

    def _add_tombstones(self, delta: KnowledgeDelta, changeset: ChangeSet, repo_path: str) -> None:
        for path in changeset.paths("D"):
            delta.tombstones.append(
                Tombstone(
                    document_id=document_id(repo_path, path),
                    last_revision_id=None,
                    repo_path=repo_path,
                    file_path=path,
                    deleted_commit=changeset.new_commit,
                    deleted_at=_utcnow(),
                    reason="deleted_upstream",
                    superseded_by=_superseded_target(changeset, path, repo_path),
                )
            )

    def _add_superseded_relations(
        self, delta: KnowledgeDelta, changeset: ChangeSet, repo_path: str
    ) -> None:
        """重命名只产出低置信度线索，不改变文档身份（§4.7）。"""
        for rename in changeset.rename_relations:
            source = f"file:{repo_path}#{rename.source_path}"
            target = f"file:{repo_path}#{rename.target_path}"
            delta.records("relations").append(
                {
                    "schema_version": 1,
                    "relation_id": relation_id(_SUPERSEDED_KIND, source, target),
                    "kind": _SUPERSEDED_KIND,
                    "source": source,
                    "target": target,
                    "confidence": round(rename.confidence, 4),
                    "evidence": (
                        f"git 判定为重命名，相似度 {rename.similarity}%"
                        + ("" if rename.same_directory else "；跨目录，置信度已折减")
                    ),
                    "similarity": rename.similarity,
                    "same_directory": rename.same_directory,
                    "repo_path": repo_path,
                    "snapshot_id": changeset.new_commit,
                }
            )


def _superseded_target(changeset: ChangeSet, path: str, repo_path: str) -> str | None:
    for rename in changeset.rename_relations:
        if rename.source_path == path:
            return document_id(repo_path, rename.target_path)
    return None


def _snapshot_dict(snapshot) -> dict:
    return {
        "snapshot_id": snapshot.snapshot_id,
        "source_id": snapshot.source_id,
        "repo_path": snapshot.repo_path,
        "source_kind": snapshot.source_kind,
        "commit": snapshot.commit,
        "content_digest": snapshot.content_digest,
        "source_commit_committed_at": snapshot.source_commit_committed_at,
        "authority_level": snapshot.authority_level,
        "corpus_dialect": snapshot.corpus_dialect,
        "lifecycle_state": snapshot.lifecycle_state,
        "arkts_language_version": snapshot.arkts_language_version,
        "upstream_url": snapshot.upstream_url,
        "upstream_url_status": snapshot.upstream_url_status,
        "created_at": snapshot.created_at,
        "rules": snapshot.rules,
    }
