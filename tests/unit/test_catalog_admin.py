"""目录服务与治理写入面（附录 C 的管理类页面）。"""

from __future__ import annotations

import json

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.admin import LIFECYCLE_STATES, AdminService
from arkts_wiki.service.catalog import CatalogService


@pytest.fixture()
def store(tmp_path):
    with SqliteKnowledgeStore(str(tmp_path / "k.db")) as handle:
        handle.upsert(
            "repositories",
            [
                {
                    "repo_path": "official/docs",
                    "source_type": "git",
                    "authority_level": "A",
                    "allowed_refs_json": json.dumps(["master"]),
                },
                {"repo_path": "official/specs", "source_type": "file", "authority_level": "A"},
            ],
        )
        handle.upsert(
            "documents",
            [
                {
                    "document_id": "d1",
                    "repo_path": "official/docs",
                    "file_path": "a.md",
                    "title": "A",
                    "lifecycle_state": "published",
                    "upstream_url_status": "missing",
                    "snapshot_url": "/doc/d1",
                },
                {
                    "document_id": "d2",
                    "repo_path": "official/docs",
                    "file_path": "b.md",
                    "title": "B",
                    "lifecycle_state": "published",
                    "review_status": "approved",
                    "upstream_url_status": "resolved",
                    "snapshot_url": "/doc/d2",
                },
                {
                    "document_id": "d3",
                    "repo_path": "official/specs",
                    "file_path": "c.pdf",
                    "title": "C",
                    "lifecycle_state": "tombstoned",
                    "snapshot_url": "/doc/d3",
                },
            ],
        )
        handle.upsert(
            "index_releases",
            [
                {
                    "release_id": "rel-1",
                    "validation_passed": 0,
                    "is_active": 0,
                    "built_at": "2026-08-07T00:00:00+08:00",
                    "quality_metrics_json": json.dumps(
                        {
                            "blocking_issues": [
                                {"code": "missing_upstream_url", "count": 10615}
                            ]
                        }
                    ),
                }
            ],
        )
        handle.upsert(
            "source_gaps",
            [
                {
                    "gap_id": "g1",
                    "title": "华为官网文档缺位",
                    "impact_scope": "HarmonyOS 口径",
                    "user_facing_note": "当前使用 OpenHarmony 口径",
                    "plan": "授权评审后补入",
                    "status": "open",
                    "opened_at": "2026-08-01T00:00:00+08:00",
                }
            ],
        )
        handle.commit()
        yield handle


class TestCatalog:
    def test_sources_expose_whether_remote_is_registered(self, store):
        """远程地址缺失会让 SEA-013 无法建立映射，必须一眼看得出来。"""
        rows = {item["repo_path"]: item for item in CatalogService(store).sources()}
        assert rows["official/docs"]["remote_registered"] is False
        assert rows["official/docs"]["document_count"] == 2

    def test_release_blocking_reasons_come_from_the_builder(self, store):
        """闸门规则属于 IndexBuilder；展示层再判一次会出现「页面说能发、实际发不了」。"""
        release = CatalogService(store).releases()[0]
        assert release["validation_passed"] is False
        assert release["blocking_reasons"][0]["code"] == "missing_upstream_url"

    def test_corpus_health_counts_unregistered_as_unregistered(self, store):
        """license/review 全为 NULL 是「尚未审批」，不是「已批准」。"""
        health = CatalogService(store).corpus_health()
        assert health["license_status"]["unregistered"] == 3
        assert health["review_status"]["unreviewed"] == 2
        assert health["upstream_url_status"]["missing"] == 1
        assert health["corpus_mode"] == "mutable"
        assert health["frozen_documents"] == 0

    def test_corpus_health_identifies_an_entirely_frozen_snapshot(self, store):
        store.upsert(
            "source_snapshots",
            [{
                "snapshot_id": "snapshot-frozen",
                "repo_path": "official/docs",
                "source_kind": "git",
            }],
        )
        for document_id in ("d1", "d2", "d3"):
            store.upsert(
                "documents",
                [{"document_id": document_id, "snapshot_id": "snapshot-frozen"}],
            )
        store.commit()

        health = CatalogService(store).corpus_health()

        assert health["corpus_mode"] == "frozen"
        assert health["frozen_documents"] == 3

        store.upsert(
            "source_snapshots",
            [{
                "snapshot_id": "snapshot-manual",
                "repo_path": "manual/internal",
                "source_kind": "file",
            }],
        )
        store.upsert(
            "documents",
            [{
                "document_id": "d4",
                "repo_path": "manual/internal",
                "file_path": "manual.md",
                "snapshot_id": "snapshot-manual",
                "snapshot_url": "/doc/d4",
            }],
        )
        store.commit()

        mixed = CatalogService(store).corpus_health()

        assert mixed["corpus_mode"] == "mixed"
        assert mixed["frozen_documents"] == 3

    def test_gaps_are_listed_with_user_facing_note(self, store):
        gaps = CatalogService(store).source_gaps(status="open")
        assert gaps[0]["user_facing_note"] == "当前使用 OpenHarmony 口径"


