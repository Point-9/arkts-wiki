"""同步编排（ARCHITECTURE.md §10 P3）。

负责在**摄取之前**把一个来源带到确定状态，并决定这一轮是否值得做：

    加锁 → 解析目标提交 → 计算变更集 → 判定短路 → 交给摄取 → 推进基准

四条约束，每一条都对应一类曾经出过或极易出的问题：

**排他锁**——同一来源并发处理会让镜像与暂存区互相踩踏。锁按来源而非全局，
否则十几个来源只能串行。

**幂等键**——同一 `(仓库, 目标 ref, 规则指纹)` 的重复请求必须可识别。
定时任务、webhook 与人工触发经常在短时间内叠加，没有幂等键就会重复做同样的事。

**无变化短路**——仅当 commit 与 `rules_fingerprint` **同时**未变才允许跳过（GIT-005）。
只看 commit 会让规则调整后的语料永远不重建，且这种停滞完全没有征兆。
因此需要记住“上次成功处理时用的是哪套规则”：提交基准由 ``refs/wiki/prev`` 承载
（它同时负责保留旧对象），规则指纹则写入独立的状态文件——
两者各自记一份，不产生重复的真相来源。

**基准推进时机**——``refs/wiki/prev`` 只能在摄取**成功之后**推进。提前推进会让失败的
那一轮变更被永久跳过：下次差异从新提交算起，那批文件再也不会被处理。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Literal, Sequence

from ..identity import hash_parts, idempotency_key
from ..locks import LockError, RepositoryLock
from ..logging_setup import StageLogger
from ..metrics import metrics, timed
from . import gitmirror
from .changeset import PREV_REF, ChangeSet, ChangeSetBuilder, Trigger

__all__ = ["SyncOrchestrator", "SyncPlan", "SyncOutcome", "SYNC_VERSION"]

SYNC_VERSION = "sync-1.0.0"

Status = Literal["skipped_unchanged", "processed", "failed", "locked", "unavailable"]


def _utcnow() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class SyncPlan:
    """一次同步的判定结果：做什么、为什么做（或为什么不做）。"""

    source_id: str
    repo_path: str
    target_ref: str
    new_commit: str
    old_commit: str | None
    rules_fingerprint: str
    idempotency_key: str
    changeset: ChangeSet | None
    should_ingest: bool
    reason: str

    def to_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "repo_path": self.repo_path,
            "target_ref": self.target_ref,
            "old_commit": self.old_commit,
            "new_commit": self.new_commit,
            "rules_fingerprint": self.rules_fingerprint,
            "idempotency_key": self.idempotency_key,
            "should_ingest": self.should_ingest,
            "reason": self.reason,
            "stats": self.changeset.stats() if self.changeset else None,
        }


@dataclass
class SyncOutcome:
    sync_run_id: str
    plan: SyncPlan | None
    status: Status
    started_at: str = field(default_factory=_utcnow)
    finished_at: str | None = None
    failures: list[dict] = field(default_factory=list)
    advanced_baseline: bool = False

    def to_dict(self) -> dict:
        return {
            "sync_version": SYNC_VERSION,
            "sync_run_id": self.sync_run_id,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "plan": self.plan.to_dict() if self.plan else None,
            "failures": self.failures,
            "advanced_baseline": self.advanced_baseline,
            "changed_files": self.plan.changeset.stats()["total"]
            if self.plan and self.plan.changeset
            else 0,
        }


class SyncOrchestrator:
    """把一个来源带到确定状态，并决定是否需要摄取。"""

    def __init__(
        self,
        mirror_root: str,
        *,
        lock_root: str,
        state_root: str,
        rules_fingerprint: str,
        lock_timeout: float = 0.0,
    ) -> None:
        self._mirror_root = os.path.abspath(mirror_root)
        self._lock_root = os.path.abspath(lock_root)
        self._state_root = os.path.abspath(state_root)
        self._rules_fingerprint = rules_fingerprint
        self._lock_timeout = lock_timeout
        self._log = StageLogger("sync.orchestrator")

    def mirror_of(self, repo_path: str) -> str:
        return os.path.join(self._mirror_root, repo_path.replace("/", os.sep) + ".git")

    def _state_path(self, repo_path: str) -> str:
        return os.path.join(self._state_root, repo_path.replace("/", "__") + ".json")

    def last_rules_fingerprint(self, repo_path: str) -> str | None:
        """上一次成功处理时使用的规则指纹；无记录返回 ``None``。"""
        path = self._state_path(repo_path)
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as handle:
                return json.load(handle).get("rules_fingerprint")
        except (OSError, json.JSONDecodeError, AttributeError):
            # 状态损坏时按“未知”处理：宁可多重建一次，也不能据此跳过
            return None

    def _record_state(self, repo_path: str, commit: str) -> None:
        os.makedirs(self._state_root, exist_ok=True)
        path = self._state_path(repo_path)
        payload = {
            "repo_path": repo_path,
            "commit": commit,
            "rules_fingerprint": self._rules_fingerprint,
            "processed_at": _utcnow(),
        }
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    # -- 判定 -----------------------------------------------------------

    def plan(self, source: dict, *, trigger: Trigger = "manual") -> SyncPlan:
        """计算这一轮该做什么，但不产生任何副作用。

        与 :meth:`run` 分开是有意的：判定可以单独审阅、记录与测试，
        不必先真的动镜像。
        """
        repo_path = source.get("repo_path") or source["root_path"]
        target_ref = source.get("ref", "HEAD")
        mirror = self.mirror_of(repo_path)
        new_commit = gitmirror.resolve_commit(mirror, target_ref)

        builder = ChangeSetBuilder(mirror)
        old_commit = builder.previous_commit()
        key = idempotency_key(repo_path, target_ref, self._rules_fingerprint)

        changeset = builder.build(
            source,
            new_commit,
            old_commit=old_commit,
            trigger=trigger,
            rules_fingerprint=self._rules_fingerprint,
        )
        should_ingest, reason = self._decide(changeset, old_commit, new_commit, repo_path)
        return SyncPlan(
            source_id=source["id"],
            repo_path=repo_path,
            target_ref=target_ref,
            new_commit=new_commit,
            old_commit=old_commit,
            rules_fingerprint=self._rules_fingerprint,
            idempotency_key=key,
            changeset=changeset,
            should_ingest=should_ingest,
            reason=reason,
        )

    def _decide(
        self,
        changeset: ChangeSet,
        old_commit: str | None,
        new_commit: str,
        repo_path: str,
    ) -> tuple[bool, str]:
        if old_commit is None:
            return True, "首次处理，无基准可比"
        if old_commit != new_commit:
            return True, f"提交变化 {old_commit[:12]} → {new_commit[:12]}"
        # 提交未变时才轮到规则指纹说话：规则变了同样要重建（GIT-005）。
        # 比较对象必须是**上次成功处理时**的指纹，而不是本轮自己的——
        # 后者恒等，比较永远不成立，短路会永远生效。
        previous = self.last_rules_fingerprint(repo_path)
        if previous != self._rules_fingerprint:
            return True, f"规则指纹变化 {previous or '无记录'} → {self._rules_fingerprint}"
        if changeset.changes:
            # 提交相同却算出变更，说明基准与镜像状态不一致，必须重建而不是跳过
            return True, "提交未变但存在差异，基准可能已损坏"
        return False, "提交与规则均未变化"

    # -- 执行 -----------------------------------------------------------

    def run(
        self,
        source: dict,
        ingest: Callable[[SyncPlan], list[dict]],
        *,
        trigger: Trigger = "manual",
    ) -> SyncOutcome:
        """在排他锁内完成一轮同步。

        ``ingest`` 接收计划并返回失败项列表；返回空列表视为成功。
        基准只在成功后推进——这是整个增量链路正确性的关键。
        """
        repo_path = source.get("repo_path") or source["root_path"]
        outcome = SyncOutcome(sync_run_id=_run_id(source["id"]), plan=None, status="failed")

        mirror = self.mirror_of(repo_path)
        if not os.path.isdir(mirror):
            outcome.status = "unavailable"
            outcome.failures.append({"stage": "sync", "item_id": repo_path, "reason": "镜像不存在"})
            outcome.finished_at = _utcnow()
            return outcome

        lock = RepositoryLock(
            self._lock_root,
            repo_path,
            payload={"source_id": source["id"], "sync_run_id": outcome.sync_run_id},
        )
        try:
            lock.acquire(timeout=self._lock_timeout)
        except LockError as exc:
            # 并发触发是正常现象（定时 + webhook 叠加），不是错误
            outcome.status = "locked"
            outcome.failures.append({"stage": "sync", "item_id": repo_path, "reason": str(exc)})
            outcome.finished_at = _utcnow()
            metrics.increment("sync.lock_conflicts")
            self._log.info("sync_skipped_locked", repo_path=repo_path)
            return outcome

        try:
            with timed("sync.run"):
                plan = self.plan(source, trigger=trigger)
                outcome.plan = plan
                if not plan.should_ingest:
                    outcome.status = "skipped_unchanged"
                    metrics.increment("sync.skipped_unchanged")
                    self._log.info("sync_skipped", repo_path=repo_path, reason=plan.reason)
                    return outcome

                failures = ingest(plan) or []
                outcome.failures.extend(failures)
                if failures:
                    # 有失败就不推进基准：否则这批文件下次差异里不再出现，永久漏处理
                    outcome.status = "failed"
                    metrics.increment("sync.failed")
                    self._log.warning(
                        "sync_failed_baseline_held",
                        repo_path=repo_path,
                        failures=len(failures),
                    )
                    return outcome

                self._advance_baseline(mirror, plan.new_commit)
                self._record_state(repo_path, plan.new_commit)
                outcome.advanced_baseline = True
                outcome.status = "processed"
                metrics.increment("sync.processed")
                self._log.info(
                    "sync_processed",
                    repo_path=repo_path,
                    new_commit=plan.new_commit,
                    **plan.changeset.stats(),
                )
                return outcome
        finally:
            outcome.finished_at = _utcnow()
            lock.release()

    def _advance_baseline(self, mirror: str, commit: str) -> None:
        """把 ``refs/wiki/prev`` 推进到本次提交。

        这同时起到**保留旧对象**的作用：浅克隆下若没有引用指向旧提交，
        它可能被回收，下一次差异就无从算起（ADR-007）。
        """
        gitmirror.run(mirror, ["update-ref", PREV_REF, commit])


def _run_id(source_id: str) -> str:
    return hash_parts("syncrun", source_id, _utcnow(), os.getpid(), length=24)
