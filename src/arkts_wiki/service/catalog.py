"""目录服务（L5）：来源、规则、发布与缺口的只读视图。

对应附录 C 的冻结来源页、规则与发布管理页、缺口与告警页。**只读**是刻意的：
这些对象的写入方各有其人（来源由摄取登记、规则由迁移生成、发布由 IndexBuilder
产出、缺口由 AdminService 开闭），本服务只负责把它们如实呈现出来。多一个写入方
就多一处可以绕过治理的入口。

三条呈现规则：

1. **状态为空就显示为空**，不填默认值。``license_status`` 全为 NULL 是"尚未审批"，
   不是"已批准"；把它渲染成后者会让未授权内容看起来可以发布。
2. **发布闸门的结论必须带原因**。只显示 `validation_passed=false` 而不说为什么，
   管理员就只能去翻日志。
3. **首版只读**：周期同步、手动同步、远程状态与失败详情属于 V1（附录 C 明确），
   本服务不提供对应字段，也不留空占位假装即将支持。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from ..knowledge.store import KnowledgeStore

__all__ = ["CATALOG_SERVICE_VERSION", "CatalogService"]

CATALOG_SERVICE_VERSION = "catalog-1.0.0"


class CatalogService:
    def __init__(self, store: KnowledgeStore) -> None:
        self._store = store

    # -- 冻结来源页 -----------------------------------------------------

    def sources(self) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT repo_path, remote, platform, source_type, allowed_refs_json,"
            " authority_level, license_spdx, license_status, sync_state,"
            " last_checked_at, created_at FROM repositories ORDER BY repo_path",
            (
                "repo_path,remote,platform,source_type,allowed_refs_json,authority_level,"
                "license_spdx,license_status,sync_state,last_checked_at,created_at"
            ),
        )
        snapshots = self._snapshot_index()
        documents = self._document_counts()
        for row in rows:
            row["allowed_refs"] = _decode(row.pop("allowed_refs_json"))
            row["snapshot"] = snapshots.get(row["repo_path"])
            row["document_count"] = documents.get(row["repo_path"], 0)
            # 远程地址缺失会直接让 SEA-013 的链接定位无法建立，必须显式暴露。
            row["remote_registered"] = bool(row.get("remote"))
        return rows

    def _snapshot_index(self) -> dict[str, dict[str, Any]]:
        rows = self._rows(
            "SELECT repo_path, snapshot_id, source_commit, source_commit_committed_at,"
            " fetched_at, remote, ingest_rules_version, rules_fingerprint"
            " FROM source_snapshots ORDER BY repo_path, created_at DESC",
            "repo_path,snapshot_id,source_commit,source_commit_committed_at,fetched_at,"
            "remote,ingest_rules_version,rules_fingerprint",
        )
        index: dict[str, dict[str, Any]] = {}
        for row in rows:
            index.setdefault(row["repo_path"], row)
        return index

    def _document_counts(self) -> dict[str, int]:
        rows = self._store.fetch(
            "SELECT repo_path, count(*) FROM documents GROUP BY repo_path"
        )
        return {row[0]: row[1] for row in rows}

    # -- 规则与发布管理页 -----------------------------------------------

    def exclusions(self, *, status: str | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT exclusion_id, scope, repo_path, relative_path, rule, reason,"
            " evidence_json, created_by, effective_at, status, restorable FROM exclusions"
        )
        params: tuple[Any, ...] = ()
        if status:
            sql += " WHERE status = ?"
            params = (status,)
        sql += " ORDER BY effective_at DESC, exclusion_id"
        rows = self._rows(
            sql,
            "exclusion_id,scope,repo_path,relative_path,rule,reason,evidence_json,"
            "created_by,effective_at,status,restorable",
            params,
        )
        for row in rows:
            row["evidence"] = _decode(row.pop("evidence_json"))
        return rows

    def dedup_clusters(self) -> list[dict[str, Any]]:
        clusters = self._rows(
            "SELECT cluster_id, kind, primary_document_id, member_count,"
            " normalized_hash, decided_at FROM dedup_clusters"
            " ORDER BY member_count DESC, cluster_id",
            "cluster_id,kind,primary_document_id,member_count,normalized_hash,decided_at",
        )
        members = self._rows(
            "SELECT m.cluster_id, m.document_id, m.is_primary, m.similarity, d.title,"
            " d.language FROM dedup_members m"
            " LEFT JOIN documents d ON d.document_id = m.document_id"
            " ORDER BY m.cluster_id, m.is_primary DESC",
            "cluster_id,document_id,is_primary,similarity,title,language",
        )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for member in members:
            grouped.setdefault(member["cluster_id"], []).append(member)
        for cluster in clusters:
            cluster["members"] = grouped.get(cluster["cluster_id"], [])
        return clusters

    def releases(self) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT release_id, parent_release_id, knowledge_digest, rules_fingerprint,"
            " manifest_path, quality_metrics_json, validation_passed, is_active,"
            " built_at, activated_at, rolled_back_from FROM index_releases"
            " ORDER BY built_at DESC, release_id",
            "release_id,parent_release_id,knowledge_digest,rules_fingerprint,manifest_path,"
            "quality_metrics_json,validation_passed,is_active,built_at,activated_at,"
            "rolled_back_from",
        )
        for row in rows:
            metrics = _decode(row.pop("quality_metrics_json")) or {}
            row["quality_metrics"] = metrics
            row["validation_passed"] = bool(row["validation_passed"])
            row["is_active"] = bool(row["is_active"])
            row["blocking_reasons"] = _blocking_reasons(metrics)
        return rows

    def profiles(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "chunking": self._rows(
                "SELECT profile_version, target_chars, hard_max_chars, min_chars,"
                " overlap_chars, atomic_cap_chars, embed_max_chars, created_at"
                " FROM chunking_profiles ORDER BY created_at DESC",
                "profile_version,target_chars,hard_max_chars,min_chars,overlap_chars,"
                "atomic_cap_chars,embed_max_chars,created_at",
            ),
            "analyzer": self._rows(
                "SELECT profile_version, tokenizer, dictionary_version, embedding_model,"
                " rerank_model, created_at FROM analyzer_profiles ORDER BY created_at DESC",
                "profile_version,tokenizer,dictionary_version,embedding_model,"
                "rerank_model,created_at",
            ),
        }

    # -- 缺口与告警页 ---------------------------------------------------

    def source_gaps(self, *, status: str | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT gap_id, title, impact_scope, user_facing_note, plan, status,"
            " opened_at, closed_at FROM source_gaps"
        )
        params: tuple[Any, ...] = ()
        if status:
            sql += " WHERE status = ?"
            params = (status,)
        sql += " ORDER BY opened_at DESC, gap_id"
        return self._rows(
            sql,
            "gap_id,title,impact_scope,user_facing_note,plan,status,opened_at,closed_at",
            params,
        )

    def corpus_health(self) -> dict[str, Any]:
        """发布前必须回答的几个计数。

        单列出来是因为它们各自对应一条已知阻塞项：来源链接缺失（MAN-006）、
        授权未登记（LIC-002）、审核未启动。UI 上把它们和总数并排显示，
        才能看出"190,890 条可展示知识"里有多少其实发不出去。
        """
        counts = dict(
            self._store.fetch(
                "SELECT COALESCE(upstream_url_status, 'null'), count(*)"
                " FROM documents GROUP BY 1"
            )
        )
        license_counts = dict(
            self._store.fetch(
                "SELECT COALESCE(license_status, 'unregistered'), count(*)"
                " FROM documents GROUP BY 1"
            )
        )
        review_counts = dict(
            self._store.fetch(
                "SELECT COALESCE(review_status, 'unreviewed'), count(*)"
                " FROM documents GROUP BY 1"
            )
        )
        documents = self._store.count("documents")
        frozen_documents = int(
            self._store.fetch(
                "SELECT count(*) FROM documents AS d"
                " JOIN source_snapshots AS s ON s.snapshot_id=d.snapshot_id"
                " WHERE s.source_kind IN ('git', 'file_external')"
            )[0][0]
        )
        if documents == 0:
            corpus_mode = "empty"
        elif frozen_documents == documents:
            corpus_mode = "frozen"
        elif frozen_documents == 0:
            corpus_mode = "mutable"
        else:
            corpus_mode = "mixed"
        return {
            "documents": documents,
            "chunks": self._store.count("chunks"),
            "symbols": self._store.count("symbols"),
            "corpus_mode": corpus_mode,
            "frozen_documents": frozen_documents,
            "upstream_url_status": counts,
            "license_status": license_counts,
            "review_status": review_counts,
        }

    # ------------------------------------------------------------------

    def _rows(
        self, sql: str, columns: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        names = [name.strip() for name in columns.split(",")]
        return [dict(zip(names, row)) for row in self._store.fetch(sql, params)]


def _decode(value: Any) -> Any:
    if not isinstance(value, str) or not value:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _blocking_reasons(metrics: Mapping[str, Any]) -> list[dict[str, Any]]:
    """发布闸门的拦截原因。

    直接透出构建时写入的 ``blocking_issues``，而不在这里重新判定：闸门规则属于
    IndexBuilder，在展示层再写一份就会出现「页面说可以发、实际发不了」。
    """
    issues = metrics.get("blocking_issues")
    return list(issues) if isinstance(issues, list) else []
