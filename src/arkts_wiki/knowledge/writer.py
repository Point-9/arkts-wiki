"""把 :class:`KnowledgeDelta` 应用到知识库（L3 写侧）。

本模块只表达**一个增量意味着什么**，不含任何 SQL：具体怎么存由
:class:`~arkts_wiki.knowledge.store.KnowledgeStore` 负责。这条界线让后端
从 SQLite 换到 PostgreSQL 时，写入策略无需改动。

一个增量落地必须同时完成三件事，缺一就会让知识库自相矛盾：

1. 实体表按主键覆盖写；
2. 检索索引随实体同步——漏维护的表现是"删掉的内容仍能搜到"；
3. 墓碑生效——文档行保留以便旧 ``snapshot_url`` 仍可解析并提示已移除，
   但其切片必须清除，否则已删除的正文会继续出现在检索结果里。

整个应用过程在单个事务内完成：中途失败必须整体回滚，
半应用的增量比没有应用更难排查。
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..logging_setup import StageLogger
from ..metrics import metrics, timed
from .delta import KnowledgeDelta
from .store import KnowledgeStore, StoreReport

__all__ = ["DeltaWriter", "ApplyResult"]


def _utcnow() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class ApplyResult:
    __slots__ = ("delta_id", "report", "counts", "tombstoned", "chunks_removed", "already_applied")

    def __init__(
        self,
        delta_id: str,
        report: StoreReport,
        counts: dict[str, int],
        tombstoned: int,
        chunks_removed: int,
        already_applied: bool,
    ) -> None:
        self.delta_id = delta_id
        self.report = report
        self.counts = counts
        self.tombstoned = tombstoned
        self.chunks_removed = chunks_removed
        self.already_applied = already_applied

    def to_dict(self) -> dict:
        return {
            "delta_id": self.delta_id,
            "already_applied": self.already_applied,
            "counts": self.counts,
            "tombstoned": self.tombstoned,
            "chunks_removed": self.chunks_removed,
            "store": self.report.to_dict(),
        }


class DeltaWriter:
    def __init__(self, store: KnowledgeStore) -> None:
        self._store = store
        self._log = StageLogger("knowledge.writer")

    def apply(self, delta: KnowledgeDelta) -> ApplyResult:
        delta_id = delta.delta_id
        already = self._store.is_delta_applied(delta_id)
        report = StoreReport()

        with timed("knowledge.apply_delta"):
            try:
                for section, records in delta.iter_sections():
                    report.add(self._store.upsert(section, records))
                self._store.sync_chunk_index(delta.upserts.get("chunks") or ())
                self._store.sync_symbol_index(delta.upserts.get("symbols") or ())

                if delta.cluster_updates:
                    report.add(self._store.upsert("dedup_clusters", delta.cluster_updates))
                self._store.upsert_dedup_members(delta.cluster_members)
                self._store.record_not_merged(delta.not_merged)

                tombstoned, chunks_removed = self._store.apply_tombstones(
                    [stone.to_dict() for stone in delta.tombstones]
                )
                self._store.mark_delta_applied(delta_id, _utcnow())
                self._store.commit()
            except Exception:
                # 半应用的增量比未应用更难排查，中途失败必须整体回滚
                self._store.rollback()
                raise

        counts = delta.counts()
        if report.total_collisions:
            metrics.increment("knowledge.delta_with_collisions")
        self._log.info(
            "delta_applied",
            delta_id=delta_id,
            already_applied=already,
            collisions=report.total_collisions,
            tombstoned=tombstoned,
            **counts,
        )
        return ApplyResult(delta_id, report, counts, tombstoned, chunks_removed, already)
