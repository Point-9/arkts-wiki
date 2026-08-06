"""L3 → L4 的知识增量（ARCHITECTURE.md §3.3）。

**不变式：幂等且可重放** —— 同一 delta 应用两次，知识库状态必须相同。
这不是"最好如此"，而是增量链路能否安全重试的前提：网络中断、进程被杀、
人工重跑都会导致同一 delta 被应用多次，若不幂等就只能靠人工比对来收拾。

实现幂等的三条约束：

1. ``upserts`` 全部按主键覆盖写，不做累加语义；
2. ``tombstones`` 只标记删除，不物理清除历史，重复标记结果相同；
3. delta 自身携带 ``delta_id``（内容派生），应用前可查是否已应用过。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Iterator, Sequence

from ..identity import hash_parts
from ..errors import ContractViolation

__all__ = ["KnowledgeDelta", "Tombstone", "AffectedScope", "DELTA_VERSION"]

DELTA_VERSION = "delta-1.0.0"

UPSERT_SECTIONS = (
    "repositories",
    "source_snapshots",
    "file_revisions",
    "chunking_profiles",
    "documents",
    "document_revisions",
    "sections",
    "chunks",
    "symbols",
    "relations",
)


@dataclass(frozen=True, slots=True)
class Tombstone:
    """文档消失的墓碑。

    文档身份由 ``repo_path + file_path`` 决定，路径变化必然产生新身份
    （ARCHITECTURE §4.7）。因此重命名在这里表现为"旧路径立碑 + 新路径新建"，
    旧 ``snapshot_url`` 仍可解析并提示已移动。
    """

    document_id: str
    last_revision_id: str | None
    repo_path: str
    file_path: str
    deleted_commit: str | None
    deleted_at: str | None
    reason: str
    superseded_by: str | None = None

    def to_dict(self) -> dict:
        return {
            "document_id": self.document_id,
            "last_revision_id": self.last_revision_id,
            "repo_path": self.repo_path,
            "file_path": self.file_path,
            "deleted_commit": self.deleted_commit,
            "deleted_at": self.deleted_at,
            "reason": self.reason,
            "superseded_by": self.superseded_by,
        }


@dataclass(frozen=True, slots=True)
class AffectedScope:
    """本次增量触及的范围，供索引层只重建必要部分。"""

    document_ids: tuple[str, ...] = ()
    symbol_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"document_ids": list(self.document_ids), "symbol_ids": list(self.symbol_ids)}


@dataclass
class KnowledgeDelta:
    release_base_id: str | None = None
    upserts: dict[str, list[dict]] = field(default_factory=dict)
    tombstones: list[Tombstone] = field(default_factory=list)
    cluster_updates: list[dict] = field(default_factory=list)
    cluster_members: list[dict] = field(default_factory=list)
    not_merged: list[dict] = field(default_factory=list)
    report: dict = field(default_factory=dict)

    def records(self, section: str) -> list[dict]:
        if section not in UPSERT_SECTIONS:
            raise ContractViolation(f"未知的增量记录类别: {section}")
        return self.upserts.setdefault(section, [])

    def extend(self, section: str, records: Sequence[dict]) -> None:
        self.records(section).extend(records)

    def counts(self) -> dict[str, int]:
        counts = {section: len(self.upserts.get(section, ())) for section in UPSERT_SECTIONS}
        counts["tombstones"] = len(self.tombstones)
        counts["dedup_clusters"] = len(self.cluster_updates)
        return counts

    @property
    def affected_scope(self) -> AffectedScope:
        touched = {item["document_id"] for item in self.upserts.get("documents", ())}
        touched |= {stone.document_id for stone in self.tombstones}
        return AffectedScope(
            document_ids=tuple(sorted(touched)),
            symbol_ids=tuple(sorted({item["symbol_id"] for item in self.upserts.get("symbols", ())})),
        )

    @property
    def delta_id(self) -> str:
        """由内容派生的标识：内容相同的两个 delta 必然同 ID，可据此识别重放。"""
        parts: list[str] = [DELTA_VERSION, self.release_base_id or ""]
        for section in UPSERT_SECTIONS:
            records = self.upserts.get(section, ())
            parts.append(section)
            parts.append(str(len(records)))
            parts.extend(sorted(_primary_key(section, item) for item in records))
        parts.append("tombstones")
        parts.extend(sorted(stone.document_id for stone in self.tombstones))
        parts.append("clusters")
        parts.extend(sorted(str(item["cluster_id"]) for item in self.cluster_updates))
        return hash_parts(*parts)

    def to_manifest(self) -> dict:
        return {
            "delta_version": DELTA_VERSION,
            "delta_id": self.delta_id,
            "release_base_id": self.release_base_id,
            "counts": self.counts(),
            "affected_scope": self.affected_scope.to_dict(),
            "report": self.report,
        }

    def iter_sections(self) -> Iterator[tuple[str, list[dict]]]:
        for section in UPSERT_SECTIONS:
            records = self.upserts.get(section)
            if records:
                yield section, records

    def write_manifest(self, path: str) -> None:
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(self.to_manifest(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")


_PRIMARY_KEYS = {
    "repositories": "repo_path",
    "source_snapshots": "snapshot_id",
    "file_revisions": "file_revision_id",
    "chunking_profiles": "profile_version",
    "documents": "document_id",
    "document_revisions": "revision_id",
    "sections": "section_id",
    "chunks": "chunk_id",
    "symbols": "symbol_id",
    "relations": "relation_id",
}


def _primary_key(section: str, record: dict) -> str:
    key = _PRIMARY_KEYS[section]
    if key not in record:
        # 裸 KeyError 只会报出一个字段名，看不出是哪个分区、哪条记录出问题。
        # 这里与 store.upsert 保持同一契约：缺主键属于契约破坏，必须可定位。
        raise ContractViolation(
            f"增量分区 {section} 的记录缺少主键 {key}: {sorted(record)[:8]}"
        )
    return str(record[key])
