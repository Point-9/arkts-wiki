"""人工文档上传与发布（MAN-001、MAN-004~MAN-009、MAN-011）。"""

from __future__ import annotations

import json

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.errors import ConfigurationError
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.admin import AdminService
from arkts_wiki.service.manual import (
    MANUAL_NAMESPACE,
    PIPELINE_STAGES,
    REQUIRED_METADATA,
    ManualDocumentRejected,
    ManualDocumentService,
)

BODY = """# 内部布局规范

## 概述

内部团队约定：列表类页面统一使用 Column 承载，横向排布使用 Row。

## 用法

具体做法是先确定主轴方向，再设置交叉轴对齐方式，最后处理间距。
不要在滚动容器内嵌套同方向的滚动容器。

## 注意事项

超过一屏的列表必须使用懒加载，否则首屏构建时间会明显变长。
"""


def metadata(**overrides) -> dict:
    payload = {
        "title": "内部布局规范",
        "source_kind": "manual_internal",
        "author": "alice",
        "platforms": ["openharmony"],
        "api_levels": [18],
        "language": "zh-CN",
        "doc_type": "explanation",
        "authorization": "approved",
        "edited_at": "2026-08-10T10:00:00+08:00",
    }
    payload.update(overrides)
    return payload


@pytest.fixture(scope="module")
def chunking():
    return ConfigBundle("config").chunking.data


@pytest.fixture()
def store(tmp_path):
    with SqliteKnowledgeStore(str(tmp_path / "k.db")) as handle:
        yield handle


@pytest.fixture()
def service(store, chunking, tmp_path):
    return ManualDocumentService(
        store, chunking, work_root=str(tmp_path), admin=AdminService(store)
    )


def upload(service, **overrides) -> object:
    payload = {
        "space": "internal",
        "path": "guides/layout.md",
        "content": BODY.encode("utf-8"),
        "metadata": metadata(),
        "uploaded_by": "alice",
    }
    payload.update(overrides)
    return service.upload(**payload)


class TestPipelineOrder:
    """MAN-004 的顺序不是实现偏好。"""

    def test_stages_are_frozen(self):
        assert PIPELINE_STAGES == (
            "format",
            "safety",
            "parse",
            "dedup",
            "metadata",
            "preview",
            "review",
        )

    def test_format_failure_precedes_metadata_failure(self, service):
        """格式坏掉时不该先抱怨元数据——上传者根本改不动格式之外的东西。"""
        with pytest.raises(ManualDocumentRejected) as caught:
            upload(service, content=b"\xff\xfe not utf8", metadata={})
        assert caught.value.stage == "format"

    def test_duplicate_is_reported_before_metadata(self, service, store):
        """让"这份内容已经存在"先暴露，而不是先让人补齐一堆元数据。"""
        upload(service)
        service.submit_for_review(_id(service, store), actor="bob")
        service.publish(_id(service, store), actor="bob")

        with pytest.raises(ManualDocumentRejected) as caught:
            upload(service, path="guides/copy.md", metadata={"title": "副本"})
        assert caught.value.stage == "dedup"

    def test_duplicate_pending_manual_revision_is_also_rejected(self, service):
        upload(service)
        with pytest.raises(
            ManualDocumentRejected, match="duplicate_pending_manual_revision"
        ):
            upload(service, path="guides/pending-copy.md")

    def test_duplicate_lookup_also_checks_the_active_runtime(
        self, store, chunking, tmp_path
    ):
        active = ManualDocumentService(
            store,
            chunking,
            work_root=str(tmp_path),
            active_duplicate_lookup=lambda _digest, _document_id: {
                "document_id": "doc-active",
                "title": "活动发布中的旧修订",
                "snapshot_url": "/documents/doc-active?revision=rev-active",
            },
        )
        with pytest.raises(ManualDocumentRejected, match="exact_duplicate") as caught:
            upload(active)
        assert caught.value.context["existing_document_id"] == "doc-active"


