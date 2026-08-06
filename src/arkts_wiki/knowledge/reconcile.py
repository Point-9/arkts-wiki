"""全局派生的对账（ARCHITECTURE.md §10 P3）。

去重簇与译文配对**必须基于全库重算**，不能在装配时基于本批次算：
增量批次只包含变更文档，据此算出的簇会漏掉未变更的成员，
表现为"改了一篇文档，它的重复副本忽然从簇里消失"。

把这一步放在写入之后，全量与增量两条路径就走同一段代码，
I3（增量摘要等于同提交全量摘要）由构造保证，而不是靠两处实现凑巧一致。

两条判定规则（DAT-009 / SCP-011 / DAT-019）：

* **语言或语料口径不同不得合并**——中英文正文哈希相同（例如纯代码页）时若合并，
  检索会直接丢掉一个语种；
* **互为译文只建立关系，不合并正文**——两者都是需要被独立检索到的事实。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Sequence

from ..identity import cluster_id
from ..logging_setup import StageLogger
from ..metrics import metrics

__all__ = [
    "RECONCILE_VERSION",
    "AUTHORITY_ORDER",
    "DedupOutcome",
    "ReconcileReport",
    "build_dedup",
    "build_translations",
    "reconcile_store",
]

RECONCILE_VERSION = "reconcile-1.0.0"

# 簇内选主：更权威的副本优先
AUTHORITY_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4}

_DEDUP_KIND = "exact_duplicate"


@dataclass
class DedupOutcome:
    clusters: list[dict] = field(default_factory=list)
    members: list[dict] = field(default_factory=list)
    not_merged: list[dict] = field(default_factory=list)
    # document_id -> (cluster_id, is_primary)
    assignment: dict[str, tuple[str, bool]] = field(default_factory=dict)


@dataclass
class ReconcileReport:
    reconcile_version: str = RECONCILE_VERSION
    documents: int = 0
    dedup_clusters: int = 0
    dedup_members: int = 0
    not_merged: int = 0
    translation_pairs: int = 0

    def to_dict(self) -> dict:
        return {
            "reconcile_version": self.reconcile_version,
            "documents": self.documents,
            "dedup_clusters": self.dedup_clusters,
            "dedup_members": self.dedup_members,
            "not_merged": self.not_merged,
            "translation_pairs": self.translation_pairs,
        }


def build_dedup(documents: Sequence[dict]) -> DedupOutcome:
    """按内容哈希成簇。

    ``documents`` 需包含 ``document_id``、``normalized_hash``、``language``、
    ``corpus_dialect``、``authority_level``、``file_path``。
    """
    outcome = DedupOutcome()
    by_hash: dict[str, list[dict]] = defaultdict(list)
    for record in documents:
        if record.get("normalized_hash"):
            by_hash[record["normalized_hash"]].append(record)

    for normalized_hash in sorted(by_hash):
        members = by_hash[normalized_hash]
        if len(members) < 2:
            continue
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for member in members:
            groups[(member.get("language"), member.get("corpus_dialect"))].append(member)

        for key in sorted(groups, key=lambda item: tuple(str(part) for part in item)):
            group = groups[key]
            if len(group) < 2:
                # 内容相同但语言/口径不同：必须留痕，否则"为何没合并"无从解释
                outcome.not_merged.append(
                    {
                        "normalized_hash": normalized_hash,
                        "document_id": group[0]["document_id"],
                        "reason": f"内容相同但语言/口径不同: {key}",
                    }
                )
                continue
            group.sort(
                key=lambda item: (
                    AUTHORITY_ORDER.get(item.get("authority_level") or "E", 9),
                    item.get("file_path") or "",
                )
            )
            identifier = cluster_id(_DEDUP_KIND, normalized_hash)
            outcome.clusters.append(
                {
                    "cluster_id": identifier,
                    "kind": _DEDUP_KIND,
                    "primary_document_id": group[0]["document_id"],
                    "member_count": len(group),
                    "normalized_hash": normalized_hash,
                }
            )
            for position, member in enumerate(group):
                is_primary = position == 0
                outcome.assignment[member["document_id"]] = (identifier, is_primary)
                outcome.members.append(
                    {
                        "cluster_id": identifier,
                        "document_id": member["document_id"],
                        "is_primary": is_primary,
                        "similarity": 100,
                    }
                )
    return outcome


def build_translations(documents: Sequence[dict]) -> dict[str, str]:
    """同 ``translation_key`` 不同语言互为译文（DAT-019）。

    只建立关系，**不合并正文**：两者都是需要被独立检索到的事实。
    """
    by_key: dict[str, dict[str, str]] = defaultdict(dict)
    for record in documents:
        if record.get("translation_key") and record.get("language"):
            by_key[record["translation_key"]][record["language"]] = record["document_id"]

    translation_of: dict[str, str] = {}
    for languages in by_key.values():
        if len(languages) < 2:
            continue
        ids = sorted(languages.values())
        for document_id in ids:
            translation_of[document_id] = ",".join(item for item in ids if item != document_id)
    return translation_of


_DOCUMENT_QUERY = (
    "SELECT document_id, normalized_hash, language, corpus_dialect, authority_level, "
    "file_path, translation_key FROM documents WHERE lifecycle_state IS NOT 'tombstoned' "
    "ORDER BY document_id"
)


def reconcile_store(store) -> ReconcileReport:
    """基于全库重算去重与译文配对，并把结果写回。

    墓碑文档不参与：它们的正文已被清除，继续留在簇里会让主文档指向不存在的内容。
    """
    log = StageLogger("knowledge.reconcile")
    rows = store.fetch(_DOCUMENT_QUERY)
    documents = [
        {
            "document_id": row[0],
            "normalized_hash": row[1],
            "language": row[2],
            "corpus_dialect": row[3],
            "authority_level": row[4],
            "file_path": row[5],
            "translation_key": row[6],
        }
        for row in rows
    ]

    dedup = build_dedup(documents)
    translations = build_translations(documents)

    store.replace_dedup(dedup.clusters, dedup.members, dedup.not_merged)
    store.apply_document_derivations(
        [
            {
                "document_id": record["document_id"],
                "dedup_cluster_id": dedup.assignment.get(record["document_id"], (None, True))[0],
                "is_primary": 1 if dedup.assignment.get(record["document_id"], (None, True))[1] else 0,
                "translation_of": translations.get(record["document_id"]),
            }
            for record in documents
        ]
    )

    report = ReconcileReport(
        documents=len(documents),
        dedup_clusters=len(dedup.clusters),
        dedup_members=len(dedup.members),
        not_merged=len(dedup.not_merged),
        translation_pairs=sum(1 for _ in translations) // 2,
    )
    metrics.set_gauge("knowledge.dedup_clusters", report.dedup_clusters)
    log.info("reconciled", **report.to_dict())
    return report
