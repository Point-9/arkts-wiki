"""快照构建（对应 ARCHITECTURE.md §12 `extract_snapshot.py` 的去向）。

把来源在某一固定内容状态下的入库判定固化为不可变产物：

    work/snapshots/<snapshot_id>/files.jsonl     每个条目一条记录，含判定与原因
    work/snapshots/<snapshot_id>/snapshot.json   元数据、规则版本与统计
    work/staging/<snapshot_id>/                  入库文件的物化内容，供解析器读取

覆盖需求：DAT-002、DAT-010（失败与超限不静默丢弃）、DAT-011（同来源同规则结果一致）、
MIG-003（无工作区读取）、MIG-005（以规则过滤而非删文件）、SCP-007~010、NFR-SEC-003。

git 与文件两类来源在此处走**同一条路径**：差异全部封装在 :mod:`.sources` 的读取器里。
重构前两条路径各写一遍，判定逻辑已开始漂移；合并后任何规则修订只需改一处。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import time
from datetime import datetime, timezone

from ..errors import FailureCollector
from ..logging_setup import StageLogger
from ..metrics import metrics
from ..safety import PathSafety, rmtree_force
from .contracts import SnapshotFile, SnapshotMeta
from .fileclass import ARKTS_LANGUAGE_VERSION_BY_CATEGORY, CLASSIFICATION_VERSION, classify
from .scope import ScopeRules, classify_entry, summarize
from .sources import SourceEntry, SourceReader
from .text import json_line

__all__ = ["SnapshotBuilder", "SnapshotResult", "SNAPSHOT_BUILDER_VERSION"]

SNAPSHOT_BUILDER_VERSION = "snapshot-1.0.0"
SCHEMA_VERSION = 1


def _utcnow() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclasses.dataclass(frozen=True, slots=True)
class SnapshotResult:
    snapshot_id: str
    snapshot_dir: str
    stage_dir: str | None
    meta: SnapshotMeta
    files: tuple[SnapshotFile, ...]
    counts: dict
    included_manifest_digest: str
    materialized: int
    failures: tuple[dict, ...]

    @property
    def status(self) -> str:
        return "ok" if not self.failures else "ok_with_failures"


class SnapshotBuilder:
    """把一个来源在固定内容状态下的判定与内容固化为快照。"""

    def __init__(
        self,
        ingest_rules: dict,
        snapshot_root: str,
        stage_root: str,
        *,
        materialize: bool = True,
        rules_fingerprint: str | None = None,
    ) -> None:
        self._rules_config = ingest_rules
        self._snapshot_root = os.path.abspath(snapshot_root)
        self._stage_root = os.path.abspath(stage_root)
        self._materialize = materialize
        self._rules_fingerprint = rules_fingerprint
        self._log = StageLogger("ingest.snapshot")

    def build(
        self,
        source: dict,
        reader: SourceReader,
        document_exclusions: dict[str, dict] | None = None,
    ) -> SnapshotResult:
        started = time.perf_counter()
        rules = ScopeRules(self._rules_config, source.get("path_scopes") or [])
        exclusions = document_exclusions or {}

        entries = reader.entries()
        decided = self._decide(entries, reader, rules, exclusions)
        files = tuple(item for _, item in sorted(decided, key=lambda pair: pair[1].path))

        manifest_digest = _manifest_digest(files)
        snapshot_id = f"{source['id']}__{reader.snapshot_suffix(manifest_digest)}"
        snapshot_dir = PathSafety.assert_within(
            os.path.join(self._snapshot_root, snapshot_id), self._snapshot_root
        )
        stage_dir = PathSafety.assert_within(
            os.path.join(self._stage_root, snapshot_id), self._stage_root
        )

        os.makedirs(snapshot_dir, exist_ok=True)
        _write_jsonl(os.path.join(snapshot_dir, "files.jsonl"), (item.to_dict() for item in files))

        materialized, failures = 0, []
        if self._materialize:
            materialized, failures = self._materialize_files(reader, decided, stage_dir)

        counts = summarize(files)
        meta = self._build_meta(source, reader, snapshot_id, manifest_digest)
        snapshot_doc = {
            "schema_version": SCHEMA_VERSION,
            "builder_version": SNAPSHOT_BUILDER_VERSION,
            **dataclasses.asdict(meta),
            **reader.describe(),
            "authority_level": source.get("authority_level"),
            "corpus_dialect": source.get("corpus_dialect"),
            "lifecycle_state": source.get("lifecycle_state"),
            "arkts_language_version": source.get("arkts_language_version"),
            "upstream_url": source.get("upstream_url"),
            "upstream_url_status": source.get("upstream_url_status", "pending_admin"),
            "created_at": meta.created_at or _utcnow(),
            "rules": dict(meta.rules),
            "counts": counts,
            "materialization": {
                "enabled": self._materialize,
                "stage_dir": stage_dir if self._materialize else None,
                "materialized": materialized,
                "failures": failures,
            },
            "included_manifest_digest": manifest_digest,
            "elapsed_seconds": round(time.perf_counter() - started, 1),
        }
        _write_json(os.path.join(snapshot_dir, "snapshot.json"), snapshot_doc)

        metrics.increment("ingest.snapshots_built")
        metrics.set_gauge("ingest.snapshot_included_files", counts["included"], source=source["id"])
        self._log.info(
            "snapshot_built",
            snapshot_id=snapshot_id,
            included=counts["included"],
            excluded=counts["excluded"],
            deferred=counts["deferred"],
            materialized=materialized,
            failures=len(failures),
        )
        return SnapshotResult(
            snapshot_id=snapshot_id,
            snapshot_dir=snapshot_dir,
            stage_dir=stage_dir if self._materialize else None,
            meta=meta,
            files=files,
            counts=counts,
            included_manifest_digest=manifest_digest,
            materialized=materialized,
            failures=tuple(failures),
        )

    # -- 内部 -----------------------------------------------------------

    def _decide(
        self,
        entries: list[SourceEntry],
        reader: SourceReader,
        rules: ScopeRules,
        exclusions: dict[str, dict],
    ) -> list[tuple[SourceEntry, SnapshotFile]]:
        decided: list[tuple[SourceEntry, SnapshotFile]] = []
        for entry in entries:
            category = classify(os.path.basename(entry.path))
            verdict = classify_entry(
                path=entry.path,
                mode=entry.mode,
                size=entry.size,
                blob_oid=entry.blob_oid,
                category=category,
                rules=rules,
                document_exclusions=exclusions,
                arkts_language_version=ARKTS_LANGUAGE_VERSION_BY_CATEGORY.get(category),
            )
            if verdict.included and verdict.blob_oid is None:
                # 文件来源的内容标识需读内容才能得到，因此只对入库项计算，
                # 避免为被排除的大文件付出无谓的读取代价。
                verdict = dataclasses.replace(verdict, blob_oid=reader.blob_oid(entry))
            decided.append((entry, verdict))
        return decided

    def _materialize_files(
        self,
        reader: SourceReader,
        decided: list[tuple[SourceEntry, SnapshotFile]],
        stage_dir: str,
    ) -> tuple[int, list[dict]]:
        rmtree_force(stage_dir)
        os.makedirs(stage_dir, exist_ok=True)
        collector = FailureCollector("ingest.materialize")
        count = 0
        with reader.open() as content:
            for entry, verdict in decided:
                if not verdict.included:
                    continue
                try:
                    _safe_write(stage_dir, verdict.path, content.read(entry))
                    count += 1
                except Exception as exc:  # noqa: BLE001 - 单文件失败必须记录而非中断（DAT-010）
                    collector.capture(verdict.path, exc)
        failures = [item.to_dict() for item in collector]
        return count, failures

    def _build_meta(
        self,
        source: dict,
        reader: SourceReader,
        snapshot_id: str,
        manifest_digest: str,
    ) -> SnapshotMeta:
        described = reader.describe()
        return SnapshotMeta(
            snapshot_id=snapshot_id,
            source_id=source["id"],
            repo_path=source.get("repo_path") or source["root_path"],
            source_kind=reader.source_kind,
            commit=described.get("commit"),
            tree=described.get("tree"),
            content_digest=manifest_digest,
            source_commit_committed_at=described.get("source_commit_committed_at"),
            authority_level=source.get("authority_level"),
            corpus_dialect=source.get("corpus_dialect"),
            lifecycle_state=source.get("lifecycle_state"),
            arkts_language_version=source.get("arkts_language_version"),
            upstream_url=source.get("upstream_url"),
            upstream_url_status=source.get("upstream_url_status", "pending_admin"),
            created_at=source.get("fetched_at") or source.get("created_at"),
            rules={
                "ingest_rules_version": self._rules_config["rules_version"],
                "classification_version": CLASSIFICATION_VERSION,
                "rules_fingerprint": self._rules_fingerprint,
                "path_scopes": source.get("path_scopes") or [],
            },
        )


def _manifest_digest(files: tuple[SnapshotFile, ...]) -> str:
    """入库内容清单摘要：只覆盖入库项的路径与内容标识。

    同一来源在同一内容状态下必须得到同一摘要（DAT-011）；被排除项不参与，
    因为排除规则的调整不应改变"内容是否变化"的判断。
    """
    digest = hashlib.sha256()
    for item in files:
        if item.included:
            digest.update(f"{item.path}\0{item.blob_oid}\n".encode())
    return digest.hexdigest()


def _safe_write(stage_dir: str, relpath: str, data: bytes) -> None:
    verdict = PathSafety.check_relpath(relpath)
    if not verdict.ok:
        raise ValueError(f"拒绝物化不安全路径 {relpath}: {verdict.reason}")
    target = PathSafety.assert_within(os.path.join(stage_dir, relpath.replace("/", os.sep)), stage_dir)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as handle:
        handle.write(data)


def _write_jsonl(path: str, records) -> None:
    with open(path, "wb") as handle:
        for record in records:
            handle.write(json_line(record))


def _write_json(path: str, document: dict) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