class TestFormatAndSafety:
    def test_empty_content_is_rejected(self, service):
        with pytest.raises(ManualDocumentRejected, match="empty_content"):
            upload(service, content=b"")

    def test_blank_content_is_rejected(self, service):
        with pytest.raises(ManualDocumentRejected, match="blank_content"):
            upload(service, content=b"   \n\n  ")

    def test_non_utf8_is_rejected_not_silently_replaced(self, service):
        """errors='replace' 会把损坏文件发布成满是 U+FFFD 的正文。"""
        with pytest.raises(ManualDocumentRejected, match="not_utf8"):
            upload(service, content="标题正文内容".encode("gbk"))

    def test_oversized_content_is_rejected(self, service):
        with pytest.raises(ManualDocumentRejected, match="too_large"):
            upload(service, content=b"# x\n\n" + b"a" * (2 * 1024 * 1024))

    @pytest.mark.parametrize(
        "path", ["../escape.md", "/abs/path.md", "guides/../../etc/passwd.md"]
    )
    def test_path_traversal_is_blocked(self, service, path):
        with pytest.raises(ManualDocumentRejected) as caught:
            upload(service, path=path)
        assert caught.value.stage in ("format", "safety")

    def test_non_markdown_path_is_rejected(self, service):
        with pytest.raises(ManualDocumentRejected, match="bad_path"):
            upload(service, path="guides/layout.txt")

    def test_control_characters_are_rejected(self, service):
        with pytest.raises(ManualDocumentRejected, match="control_characters"):
            upload(service, content=b"# \x00\x01\n\nbody text here")

    @pytest.mark.parametrize(
        "payload",
        (
            "# XSS\n\n<script>alert(document.cookie)</script>",
            '# XSS\n\n<img src="x" onerror="alert(1)">',
            "# XSS\n\n[click](javascript:alert(1))",
        ),
    )
    def test_active_markup_is_rejected(self, service, payload):
        with pytest.raises(ManualDocumentRejected, match="unsafe_markup"):
            upload(service, content=payload.encode("utf-8"))

    @pytest.mark.parametrize(
        "payload",
        (
            "# Secret\n\n-----BEGIN PRIVATE KEY-----\nnot-for-indexing",
            "# Secret\n\nghp_abcdefghijklmnopqrstuvwxyzABCDEFGH",
            "# Secret\n\nsk-abcdefghijklmnopqrstuvwxyz123456",
        ),
    )
    def test_high_confidence_secrets_are_rejected_without_echo(self, service, payload):
        with pytest.raises(ManualDocumentRejected, match="suspected_secret") as caught:
            upload(service, content=payload.encode("utf-8"))
        assert payload not in str(caught.value)

    def test_tabs_and_newlines_are_allowed(self, service):
        draft = upload(service, content=b"# Title\n\n\tindented code line\n\nmore text")
        assert draft.state == "draft"


class TestParsing:
    def test_parsing_reuses_the_corpus_chunking_profile(self, service, chunking):
        """人工文档若用不同切片规则，它在检索里的行为就和其余语料不一样。"""
        draft = upload(service)
        assert draft.preview["chunks"] >= 1
        assert draft.preview["sections"] >= 3

    def test_stub_without_body_is_rejected(self, service):
        """AC-MAN-07：解析失败不得发布为空文档；只有标题的存根同理。"""
        with pytest.raises(ManualDocumentRejected, match="no_indexable_content"):
            upload(service, content="# 只有标题\n".encode("utf-8"))

    def test_preview_does_not_echo_the_whole_body(self, service):
        preview = upload(service).preview
        assert len(preview["first_chunks"]) <= 3


