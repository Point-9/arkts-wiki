"""管理服务（L5）：授权、审核、来源缺口与排除规则。

**为什么必须有这一层**：治理字段（`license_status`、`review_status`）的所有权
不属于摄取管线。曾经出现过 `_repository_row` 硬写 `license_status="pending"`
覆盖管理员审批的缺陷——摄取每跑一次就把人工决策抹掉一次，且不报错。
移除该写入后，字段无人接手，全部停留在 NULL。本服务是这些字段的**唯一写入方**。

三条不可退让的规则：

1. **授权决策追加而非覆盖**（LIC-005）：每次决策产生新的 `license_policies` 行，
   旧行通过 `superseded_by` 指向新行。就地改写会抹掉变更历史，
   而"谁在什么时候批准了什么"正是授权记录存在的全部意义。
2. **文件级优先于仓库级**（LIC-001）：路径级策略覆盖仓库级策略。
3. **系统不得自行判定授权**：没有决策就是没有决策，
   自动填 `approved` 比留空危险得多——留空看得见，伪造的批准看不见。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from ..errors import ConfigurationError
from ..identity import hash_parts
from ..ingest.scope import glob_to_regex
from ..knowledge.store import KnowledgeStore

__all__ = [
    "ADMIN_SERVICE_VERSION",
    "LICENSE_STATUSES",
    "LIFECYCLE_STATES",
    "ALLOWED_USES",
    "REVIEW_STATUSES",
    "LicensePolicy",
    "GovernanceConflict",
    "AdminService",
]

ADMIN_SERVICE_VERSION = "admin-1.0.0"

# LIC-001
LICENSE_STATUSES = ("approved", "pending", "denied")

# 管理员可设置的生命周期状态（附录 C 审核队列页：发布/撤回/废弃/归档/恢复）。
#
# ``tombstoned`` 故意不在列内：它由上游删除推导而来（§4.7），是事实不是决策。
# 允许人工置为 tombstoned 等于允许用审核动作伪造一条「上游已删除」的记录。
LIFECYCLE_STATES = ("published", "experimental", "withdrawn", "deprecated", "archived")

# LIC-002：批准是分用途的，不是一个布尔量。
ALLOWED_USES = ("internal_search", "full_text_display", "ai_context", "public_publish")

REVIEW_STATUSES = ("unreviewed", "in_review", "approved", "rejected")

# 允许分配标识的表与主键。白名单使表名不可能来自调用方输入。
_ID_SCOPES = {("license_policies", "policy_id"), ("audit_events", "event_id"), ("source_gaps", "gap_id")}


def _utcnow() -> str:
    """治理记录的时间戳。

    取**微秒**而非秒：秒级分辨率既无法对同一秒内的事件定序（而“谁先谁后”
    正是审计记录的核心），也曾使基于时间戳的标识在同一秒内碰撞。
    """
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds")


@dataclass(frozen=True, slots=True)
class LicensePolicy:
    policy_id: str
    repo_path: str
    path_glob: str | None
    license_spdx: str | None
    status: str
    allowed_uses: tuple[str, ...]
    decided_by: str
    rationale: str
    effective_at: str

    @property
    def is_file_level(self) -> bool:
        return bool(self.path_glob)

    def permits(self, use: str) -> bool:
        return self.status == "approved" and use in self.allowed_uses


class GovernanceConflict(ConfigurationError):
    """普通治理接口与人工文档状态机发生冲突。"""

    code = "manual_document_requires_manual_workflow"


class AdminService:
    """治理操作的唯一入口。所有变更写入 `audit_events`。"""

    def __init__(self, store: KnowledgeStore) -> None:
        self._store = store

    # ------------------------------------------------------------------
    # 授权（LIC-001 / LIC-002 / LIC-004 / LIC-005）
    # ------------------------------------------------------------------

    def decide_license(
        self,
        *,
        repo_path: str,
        status: str,
        decided_by: str,
        rationale: str,
        license_spdx: str | None = None,
        allowed_uses: Sequence[str] = (),
        path_glob: str | None = None,
    ) -> LicensePolicy:
        """登记一条授权决策。

        决策**追加**：同一范围的既有生效策略会被标记 `superseded_by` 指向新策略，
        而不是被改写。这样"这份资料在某个时点是否可用"永远可回答。
        """
        if status not in LICENSE_STATUSES:
            raise ConfigurationError(
                f"未知授权状态 {status!r}；LIC-001 限定为 {list(LICENSE_STATUSES)}"
            )
        unknown = [use for use in allowed_uses if use not in ALLOWED_USES]
        if unknown:
            raise ConfigurationError(
                f"未知用途 {unknown}；LIC-002 限定为 {list(ALLOWED_USES)}"
            )
        if status == "approved" and not allowed_uses:
            raise ConfigurationError(
                "批准必须指定允许的用途（LIC-002）：不限定用途的批准无法执行，"
                f"可选 {list(ALLOWED_USES)}"
            )
        if not decided_by or not rationale:
            raise ConfigurationError("授权决策必须记录决策人与理由（LIC-005）")

        effective_at = _utcnow()
        policy_id = self._unique_id(
            "license_policies",
            "policy_id",
            "licpolicy",
            repo_path,
            path_glob or "",
            decided_by,
            effective_at,
        )
        superseded = self._supersede_active(repo_path, path_glob, policy_id)

        record = {
            "policy_id": policy_id,
            "repo_path": repo_path,
            "path_glob": path_glob,
            "license_spdx": license_spdx,
            "status": status,
            "allowed_uses_json": json.dumps(list(allowed_uses), ensure_ascii=False),
            "decided_by": decided_by,
            "rationale": rationale,
            "effective_at": effective_at,
            "superseded_by": None,
        }
        self._store.upsert("license_policies", [record])
        self._audit(
            actor=decided_by,
            action="license.decide",
            object_type="repository" if not path_glob else "path",
            object_id=f"{repo_path}#{path_glob}" if path_glob else repo_path,
            before={"superseded_policies": superseded},
            after={"policy_id": policy_id, "status": status, "allowed_uses": list(allowed_uses)},
        )
        return self._to_policy(record)

    def revoke_license(
        self, *, repo_path: str, decided_by: str, rationale: str, path_glob: str | None = None
    ) -> LicensePolicy:
        """撤销授权（LIC-004）：停止展示与检索，审计记录保留。"""
        return self.decide_license(
            repo_path=repo_path,
            status="denied",
            decided_by=decided_by,
            rationale=rationale,
            path_glob=path_glob,
        )

    def active_policies(self, repo_path: str | None = None) -> list[LicensePolicy]:
        sql = (
            "SELECT policy_id, repo_path, path_glob, license_spdx, status,"
            " allowed_uses_json, decided_by, rationale, effective_at"
            " FROM license_policies WHERE superseded_by IS NULL"
        )
        params: list[Any] = []
        if repo_path is not None:
            sql += " AND repo_path = ?"
            params.append(repo_path)
        columns = (
            "policy_id repo_path path_glob license_spdx status allowed_uses_json"
            " decided_by rationale effective_at"
        ).split()
        return [self._to_policy(dict(zip(columns, row))) for row in self._store.fetch(sql, params)]

    def effective_license(self, repo_path: str, file_path: str | None = None) -> LicensePolicy | None:
        """解析生效策略：文件级优先于仓库级（LIC-001）。

        返回 ``None`` 表示**尚无任何决策**——调用方不得把它当作批准。
        """
        candidates = self.active_policies(repo_path)
        if file_path is not None:
            matched = [
                policy
                for policy in candidates
                if policy.path_glob and glob_to_regex(policy.path_glob).match(file_path)
            ]
            if matched:
                # 多条路径级策略命中时取最新决策，避免顺序依赖
                return max(matched, key=lambda item: item.effective_at)
        repo_level = [policy for policy in candidates if not policy.path_glob]
        if repo_level:
            return max(repo_level, key=lambda item: item.effective_at)
        return None

    def _supersede_active(
        self, repo_path: str, path_glob: str | None, new_policy_id: str
    ) -> list[str]:
        if path_glob is None:
            sql = (
                "SELECT policy_id FROM license_policies"
                " WHERE repo_path = ? AND path_glob IS NULL AND superseded_by IS NULL"
            )
            params: list[Any] = [repo_path]
        else:
            sql = (
                "SELECT policy_id FROM license_policies"
                " WHERE repo_path = ? AND path_glob = ? AND superseded_by IS NULL"
            )
            params = [repo_path, path_glob]
        stale = [row[0] for row in self._store.fetch(sql, params)]
        if stale:
            self._store.upsert(
                "license_policies",
                [{"policy_id": pid, "superseded_by": new_policy_id} for pid in stale],
            )
        return stale

    @staticmethod
    def _to_policy(record: Mapping[str, Any]) -> LicensePolicy:
        raw_uses = record.get("allowed_uses_json") or "[]"
        return LicensePolicy(
            policy_id=record["policy_id"],
            repo_path=record["repo_path"],
            path_glob=record.get("path_glob"),
            license_spdx=record.get("license_spdx"),
            status=record["status"],
            allowed_uses=tuple(json.loads(raw_uses)),
            decided_by=record.get("decided_by") or "",
            rationale=record.get("rationale") or "",
            effective_at=record.get("effective_at") or "",
        )

    # ------------------------------------------------------------------
    # 授权投影（供检索期过滤）
    # ------------------------------------------------------------------

    def apply_license_decisions(self) -> dict[str, int]:
        """把授权策略投影到 `repositories` 与 `documents` 的 `license_status`。

        与 `knowledge.reconcile` 同构：**投影是派生数据，可随时重算**，
        权威记录始终是 `license_policies`。检索期直接读投影是为了避免
        每条命中都回溯策略链——但任何时候重算都必须得到同样的结果。

        未登记决策的来源保持 ``NULL``，不填任何默认值：
        "尚未决策"与"已决策为 pending"是不同的事实，混同会让审批进度不可见。
        """
        counts = {"repositories": 0, "documents": 0}
        repo_rows = self._store.fetch("SELECT repo_path FROM repositories")
        for (repo_path,) in repo_rows:
            policy = self.effective_license(repo_path)
            if policy is None:
                continue
            self._store.upsert(
                "repositories",
                [{"repo_path": repo_path, "license_status": policy.status,
                  "license_spdx": policy.license_spdx}],
            )
            counts["repositories"] += 1

        doc_rows = self._store.fetch("SELECT document_id, repo_path, file_path FROM documents")
        updates: list[dict] = []
        for document_id, repo_path, file_path in doc_rows:
            policy = self.effective_license(repo_path, file_path)
            if policy is None:
                continue
            updates.append({"document_id": document_id, "license_status": policy.status})
        if updates:
            self._store.upsert("documents", updates)
            counts["documents"] = len(updates)
        return counts

    # ------------------------------------------------------------------
    # 人工审核
    # ------------------------------------------------------------------

    def set_review_status(
        self, *, document_id: str, status: str, reviewer: str, note: str = ""
    ) -> None:
        if status not in REVIEW_STATUSES:
            raise ConfigurationError(
                f"未知审核状态 {status!r}；可选 {list(REVIEW_STATUSES)}"
            )
        if not reviewer:
            raise ConfigurationError("审核必须记录审核人")
        self._reject_manual_document(document_id)
        before = self._store.fetch(
            "SELECT review_status FROM documents WHERE document_id = ?", [document_id]
        )
        if not before:
            raise ConfigurationError(f"文档不存在: {document_id}")
        self._store.upsert(
            "documents",
            [{"document_id": document_id, "review_status": status, "edited_at": _utcnow()}],
        )
        self._audit(
            actor=reviewer,
            action="document.review",
            object_type="document",
            object_id=document_id,
            before={"review_status": before[0][0]},
            after={"review_status": status, "note": note},
        )

    def set_lifecycle_state(
        self, *, document_id: str, state: str, actor: str, reason: str = ""
    ) -> None:
        """发布 / 撤回 / 废弃 / 归档 / 恢复（附录 C 审核队列页）。

        不定义状态机。真实语料里同时存在摄取写入的 ``published`` 与 ``experimental``，
        再叠一层人造的合法转移图只会把合法数据判成非法。这里只约束取值域，
        变更历史由 ``audit_events`` 完整保留。
        """
        if state not in LIFECYCLE_STATES:
            raise ConfigurationError(
                f"未知生命周期状态 {state!r}；可选 {list(LIFECYCLE_STATES)}"
                "（tombstoned 由上游删除推导，不得人工设置）"
            )
        if not actor:
            raise ConfigurationError("生命周期变更必须记录操作人")
        self._reject_manual_document(document_id)
        before = self._store.fetch(
            "SELECT lifecycle_state FROM documents WHERE document_id = ?", [document_id]
        )
        if not before:
            raise ConfigurationError(f"文档不存在: {document_id}")
        if before[0][0] == "tombstoned":
            raise ConfigurationError(
                f"{document_id} 已因上游删除而墓碑化，不得通过审核动作改回其它状态"
            )
        self._store.upsert(
            "documents",
            [{"document_id": document_id, "lifecycle_state": state, "edited_at": _utcnow()}],
        )
        self._audit(
            actor=actor,
            action="document.lifecycle",
            object_type="document",
            object_id=document_id,
            before={"lifecycle_state": before[0][0]},
            after={"lifecycle_state": state, "reason": reason},
        )

    def review_queue(
        self, *, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """人工来源待审列表。

        冻结 Git/PDF 语料已经进入知识库，它们的 ``review_status`` 为 NULL 只表示
        尚未登记治理决策，不代表它们是人工投稿。把这批存量语料放进投稿审核队列
        会制造上万条伪待办，因此这里只接受 MAN-007 保留的 ``manual/`` 命名空间。
        ``review_status`` 为 NULL 仍归为 ``unreviewed``。
        """
        sql = (
            "SELECT document_id, title, repo_path, file_path, language, doc_type,"
            " authority_level, lifecycle_state, COALESCE(review_status, 'unreviewed'),"
            " license_status, upstream_url_status, edited_at FROM documents"
            " WHERE repo_path GLOB ?"
        )
        params: list[Any] = ["manual/*"]
        if status:
            if status not in REVIEW_STATUSES:
                raise ConfigurationError(
                    f"未知审核状态 {status!r}；可选 {list(REVIEW_STATUSES)}"
                )
            sql += " AND COALESCE(review_status, 'unreviewed') = ?"
            params.append(status)
        sql += " ORDER BY COALESCE(edited_at, ''), document_id LIMIT ?"
        params.append(limit)
        names = (
            "document_id title repo_path file_path language doc_type authority_level"
            " lifecycle_state review_status license_status upstream_url_status edited_at"
        ).split()
        return [dict(zip(names, row)) for row in self._store.fetch(sql, params)]

    # ------------------------------------------------------------------
    # 来源仓库登记
    # ------------------------------------------------------------------

    def register_remote(
        self, *, repo_path: str, remote: str, registered_by: str, rationale: str
    ) -> None:
        """登记已批准的远程地址。

        这不是为了拉取代码（M1 不做远程同步，DEC-013），而是 **SEA-013 的必要前提**：
        没有 host → 仓库的映射，粘贴上游 URL 就无从定位。当前 ``repositories.remote``
        与 ``source_snapshots.remote`` 均为 NULL，因此链接定位对任何输入都返回
        ``remote_not_registered``——这是如实反映，不是缺陷。

        地址必须是 **https**：写入 ssh 或本地路径对定位无用，反而会让“已登记”失真。
        """
        if not remote.startswith("https://"):
            raise ConfigurationError(
                f"远程地址必须是 https：{remote!r}。该地址用于将用户粘贴的文档链接"
                "映射回仓库（SEA-013），ssh 与本地路径无法承担这个作用"
            )
        if not registered_by or not rationale:
            raise ConfigurationError("远程地址登记必须记录登记人与依据")
        before = self._store.fetch(
            "SELECT remote FROM repositories WHERE repo_path = ?", [repo_path]
        )
        if not before:
            raise ConfigurationError(f"来源仓库不存在: {repo_path}")
        self._store.upsert("repositories", [{"repo_path": repo_path, "remote": remote}])
        self._audit(
            actor=registered_by,
            action="repository.register_remote",
            object_type="repository",
            object_id=repo_path,
            before={"remote": before[0][0]},
            after={"remote": remote, "rationale": rationale},
        )

    # ------------------------------------------------------------------
    # 来源缺口（§3.4）
    # ------------------------------------------------------------------

    def open_source_gap(
        self,
        *,
        title: str,
        impact_scope: str,
        user_facing_note: str,
        plan: str,
        opened_by: str,
    ) -> str:
        """登记来源缺口。

        `user_facing_note` 是必填的：缺口的意义在于让用户知道"这里查不到不是你的问题"。
        只记录在内部而不对用户显示，等于没有登记。
        """
        if not user_facing_note:
            raise ConfigurationError("来源缺口必须提供用户可见提示（§3.4）")
        opened_at = _utcnow()
        gap_id = hash_parts("gap", title, impact_scope, opened_at, length=16)
        self._store.upsert(
            "source_gaps",
            [{
                "gap_id": gap_id,
                "title": title,
                "impact_scope": impact_scope,
                "user_facing_note": user_facing_note,
                "plan": plan,
                "status": "open",
                "opened_at": opened_at,
                "closed_at": None,
            }],
        )
        self._audit(
            actor=opened_by,
            action="gap.open",
            object_type="source_gap",
            object_id=gap_id,
            before={},
            after={"title": title, "impact_scope": impact_scope},
        )
        return gap_id

    def close_source_gap(self, *, gap_id: str, closed_by: str, note: str = "") -> None:
        rows = self._store.fetch("SELECT status FROM source_gaps WHERE gap_id = ?", [gap_id])
        if not rows:
            raise ConfigurationError(f"来源缺口不存在: {gap_id}")
        self._store.upsert(
            "source_gaps",
            [{"gap_id": gap_id, "status": "closed", "closed_at": _utcnow()}],
        )
        self._audit(
            actor=closed_by,
            action="gap.close",
            object_type="source_gap",
            object_id=gap_id,
            before={"status": rows[0][0]},
            after={"status": "closed", "note": note},
        )

    def open_gap_notices(self) -> tuple[str, ...]:
        """返回用户可见的缺口提示，供检索响应携带。"""
        rows = self._store.fetch(
            "SELECT user_facing_note FROM source_gaps WHERE status = 'open'"
            " ORDER BY opened_at"
        )
        return tuple(row[0] for row in rows if row[0])

    # ------------------------------------------------------------------
    # 审计（每次变更都必须留痕）
    # ------------------------------------------------------------------

    def _reject_manual_document(self, document_id: str) -> None:
        rows = self._store.fetch(
            "SELECT repo_path FROM documents WHERE document_id=?", (document_id,)
        )
        if rows and str(rows[0][0] or "").startswith("manual/"):
            raise GovernanceConflict(
                "人工文档只能按 manual_document_id 经过人工审核/发布状态机，"
                "不得调用普通 document 治理接口"
            )

    def _audit(
        self,
        *,
        actor: str,
        action: str,
        object_type: str,
        object_id: str,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
        result: str = "ok",
    ) -> None:
        occurred_at = _utcnow()
        self._store.upsert(
            "audit_events",
            [{
                "event_id": self._unique_id(
                    "audit_events", "event_id", "audit", action, object_id, occurred_at, actor
                ),
                "actor": actor,
                "action": action,
                "object_type": object_type,
                "object_id": object_id,
                "before_json": json.dumps(dict(before), ensure_ascii=False),
                "after_json": json.dumps(dict(after), ensure_ascii=False),
                "result": result,
                "related_run": None,
                "occurred_at": occurred_at,
            }],
        )
        # 审计与它前面的治理事实属于同一 SQLite 事务。若调用方已经打开显式
        # Unit of Work，此 commit 会由 KnowledgeStore 延迟到最外层；否则在此落盘，
        # 避免留下一个跨请求悬空事务。
        self._store.commit()

    # ------------------------------------------------------------------
    # 标识分配
    # ------------------------------------------------------------------

    def _unique_id(self, table: str, column: str, *parts: object) -> str:
        """分配一个在库中未被占用的标识。

        治理记录是**追加型事实**：同一主体在极短时间内可以合法地产生多条记录
        （批准 → 撤销 → 再批准）。若标识仅由内容与时间戳导出，同一时刻的两条记录
        会算出同一个 ID，随后的 upsert 会**静默覆盖**前一条——
        对一个存在意义就是"不丢治理历史"的组件而言，这是最不能接受的失败方式。

        因此唯一性对着**库**校验而非仅在进程内去重：``OccurrenceCounter``
        在进程重启后会重置，挡不住跨会话的碰撞。
        """
        base = hash_parts(*parts, length=24)
        if (table, column) not in _ID_SCOPES:
            raise ConfigurationError(f"未登记的标识作用域: {table}.{column}")
        candidate = base
        attempt = 0
        while self._store.fetch(
            f"SELECT 1 FROM {table} WHERE {column} = ?", [candidate]
        ):
            attempt += 1
            candidate = hash_parts(*parts, f"#{attempt}", length=24)
        return candidate

    def audit_trail(self, object_id: str) -> list[dict[str, Any]]:
        rows = self._store.fetch(
            "SELECT actor, action, before_json, after_json, result, occurred_at"
            " FROM audit_events WHERE object_id = ? ORDER BY occurred_at",
            [object_id],
        )
        return [
            {
                "actor": actor,
                "action": action,
                "before": json.loads(before or "{}"),
                "after": json.loads(after or "{}"),
                "result": result,
                "occurred_at": occurred_at,
            }
            for actor, action, before, after, result, occurred_at in rows
        ]
