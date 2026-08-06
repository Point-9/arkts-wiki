"""同步编排的锁、幂等与短路判定（ARCHITECTURE.md §10 P3）。

这些性质有个共同特点：**出错时不会报错，只会安静地少做或多做**。
少做表现为"某批文件永远不更新"，多做表现为"每次都全量重建"，
两者都要很久才会被察觉，因此必须逐条钉住。
"""

from __future__ import annotations

import os

import pytest

from arkts_wiki.locks import RepositoryLock
from arkts_wiki.sync import gitmirror
from arkts_wiki.sync.changeset import PREV_REF
from arkts_wiki.sync.orchestrator import SyncOrchestrator

from tests.fixtures.git_fixture import build_git_fixture

SOURCE_ID = "fixture"


@pytest.fixture()
def workspace(tmp_path):
    """每个用例独立一份镜像：基准推进会改变镜像状态，共享会互相干扰。"""
    try:
        fixture = build_git_fixture(str(tmp_path))
    except (RuntimeError, FileNotFoundError) as exc:
        pytest.skip(f"无法构造 git 夹具: {exc}")

    mirror_root = tmp_path / "mirrors"
    target = mirror_root / "fixture" / "demo.git"
    target.parent.mkdir(parents=True)
    os.rename(fixture.mirror, target)

    source = {"id": SOURCE_ID, "repo_path": "fixture/demo", "ref": "main"}
    orchestrator = SyncOrchestrator(
        str(mirror_root),
        lock_root=str(tmp_path / "locks"),
        state_root=str(tmp_path / "state"),
        rules_fingerprint="rules-1",
    )
    return orchestrator, source, fixture, str(target)


class TestPlan:
    def test_plan_has_no_side_effects(self, workspace):
        """判定不得改变镜像状态，否则无法先审阅再决定。"""
        orchestrator, source, fixture, mirror = workspace
        before = gitmirror.resolve_commit(mirror, PREV_REF)
        orchestrator.plan(source)
        assert gitmirror.resolve_commit(mirror, PREV_REF) == before

    def test_plan_detects_commit_change(self, workspace):
        orchestrator, source, fixture, _ = workspace
        plan = orchestrator.plan(source)
        assert plan.should_ingest is True
        assert plan.old_commit == fixture.base_commit
        assert plan.new_commit == fixture.head_commit
        assert "提交变化" in plan.reason

    def test_idempotency_key_is_stable(self, workspace):
        orchestrator, source, _, _ = workspace
        assert orchestrator.plan(source).idempotency_key == orchestrator.plan(source).idempotency_key

    def test_idempotency_key_tracks_rules(self, tmp_path, workspace):
        """规则变了就是另一次作业，幂等键必须随之改变。"""
        orchestrator, source, _, mirror = workspace
        other = SyncOrchestrator(
            os.path.dirname(os.path.dirname(mirror)),
            lock_root=str(tmp_path / "locks2"),
            state_root=str(tmp_path / "state2"),
            rules_fingerprint="rules-2",
        )
        assert orchestrator.plan(source).idempotency_key != other.plan(source).idempotency_key