class TestMetadata:
    @pytest.mark.parametrize("field", sorted(REQUIRED_METADATA))
    def test_each_required_field_is_enforced(self, service, field):
        payload = metadata()
        payload.pop(field)
        with pytest.raises(ManualDocumentRejected) as caught:
            upload(service, metadata=payload)
        assert caught.value.stage == "metadata"
        assert field in caught.value.context["missing"]

    def test_external_source_must_record_upstream_url(self, service):
        """MAN-006。"""
        with pytest.raises(ManualDocumentRejected, match="missing_upstream_url"):
            upload(service, space="external", metadata=metadata(source_kind="manual_external"))

    def test_external_source_with_url_is_accepted(self, service):
        draft = upload(
            service,
            space="external",
            metadata=metadata(
                source_kind="manual_external", upstream_url="https://example.com/a"
            ),
        )
        assert draft.repo_path == f"{MANUAL_NAMESPACE}/external"

    def test_pending_authorization_is_saved_but_cannot_publish(self, service, store):
        """草稿可待审；LIC-002 仍阻止它进入在线知识。"""
        upload(service, metadata=metadata(authorization="pending"))
        manual_id = _id(service, store)
        service.submit_for_review(manual_id, actor="alice")
        with pytest.raises(ManualDocumentRejected, match="authorization_not_approved"):
            service.publish(manual_id, actor="bob")
        assert store.count("documents") == 0

    def test_unknown_source_kind_is_rejected(self, service):
        with pytest.raises(ManualDocumentRejected, match="server_owned_field_mismatch"):
            upload(service, metadata=metadata(source_kind="git"))


def _id(service, store) -> str:
    rows = store.fetch("SELECT manual_document_id FROM manual_documents LIMIT 1")
    return rows[0][0]


class TestReviewGate:
    """AC-MAN-08：绕过预览或审核直接发布必须被服务端拒绝。"""

    def test_draft_cannot_be_published_directly(self, service, store):
        upload(service)
        with pytest.raises(ManualDocumentRejected, match="not_in_review"):
            service.publish(_id(service, store), actor="bob")

    def test_draft_content_is_not_searchable_before_publish(self, service, store):
        upload(service)
        assert store.count("chunks") == 0
        assert store.count("documents") == 0

    def test_publish_after_review_writes_documents_and_index(self, service, store):
        upload(service)
        manual_id = _id(service, store)
        service.submit_for_review(manual_id, actor="alice")
        assert service.publish(manual_id, actor="bob") == "published"
        assert store.count("documents") == 1
        assert store.count("chunks") >= 1
        # MAN-010：切片必须同时进入全文索引，否则发布后搜不到
        assert store.fetch("SELECT count(*) FROM chunks_fts")[0][0] >= 1

    def test_rejection_requires_a_reason(self, service, store):
        upload(service)
        manual_id = _id(service, store)
        service.submit_for_review(manual_id, actor="alice")
        with pytest.raises(ConfigurationError, match="原因"):
            service.reject(manual_id, actor="bob", note="")


class TestLifecycle:
    """MAN-008 / AC-MAN-05 / AC-MAN-09。"""

    @pytest.fixture()
    def published(self, service, store):
        upload(service)
        manual_id = _id(service, store)
        service.submit_for_review(manual_id, actor="alice")
        service.publish(manual_id, actor="bob")
        return manual_id

    @pytest.mark.parametrize("action", ["withdraw", "deprecate", "archive"])
    def test_retiring_removes_chunks_but_keeps_the_document(
        self, service, store, published, action
    ):
        getattr(service, action)(published, actor="bob", note="演练")
        assert store.count("chunks") == 0
        assert store.fetch("SELECT count(*) FROM chunks_fts")[0][0] == 0
        # 文档行保留：旧链接仍可解析并显示当前状态
        rows = store.fetch("SELECT lifecycle_state, chunk_count FROM documents")
        assert rows[0] == (action.replace("withdraw", "withdrawn").replace("deprecate", "deprecated").replace("archive", "archived"), 0)

    def test_restore_puts_it_back_into_search(self, service, store, published):
        service.withdraw(published, actor="bob")
        assert store.count("chunks") == 0
        assert service.restore(published, actor="bob") == "published"
        assert store.count("chunks") >= 1
        assert store.fetch("SELECT count(*) FROM chunks_fts")[0][0] >= 1

    def test_history_is_preserved_across_transitions(self, service, published):
        service.withdraw(published, actor="bob", note="内容过时")
        service.restore(published, actor="carol", note="已更新")
        states = [item["state"] for item in service.history(published)]
        assert states == ["draft", "in_review", "published", "withdrawn", "published"]
        notes = [item["note"] for item in service.history(published)]
        assert "内容过时" in notes

    def test_transitions_are_audited(self, service, store, published):
        events = AdminService(store).audit_trail(published)
        assert [event["action"] for event in events] == [
            "manual_document.uploaded",
            "manual_document.in_review",
            "manual_document.published",
        ]

    def test_searchability_follows_state(self, service, published):
        assert service.is_searchable(published) is True
        service.archive(published, actor="bob")
        assert service.is_searchable(published) is False


