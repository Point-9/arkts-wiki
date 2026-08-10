"""治理服务测试（LIC-001~LIC-005 / §3.4）。

重点验证三件最容易出错、且出错时不会报警的事：

1. 授权决策**追加而非覆盖**——就地改写会抹掉"谁在何时批准了什么"；
2. **文件级优先于仓库级**——搞反会让例外条款失效；
3. 闸门对 NULL **默认拒绝**——把"尚未审批"当"已批准"会让未授权内容静默进入检索。
"""

from __future__ import annotations

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.index.backends.base import OP_IN, RECALL_KEYWORD, FilterExpression
from arkts_wiki.index.backends.sqlite import SqliteSearchBackend
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service import AdminService, SearchService

from tests.fakes.capabilities import fake_capabilities

REPO = "official/demo_repo"


@pytest.fixture()
def store(tmp_path):
    with SqliteKnowledgeStore(str(tmp_path / "k.db"), create=True) as handle:
        handle.upsert("repositories", [{"repo_path": REPO}])
        handle.upsert(
            "documents",
            [
                {
                    "document_id": "doc-open",
                    "repo_path": REPO,
                    "file_path": "docs/open.md",
                    "snapshot_url": "/d/doc-open",
                },
                {
                    "document_id": "doc-restricted",
                    "repo_path": REPO,
                    "file_path": "vendor/restricted.md",
                    "snapshot_url": "/d/doc-restricted",
                },
            ],
        )
        handle.commit()
        yield handle


@pytest.fixture()
def admin(store):
    return AdminService(store)


def _approve(admin, **kwargs):
    defaults = dict(
        repo_path=REPO,
        status="approved",
        decided_by="legal@example.com",
        rationale="Apache-2.0 允许内部检索",
        license_spdx="Apache-2.0",
        allowed_uses=("internal_search", "full_text_display"),
    )
    return admin.decide_license(**{**defaults, **kwargs})


class TestDecisionIsAppendOnly:
    """LIC-005：授权变更必须留下历史。"""

    def test_new_decision_supersedes_instead_of_overwriting(self, admin, store):
        first = _approve(admin)
        second = admin.decide_license(
            repo_path=REPO,
            status="denied",
            decided_by="legal@example.com",
            rationale="上游改为 GPL",
        )
        rows = dict(
            store.fetch(
                "SELECT policy_id, superseded_by FROM license_policies", []
            )
        )
        assert rows[first.policy_id] == second.policy_id, "旧决策必须指向新决策"
        assert rows[second.policy_id] is None
        assert len(rows) == 2, "旧行不得被删除或改写"

    def test_only_one_active_policy_per_scope(self, admin):
        _approve(admin)
        _approve(admin, rationale="复审确认")
        active = [p for p in admin.active_policies(REPO) if not p.path_glob]
        assert len(active) == 1

    def test_history_survives_revocation(self, admin):
        granted = _approve(admin)
        admin.revoke_license(
            repo_path=REPO, decided_by="legal@example.com", rationale="授权到期"
        )
        trail = admin.audit_trail(REPO)
        assert [item["action"] for item in trail] == ["license.decide", "license.decide"]
        assert trail[0]["after"]["status"] == "approved"
        assert trail[1]["after"]["status"] == "denied"
        assert granted.policy_id in trail[1]["before"]["superseded_policies"]


class TestScopePrecedence:
    """LIC-001：文件级策略覆盖仓库级策略。"""

    def test_file_level_overrides_repository_level(self, admin):
        _approve(admin)
        admin.decide_license(
            repo_path=REPO,
            path_glob="vendor/**",
            status="denied",
            decided_by="legal@example.com",
            rationale="第三方代码未取得转授权",
        )
        assert admin.effective_license(REPO, "docs/open.md").status == "approved"
        assert admin.effective_license(REPO, "vendor/restricted.md").status == "denied"

    def test_absent_decision_returns_none_not_approved(self, admin):
        """没有决策就是没有决策，不得退化为默认批准。"""
        assert admin.effective_license(REPO) is None
        assert admin.effective_license(REPO, "docs/open.md") is None