class TestLifecycleTransitions:
    def test_admin_can_publish_withdraw_and_archive(self, store):
        admin = AdminService(store)
        for state in ("withdrawn", "deprecated", "archived", "published"):
            admin.set_lifecycle_state(
                document_id="d1", state=state, actor="alice", reason="演练"
            )
        rows = store.fetch("SELECT lifecycle_state FROM documents WHERE document_id='d1'")
        assert rows[0][0] == "published"

    def test_every_transition_is_audited(self, store):
        admin = AdminService(store)
        admin.set_lifecycle_state(document_id="d1", state="archived", actor="alice")
        events = admin.audit_trail("d1")
        assert events[-1]["action"] == "document.lifecycle"
        assert events[-1]["actor"] == "alice"

    def test_tombstoned_documents_cannot_be_revived_by_review_action(self, store):
        """墓碑由上游删除推导而来，是事实不是决策。"""
        with pytest.raises(ConfigurationError, match="墓碑化"):
            AdminService(store).set_lifecycle_state(
                document_id="d3", state="published", actor="alice"
            )

    def test_tombstoned_is_not_settable(self, store):
        assert "tombstoned" not in LIFECYCLE_STATES
        with pytest.raises(ConfigurationError, match="未知生命周期状态"):
            AdminService(store).set_lifecycle_state(
                document_id="d1", state="tombstoned", actor="alice"
            )

    def test_actor_is_mandatory(self, store):
        with pytest.raises(ConfigurationError, match="操作人"):
            AdminService(store).set_lifecycle_state(
                document_id="d1", state="archived", actor=""
            )


class TestReviewQueue:
    def test_frozen_git_and_pdf_documents_are_not_queued(self, store):
        assert AdminService(store).review_queue() == []

    def test_manual_namespace_is_case_sensitive(self, store):
        store.upsert(
            "documents",
            [
                {
                    "document_id": "not-manual-1",
                    "repo_path": "Manual/not-manual",
                    "file_path": "notes/a.md",
                    "title": "Wrong-case namespace",
                    "lifecycle_state": "published",
                    "snapshot_url": "/doc/not-manual-1",
                }
            ],
        )
        store.commit()
        assert AdminService(store).review_queue() == []

    def test_manual_null_review_status_is_reported_as_unreviewed(self, store):
        store.upsert(
            "documents",
            [
                {
                    "document_id": "manual-1",
                    "repo_path": "manual/internal",
                    "file_path": "notes/a.md",
                    "title": "人工文档",
                    "lifecycle_state": "published",
                    "snapshot_url": "/doc/manual-1",
                }
            ],
        )
        store.commit()
        queue = AdminService(store).review_queue()
        statuses = {item["document_id"]: item["review_status"] for item in queue}
        assert statuses == {"manual-1": "unreviewed"}

    def test_queue_can_be_filtered(self, store):
        store.upsert(
            "documents",
            [
                {
                    "document_id": "manual-unreviewed",
                    "repo_path": "manual/internal",
                    "file_path": "notes/unreviewed.md",
                    "title": "待审人工文档",
                    "lifecycle_state": "published",
                    "snapshot_url": "/doc/manual-unreviewed",
                },
                {
                    "document_id": "manual-approved",
                    "repo_path": "manual/external",
                    "file_path": "notes/approved.md",
                    "title": "已审人工文档",
                    "lifecycle_state": "published",
                    "review_status": "approved",
                    "snapshot_url": "/doc/manual-approved",
                },
            ],
        )
        store.commit()
        queue = AdminService(store).review_queue(status="unreviewed")
        assert {item["document_id"] for item in queue} == {"manual-unreviewed"}

    def test_unknown_filter_is_rejected(self, store):
        with pytest.raises(ConfigurationError, match="未知审核状态"):
            AdminService(store).review_queue(status="whatever")


class TestRemoteRegistration:
    def test_registering_a_remote_enables_url_resolution(self, store):
        from arkts_wiki.service.library import LibraryService

        admin = AdminService(store)
        assert (
            LibraryService(store).resolve_url("https://gitcode.com/a/docs/blob/m/a.md").status
            == "remote_not_registered"
        )
        admin.register_remote(
            repo_path="official/docs",
            remote="https://gitcode.com/a/docs.git",
            registered_by="alice",
            rationale="已批准的镜像来源",
        )
        result = LibraryService(store).resolve_url("https://gitcode.com/a/docs/blob/m/a.md")
        assert result.status == "resolved"
        assert result.document["document_id"] == "d1"

    def test_non_https_remote_is_rejected(self, store):
        with pytest.raises(ConfigurationError, match="https"):
            AdminService(store).register_remote(
                repo_path="official/docs",
                remote="git@gitcode.com:a/docs.git",
                registered_by="alice",
                rationale="x",
            )

    def test_registration_is_audited(self, store):
        admin = AdminService(store)
        admin.register_remote(
            repo_path="official/docs",
            remote="https://gitcode.com/a/docs.git",
            registered_by="alice",
            rationale="已批准",
        )
        events = admin.audit_trail("official/docs")
        assert events[-1]["action"] == "repository.register_remote"

    def test_unknown_repository_is_rejected(self, store):
        with pytest.raises(ConfigurationError, match="不存在"):
            AdminService(store).register_remote(
                repo_path="official/nope",
                remote="https://gitcode.com/a/b.git",
                registered_by="alice",
                rationale="x",
            )