class TestRevisions:
    def test_exact_upload_retry_does_not_duplicate_revision_history_or_audit(
        self, service, store
    ):
        first = upload(service)
        second = upload(service)
        assert second.manual_document_id == first.manual_document_id
        assert second.revision_id == first.revision_id
        assert len(service.history(first.manual_document_id)) == 1
        events = AdminService(store).audit_trail(first.manual_document_id)
        assert [event["action"] for event in events] == [
            "manual_document.uploaded"
        ]

    def test_new_revision_leaves_no_orphan_chunks(self, service, store):
        """内容变化的切片会换 chunk_id；不清旧切片，旧的会永远留在检索里。

        不能断言新旧集合完全不相交：未改动的章节本就应保持同一 chunk_id
        （AC-DAT-13 的稳定性要求）。要验的是**没有孤儿残留**。
        """
        upload(service)
        manual_id = _id(service, store)
        service.submit_for_review(manual_id, actor="alice")
        service.publish(manual_id, actor="bob")
        first = {row[0] for row in store.fetch("SELECT chunk_id FROM chunks")}

        upload(service, content=BODY.replace("Column", "Flex").encode("utf-8"))
        service.submit_for_review(manual_id, actor="alice")
        service.publish(manual_id, actor="bob")
        second = {row[0] for row in store.fetch("SELECT chunk_id FROM chunks")}

        assert first != second, "改动过的章节应产生新的 chunk_id"
        assert first & second, "未改动的章节应保持同一 chunk_id"
        indexed = {row[0] for row in store.fetch("SELECT chunk_id FROM chunks_fts")}
        assert indexed == second, "全文索引必须与主表一致，不得残留旧切片"

    def test_manual_revision_is_recorded_for_the_release_gate(self, service, store):
        """§9.2：人工来源必须记录人工修订号，否则发布闸门拦下。"""
        upload(service)
        upload(service, content=BODY.replace("Column", "Flex").encode("utf-8"))
        history = json.loads(
            store.fetch("SELECT revision_history_json FROM manual_documents")[0][0]
        )
        assert history["current"]["manual_revision"] == "r2"


class TestBatchUpload:
    def test_one_failure_does_not_reject_the_batch(self, service):
        """整批回滚会让上传者为一个错别字重传全部文件。"""
        result = service.upload_batch(
            [
                {
                    "space": "internal",
                    "path": "a.md",
                    "content": BODY.encode("utf-8"),
                    "metadata": metadata(title="A"),
                },
                {
                    "space": "internal",
                    "path": "b.md",
                    "content": b"",
                    "metadata": metadata(title="B"),
                },
            ],
            uploaded_by="alice",
        )
        assert len(result["accepted"]) == 1
        assert result["rejected"][0]["path"] == "b.md"
        assert result["rejected"][0]["stage"] == "format"


class TestNamespaceIsolation:
    """MAN-007。"""

    def test_manual_documents_live_under_the_reserved_prefix(self, service):
        assert upload(service).repo_path.startswith(f"{MANUAL_NAMESPACE}/")

    def test_ingest_refuses_sources_in_the_manual_namespace(self):
        """靠约定的话，某天新增一个 repo_path 落在前缀下，覆盖会静默发生。"""
        from arkts_wiki.ingest.pipeline import _reject_manual_namespace

        with pytest.raises(ValueError, match="MAN-007"):
            _reject_manual_namespace("manual/internal", "some_source")
        _reject_manual_namespace("official/openharmony_gitcode/docs", "ok")