class TestDecisionValidation:
    def test_approval_must_declare_permitted_uses(self, admin):
        """LIC-002：不限定用途的批准无法执行。"""
        with pytest.raises(ConfigurationError, match="用途"):
            admin.decide_license(
                repo_path=REPO,
                status="approved",
                decided_by="legal@example.com",
                rationale="看起来没问题",
            )

    def test_decision_requires_actor_and_rationale(self, admin):
        with pytest.raises(ConfigurationError, match="决策人"):
            admin.decide_license(
                repo_path=REPO, status="denied", decided_by="", rationale="x"
            )

    @pytest.mark.parametrize("bad", ["allowed", "APPROVED", "unknown"])
    def test_rejects_unknown_status(self, admin, bad):
        with pytest.raises(ConfigurationError, match="授权状态"):
            admin.decide_license(
                repo_path=REPO, status=bad, decided_by="a", rationale="b"
            )


class TestProjection:
    """投影是派生数据，权威记录始终是 license_policies。"""

    def test_projection_is_recomputable(self, admin, store):
        _approve(admin)
        admin.decide_license(
            repo_path=REPO,
            path_glob="vendor/**",
            status="denied",
            decided_by="legal@example.com",
            rationale="第三方代码",
        )
        first = admin.apply_license_decisions()
        snapshot = sorted(
            store.fetch("SELECT document_id, license_status FROM documents", [])
        )
        second = admin.apply_license_decisions()
        assert first == second
        assert sorted(
            store.fetch("SELECT document_id, license_status FROM documents", [])
        ) == snapshot
        assert dict(snapshot) == {
            "doc-open": "approved",
            "doc-restricted": "denied",
        }

    def test_undecided_sources_stay_null(self, admin, store):
        """「尚未决策」与「已决策为 pending」是不同的事实，混同会让审批进度不可见。"""
        counts = admin.apply_license_decisions()
        assert counts == {"repositories": 0, "documents": 0}
        statuses = {
            row[0] for row in store.fetch("SELECT license_status FROM documents", [])
        }
        assert statuses == {None}


class TestLicenseGate:
    """LIC-002：非白名单内容不得进入正式检索。"""

    GATE_CONFIG = {
        "license_gate": {"enabled": True, "allowed_statuses": ["approved"]}
    }
    RETRIEVAL = {
        "retrieval_profile_version": "test",
        "default_result_count": 10,
        "allowed_result_counts": [5, 10, 20],
        "relevance_threshold": {"min_term_coverage": 0.6, "computed_on": "embed_text"},
        "ranking": {"enabled": False},
    }

    def _service(self, db_path, governance):
        backend = SqliteSearchBackend(db_path, release_id="gate-test")
        service = SearchService(
            backend,
            self.RETRIEVAL,
            capabilities=fake_capabilities(
                release_id="gate-test", channels=(RECALL_KEYWORD,)
            ),
            governance_config=governance,
        )
        return service, backend

    def test_gate_defaults_to_approved_only(self, tmp_path):
        service, backend = self._service(
            str(_gate_db(tmp_path)), self.GATE_CONFIG
        )
        try:
            response = service.document_search("授权 测试 文档")
            assert [hit.document_id for hit in response.results] == ["doc-open"]
        finally:
            backend.close()

    def test_null_license_is_refused_not_admitted(self, tmp_path):
        """默认拒绝：把「尚未审批」当「已批准」会让未授权内容静默进入检索。"""
        service, backend = self._service(str(_gate_db(tmp_path, approve=False)), self.GATE_CONFIG)
        try:
            assert service.document_search("授权 测试 文档").results == ()
        finally:
            backend.close()

    def test_disabled_gate_does_not_filter(self, tmp_path):
        service, backend = self._service(
            str(_gate_db(tmp_path, approve=False)), {"license_gate": {"enabled": False}}
        )
        try:
            assert len(service.document_search("授权 测试 文档").results) == 2
        finally:
            backend.close()

    def test_enabled_gate_without_whitelist_is_rejected(self, tmp_path):
        """空白名单会使检索恒为空集，必须显式配置而非隐式轻信。"""
        backend = SqliteSearchBackend(str(_gate_db(tmp_path)), release_id="x")
        try:
            with pytest.raises(ConfigurationError, match="空白名单"):
                SearchService(
                    backend,
                    self.RETRIEVAL,
                    capabilities=fake_capabilities(channels=(RECALL_KEYWORD,)),
                    governance_config={"license_gate": {"enabled": True}},
                )
        finally:
            backend.close()

    def test_empty_whitelist_filter_is_rejected_at_construction(self, tmp_path):
        """``IN ()`` 是非法 SQL，实现不得因此退化成不过滤。

        v2 把这一层防护前移到过滤表达式本身：空取值集既可以被读成
        「什么都不允许」也可以被读成「不限制」，两种读法差得太远，不应存在。
        """
        with pytest.raises(ValueError, match="必须给出取值"):
            FilterExpression("license_status", OP_IN, ())