class TestShortCircuit:
    def _ingest_ok(self, plan):
        return []

    def test_processes_then_skips(self, workspace):
        """处理一次之后，同样的输入必须被短路。"""
        orchestrator, source, _, _ = workspace
        first = orchestrator.run(source, self._ingest_ok)
        assert first.status == "processed"
        assert first.advanced_baseline is True

        second = orchestrator.run(source, self._ingest_ok)
        assert second.status == "skipped_unchanged"
        assert "均未变化" in second.plan.reason

    def test_rules_change_defeats_short_circuit(self, workspace, tmp_path):
        """提交没变但规则变了，必须重建（GIT-005）。

        只看 commit 会让规则调整后的语料永远停在旧规则下，且毫无征兆。
        """
        orchestrator, source, _, mirror = workspace
        state_root = orchestrator._state_root
        orchestrator.run(source, self._ingest_ok)

        changed_rules = SyncOrchestrator(
            os.path.dirname(os.path.dirname(mirror)),
            lock_root=str(tmp_path / "locks3"),
            state_root=state_root,
            rules_fingerprint="rules-2",
        )
        plan = changed_rules.plan(source)
        assert plan.should_ingest is True
        assert "规则指纹变化" in plan.reason

    def test_missing_state_forces_rebuild(self, workspace, tmp_path):
        """没有规则记录时必须重建。

        这是升级与状态损坏的共同情形。宁可多重建一次，也不能在
        “不知道上次用的什么规则”的前提下跳过。
        """
        orchestrator, source, _, mirror = workspace
        orchestrator.run(source, self._ingest_ok)

        forgotten = SyncOrchestrator(
            os.path.dirname(os.path.dirname(mirror)),
            lock_root=str(tmp_path / "locks4"),
            state_root=str(tmp_path / "empty-state"),
            rules_fingerprint="rules-1",
        )
        plan = forgotten.plan(source)
        assert plan.should_ingest is True
        assert "无记录" in plan.reason

    def test_state_is_recorded_only_on_success(self, workspace):
        """失败时不得记下规则指纹，否则下次会误以为已按新规则处理过。"""
        orchestrator, source, _, _ = workspace
        orchestrator.run(source, lambda plan: [{"stage": "parse", "item_id": "x", "reason": "boom"}])
        assert orchestrator.last_rules_fingerprint(source["repo_path"]) is None

        orchestrator.run(source, self._ingest_ok)
        assert orchestrator.last_rules_fingerprint(source["repo_path"]) == "rules-1"


class TestBaselineAdvance:
    def test_baseline_advances_only_after_success(self, workspace):
        """失败时必须保持基准不动。

        提前推进会让这批变更在下次差异里彻底消失——文件不会再被处理，
        而且没有任何迹象表明它们被跳过了。
        """
        orchestrator, source, fixture, mirror = workspace

        def failing_ingest(plan):
            return [{"stage": "parse", "item_id": "docs/added.md", "reason": "boom"}]

        outcome = orchestrator.run(source, failing_ingest)
        assert outcome.status == "failed"
        assert outcome.advanced_baseline is False
        assert gitmirror.resolve_commit(mirror, PREV_REF) == fixture.base_commit

    def test_retry_after_failure_sees_same_changes(self, workspace):
        """失败后重试必须还能看到同一批变更。"""
        orchestrator, source, _, _ = workspace
        orchestrator.run(source, lambda plan: [{"stage": "parse", "item_id": "x", "reason": "boom"}])
        retry = orchestrator.plan(source)
        assert retry.should_ingest is True
        assert "docs/added.md" in retry.changeset.paths("A")

    def test_success_advances_to_new_commit(self, workspace):
        orchestrator, source, fixture, mirror = workspace
        orchestrator.run(source, lambda plan: [])
        assert gitmirror.resolve_commit(mirror, PREV_REF) == fixture.head_commit


class TestLocking:
    def test_concurrent_run_is_reported_not_failed(self, workspace):
        """并发触发是常态（定时与 webhook 叠加），不该记为失败。"""
        orchestrator, source, _, _ = workspace
        held = RepositoryLock(
            orchestrator._lock_root, source["repo_path"], payload={"holder": "test"}
        )
        held.acquire()
        try:
            outcome = orchestrator.run(source, lambda plan: [])
            assert outcome.status == "locked"
            assert outcome.advanced_baseline is False
        finally:
            held.release()

    def test_lock_is_released_after_run(self, workspace):
        orchestrator, source, _, _ = workspace
        orchestrator.run(source, lambda plan: [])
        again = RepositoryLock(orchestrator._lock_root, source["repo_path"])
        again.acquire()
        again.release()

    def test_lock_released_even_when_ingest_raises(self, workspace):
        """摄取抛异常时锁也必须释放，否则该来源永久卡死。"""
        orchestrator, source, _, _ = workspace

        def exploding(plan):
            raise RuntimeError("解析器崩溃")

        with pytest.raises(RuntimeError):
            orchestrator.run(source, exploding)

        again = RepositoryLock(orchestrator._lock_root, source["repo_path"])
        again.acquire()
        again.release()


class TestUnavailableMirror:
    def test_missing_mirror_is_recorded(self, workspace):
        orchestrator, _, _, _ = workspace
        outcome = orchestrator.run({"id": "ghost", "repo_path": "no/such"}, lambda plan: [])
        assert outcome.status == "unavailable"
        assert outcome.failures