class TestSourceGap:
    """§3.4：缺口必须对用户可见。"""

    def test_gap_requires_user_facing_note(self, admin):
        with pytest.raises(ConfigurationError, match="用户可见"):
            admin.open_source_gap(
                title="缺少 ArkUI-X 文档",
                impact_scope="跨平台",
                user_facing_note="",
                plan="待评估",
                opened_by="ops",
            )

    def test_open_gaps_surface_as_notices(self, admin):
        admin.open_source_gap(
            title="缺少 ArkUI-X 文档",
            impact_scope="跨平台",
            user_facing_note="跨平台相关内容尚未收录",
            plan="M1 补充",
            opened_by="ops",
        )
        assert admin.open_gap_notices() == ("跨平台相关内容尚未收录",)

    def test_closed_gaps_stop_notifying(self, admin, store):
        gap_id = admin.open_source_gap(
            title="缺少 ArkUI-X 文档",
            impact_scope="跨平台",
            user_facing_note="跨平台相关内容尚未收录",
            plan="M1 补充",
            opened_by="ops",
        )
        admin.close_source_gap(gap_id=gap_id, closed_by="ops", note="已收录")
        assert admin.open_gap_notices() == ()
        assert admin.audit_trail(gap_id)[-1]["after"]["status"] == "closed"


class TestReview:
    def test_review_change_is_audited(self, admin):
        admin.set_review_status(
            document_id="doc-open", status="approved", reviewer="editor", note="核对无误"
        )
        trail = admin.audit_trail("doc-open")
        assert trail[-1]["action"] == "document.review"
        assert trail[-1]["before"]["review_status"] is None
        assert trail[-1]["after"]["review_status"] == "approved"

    def test_unknown_document_is_rejected(self, admin):
        with pytest.raises(ConfigurationError, match="文档不存在"):
            admin.set_review_status(
                document_id="missing", status="approved", reviewer="editor"
            )


def _gate_db(tmp_path, *, approve: bool = True):
    """构造一个可检索的最小库：两篇文档，其一已批准。"""
    path = tmp_path / "gate.db"
    chunks = [
        {
            "chunk_id": f"chunk-{doc}",
            "document_id": doc,
            "revision_id": f"rev-{doc}",
            "text": "授权 测试 文档 正文",
            "embed_text": "授权 测试 文档 正文",
            "snapshot_url": f"/c/{doc}",
            "line_start": 1,
            "line_end": 2,
        }
        for doc in ("doc-open", "doc-restricted")
    ]
    with SqliteKnowledgeStore(str(path), create=True) as store:
        store.upsert("repositories", [{"repo_path": REPO}])
        store.upsert(
            "documents",
            [
                {
                    "document_id": "doc-open",
                    "repo_path": REPO,
                    "file_path": "docs/open.md",
                    "snapshot_url": "/d/doc-open",
                    "license_status": "approved" if approve else None,
                },
                {
                    "document_id": "doc-restricted",
                    "repo_path": REPO,
                    "file_path": "vendor/restricted.md",
                    "snapshot_url": "/d/doc-restricted",
                    "license_status": None,
                },
            ],
        )
        store.upsert("chunks", chunks)
        store.sync_chunk_index(chunks)
        store.commit()
    return path
