"""知识层存储与增量应用的单元测试。

重点验证三件事，它们都是"错了不会报错、只会悄悄丢数据"的类型：
标识碰撞检测、增量幂等、墓碑生效范围。
"""

from __future__ import annotations

import sqlite3
import time

import pytest

from arkts_wiki.errors import ContractViolation
from arkts_wiki.knowledge import (
    KnowledgeDelta,
    KnowledgeStore,
    SqliteKnowledgeStore,
    Tombstone,
)
from arkts_wiki.knowledge.store import KNOWLEDGE_SCHEMA_VERSION
from arkts_wiki.knowledge.writer import DeltaWriter


def _document(doc_id: str, **overrides) -> dict:
    record = {
        "document_id": doc_id,
        "revision_id": f"rev_{doc_id}",
        "snapshot_id": "snap1",
        "repo_path": "official/demo",
        "file_path": f"{doc_id}.md",
        "title": doc_id,
        "language": "zh-cn",
        "doc_type": "guide",
        "source_format": "markdown",
        "normalized_hash": f"hash_{doc_id}",
        "chunk_count": 1,
        "snapshot_url": f"/doc/{doc_id}@rev_{doc_id}",
    }
    record.update(overrides)
    return record


def _chunk(chunk_id: str, document_id: str, text: str = "内容", **overrides) -> dict:
    record = {
        "chunk_id": chunk_id,
        "document_id": document_id,
        "revision_id": f"rev_{document_id}",
        "chunk_index": 0,
        "text": text,
        "embed_text": text,
        "content_hash": f"ch_{chunk_id}",
        "chars": len(text),
        "snapshot_url": f"/doc/{document_id}#chunk-{chunk_id}",
    }
    record.update(overrides)
    return record


def _symbol(symbol_id: str, name: str = "Column", **overrides) -> dict:
    record = {
        "symbol_id": symbol_id,
        "snapshot_id": "snap1",
        "repo_path": "official/demo",
        "file_path": "api.d.ts",
        "kind": "class",
        "name": name,
        "qualified_name": name,
        "snapshot_url": f"/symbol/{symbol_id}",
    }
    record.update(overrides)
    return record


@pytest.fixture()
def store(tmp_path):
    with SqliteKnowledgeStore(str(tmp_path / "knowledge.db")) as handle:
        yield handle


class TestSchema:
    def test_all_entities_exist(self, store):
        """SRS §9.1 的表一次建齐；缺表会在很久以后才暴露为一次真实迁移。"""
        expected = {
            "repositories", "baselines", "source_snapshots", "sync_runs", "file_revisions",
            "exclusions", "dedup_clusters", "dedup_members", "dedup_not_merged",
            "license_policies", "source_gaps",
            "documents", "document_revisions", "sections", "chunks", "symbols", "relations",
            "tombstones", "manual_documents",
            "auth_sessions", "publication_jobs", "manual_publications", "schema_migrations",
            "ingestion_runs", "index_releases", "chunking_profiles", "analyzer_profiles",
            "release_profiles",
            "ai_drafts", "ai_sessions", "search_queries", "feedback", "audit_events",
            "eval_sets", "eval_runs",
        }
        assert expected <= set(store.tables())

    def test_schema_version_recorded(self, store):
        rows = store.fetch("SELECT value FROM schema_meta WHERE key='schema_version'")
        assert rows[0][0] == KNOWLEDGE_SCHEMA_VERSION

    def test_reopen_rejects_version_mismatch(self, tmp_path):
        path = str(tmp_path / "k.db")
        with SqliteKnowledgeStore(path):
            pass
        # 直接改库而不走存储接口：这里模拟的就是“旧版本遗留的库文件”，
        # 它本来就不可能是由当前代码写出来的
        connection = sqlite3.connect(path)
        try:
            connection.execute("UPDATE schema_meta SET value='knowledge-0.0.1' WHERE key='schema_version'")
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(ContractViolation):
            SqliteKnowledgeStore(path)

    def test_read_only_store_serves_reads_and_rejects_writes(self, tmp_path):
        path = str(tmp_path / "readonly.db")
        with SqliteKnowledgeStore(path) as writable:
            writable.upsert("documents", [_document("a")])
            writable.commit()
        with SqliteKnowledgeStore(path, read_only=True) as readonly:
            assert readonly.count("documents") == 1
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                readonly.upsert("documents", [_document("b")])


class TestUpsert:
    def test_reports_inserted_and_updated(self, store):
        first = store.upsert("documents", [_document("a"), _document("b")])
        assert (first.inserted, first.updated, first.collisions) == (2, 0, 0)
        second = store.upsert("documents", [_document("a", title="改名"), _document("c")])
        assert (second.inserted, second.updated) == (1, 1)
        assert store.count("documents") == 3
        assert store.fetch("SELECT title FROM documents WHERE document_id='a'")[0][0] == "改名"

    def test_same_batch_duplicate_key_is_a_collision(self, store):
        """同批次内主键重复是标识缺陷，不能靠主键覆盖静默吞掉（ARCHITECTURE §4.2）。"""
        result = store.upsert("symbols", [_symbol("s1"), _symbol("s1", name="Row")])
        assert result.collisions == 1
        assert result.collision_ids == ("s1",)
        assert store.count("symbols") == 1

    def test_missing_primary_key_is_rejected(self, store):
        with pytest.raises(ContractViolation):
            store.upsert("documents", [{"title": "无主键"}])

    def test_unknown_table_is_rejected(self, store):
        with pytest.raises(ContractViolation):
            store.upsert("no_such_table", [{"x": 1}])

    def test_unknown_fields_are_surfaced(self, store):
        """字段落不进任何列意味着契约与模式脱节，必须可见。"""
        result = store.upsert("documents", [_document("a", nonexistent_field=1)])
        assert result.unknown_fields == ("nonexistent_field",)

    def test_extra_fields_go_to_extra_json(self, store):
        store.upsert(
            "relations",
            [
                {
                    "relation_id": "r1",
                    "kind": "file_imports_sdk_module",
                    "source": "file:a.ets",
                    "target": "sdk_module:@kit.ArkUI",
                    "confidence": 1.0,
                    "evidence": "显式 import",
                    "imported_names": ["Column"],
                }
            ],
        )
        stored = store.fetch("SELECT extra_json FROM relations WHERE relation_id='r1'")[0][0]
        assert "imported_names" in stored

    def test_collection_values_are_serialized_stably(self, store):
        store.upsert("documents", [_document("a", api_levels=[12, 11])])
        store.upsert("documents", [_document("b", api_levels=[12, 11])])
        rows = store.fetch("SELECT api_levels FROM documents ORDER BY document_id")
        assert rows[0][0] == rows[1][0]


class TestDeltaApplication:
    def _delta(self) -> KnowledgeDelta:
        delta = KnowledgeDelta()
        delta.extend("documents", [_document("a"), _document("b")])
        delta.extend("chunks", [_chunk("c1", "a", "ArkTS 状态管理"), _chunk("c2", "b")])
        delta.extend("symbols", [_symbol("s1")])
        return delta

    def test_apply_writes_entities_and_index(self, store):
        writer = DeltaWriter(store)
        writer.apply(self._delta())
        assert store.count("documents") == 2
        assert store.count("chunks") == 2
        assert store.count("chunks_fts") == 2
        assert store.count("symbols_fts") == 1

    def test_apply_is_idempotent(self, store):
        """同一 delta 应用两次必须得到相同状态（ARCHITECTURE §3.3）。"""
        writer = DeltaWriter(store)
        first = writer.apply(self._delta())
        digest_after_first = store.knowledge_digest()
        second = writer.apply(self._delta())
        assert second.already_applied is True
        assert first.delta_id == second.delta_id
        assert store.knowledge_digest() == digest_after_first
        assert store.count("chunks") == 2
        # FTS 非外部内容表，重放时最易出现的缺陷就是索引行翻倍
        assert store.count("chunks_fts") == 2

    def test_delta_id_changes_with_content(self):
        base = KnowledgeDelta()
        base.extend("documents", [_document("a")])
        other = KnowledgeDelta()
        other.extend("documents", [_document("a"), _document("b")])
        assert base.delta_id != other.delta_id

    def test_delta_id_is_order_independent(self):
        first = KnowledgeDelta()
        first.extend("documents", [_document("a"), _document("b")])
        second = KnowledgeDelta()
        second.extend("documents", [_document("b"), _document("a")])
        assert first.delta_id == second.delta_id

    def test_unknown_section_is_rejected(self):
        with pytest.raises(ContractViolation):
            KnowledgeDelta().records("nonsense")

    def test_affected_scope_covers_upserts_and_tombstones(self):
        delta = KnowledgeDelta()
        delta.extend("documents", [_document("a")])
        delta.tombstones.append(
            Tombstone("z", "rev_z", "official/demo", "z.md", "abc", None, "deleted_upstream")
        )
        scope = delta.affected_scope
        assert set(scope.document_ids) == {"a", "z"}

    def test_malformed_delta_is_rejected_before_touching_the_store(self, store):
        """缺主键必须报出所在分区，而不是抛一个只有字段名的裸 KeyError。"""
        writer = DeltaWriter(store)
        writer.apply(self._delta())
        before = store.knowledge_digest()

        broken = KnowledgeDelta()
        broken.extend("documents", [_document("c")])
        broken.extend("chunks", [{"document_id": "c"}])  # 缺主键 chunk_id

        with pytest.raises(ContractViolation, match="chunks.*chunk_id"):
            writer.apply(broken)

        assert store.knowledge_digest() == before
        assert store.count("documents") == 2

    def test_failed_apply_rolls_back_without_masking_the_cause(self, store):
        """写到一半失败必须整体回滚，且抛出的仍是真正的失败原因。

        这里让切片违反 ``snapshot_url`` 的非空约束：此时 documents 已经写入，
        失败发生在存储层，正是需要回滚的场景。
        """
        writer = DeltaWriter(store)
        writer.apply(self._delta())
        before = store.knowledge_digest()

        broken = KnowledgeDelta()
        broken.extend("documents", [_document("c")])
        chunk = _chunk("c9", "c")
        del chunk["snapshot_url"]
        broken.extend("chunks", [chunk])

        with pytest.raises(sqlite3.IntegrityError):
            writer.apply(broken)

        assert store.knowledge_digest() == before
        assert store.count("documents") == 2, "失败的增量不得留下半应用的记录"

    def test_store_stays_usable_after_a_failed_apply(self, store):
        writer = DeltaWriter(store)
        broken = KnowledgeDelta()
        chunk = _chunk("c9", "x")
        del chunk["snapshot_url"]
        broken.extend("chunks", [chunk])
        with pytest.raises(sqlite3.IntegrityError):
            writer.apply(broken)
        writer.apply(self._delta())
        assert store.count("documents") == 2

    def test_rollback_without_active_transaction_is_a_noop(self, store):
        """无活动事务时回滚必须安静返回。

        执行 ``ROLLBACK`` 语句会在这种情况下抛
        "cannot rollback - no transaction is active"，
        把异常处理路径上真正的失败原因顶掉。
        """
        store.rollback()
        store.upsert("documents", [_document("a")])
        store.commit()
        assert store.count("documents") == 1


class TestThreadSafety:
    """HTTP 端点跑在线程池里，连接必须能跨线程使用。

    这是同一类缺陷第二次出现：P4 在检索后端踩过，P6 在写入侧又踩了一次。
    CLI 与批量管线都是单线程，永远暴露不了它，因此必须由这条用例守住。
    """

    def test_writes_from_another_thread_do_not_raise(self, store):
        import threading

        failures: list[BaseException] = []

        def _write(index: int) -> None:
            try:
                store.upsert(
                    "ai_drafts",
                    [{"draft_id": f"d{index}", "question": "q", "output": "o"}],
                )
            except BaseException as exc:  # noqa: BLE001 - 要看到真实异常
                failures.append(exc)

        threads = [threading.Thread(target=_write, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert failures == []
        assert store.count("ai_drafts") == 4

    def test_reads_from_another_thread_return_rows(self, store):
        import threading

        store.upsert("ai_drafts", [{"draft_id": "d1", "question": "q", "output": "o"}])
        captured: list[list[tuple]] = []
        thread = threading.Thread(
            target=lambda: captured.append(store.fetch("SELECT draft_id FROM ai_drafts"))
        )
        thread.start()
        thread.join()
        assert captured == [[("d1",)]]


class TestStorageBoundary:
    """写侧不得依赖任何后端专有成员。

    若 :class:`DeltaWriter` 直接写 SQL，换后端时就得连写入策略一起重写。
    这里用只暴露接口方法的代理跑一遍完整增量，越界会立刻表现为 AttributeError。
    """

    class _InterfaceOnly:
        _ALLOWED = frozenset(
            name for name in vars(KnowledgeStore) if not name.startswith("_")
        )

        def __init__(self, inner):
            object.__setattr__(self, "_inner", inner)

        def __getattr__(self, name):
            if name not in self._ALLOWED:
                raise AttributeError(f"DeltaWriter 触碰了接口之外的成员: {name}")
            return getattr(object.__getattribute__(self, "_inner"), name)

    def test_writer_only_uses_the_interface(self, store):
        delta = KnowledgeDelta()
        delta.extend("documents", [_document("a")])
        delta.extend("chunks", [_chunk("c1", "a")])
        delta.extend("symbols", [_symbol("s1")])
        delta.cluster_updates.append(
            {
                "cluster_id": "cl1",
                "kind": "exact_duplicate",
                "primary_document_id": "a",
                "member_count": 1,
                "normalized_hash": "hash_a",
            }
        )
        delta.cluster_members.append({"cluster_id": "cl1", "document_id": "a", "is_primary": True})
        delta.not_merged.append({"normalized_hash": "hash_a", "document_id": "a", "reason": "语言不同"})
        delta.tombstones.append(
            Tombstone("z", "rev_z", "official/demo", "z.md", "abc", None, "deleted_upstream")
        )

        DeltaWriter(self._InterfaceOnly(store)).apply(delta)
        assert store.count("documents") == 1
        assert store.count("chunks_fts") == 1
        assert store.count("dedup_members") == 1
        assert store.count("tombstones") == 1

    def test_interface_declares_every_storage_action(self):
        """接口必须覆盖全部存储动作，否则"换后端不改上层"只是空话。"""
        required = {
            "upsert", "delete", "count", "fetch", "knowledge_digest",
            "commit", "rollback", "transaction",
            "sync_chunk_index", "sync_symbol_index",
            "upsert_dedup_members", "record_not_merged",
            "apply_tombstones", "is_delta_applied", "mark_delta_applied",
            "close",
        }
        assert required <= set(KnowledgeStore.__abstractmethods__)


def test_transaction_rolls_back_all_statements_even_if_inner_code_commits(store):
    with pytest.raises(RuntimeError, match="boom"):
        with store.transaction():
            store.upsert("documents", [_document("tx-a")])
            store.commit()
            store.upsert("documents", [_document("tx-b")])
            raise RuntimeError("boom")
    assert store.fetch("SELECT document_id FROM documents WHERE document_id LIKE 'tx-%'") == []


def test_transaction_commits_as_one_unit(store):
    with store.transaction():
        store.upsert("documents", [_document("tx-a")])
        store.upsert("documents", [_document("tx-b")])
    assert store.fetch(
        "SELECT document_id FROM documents WHERE document_id LIKE 'tx-%' ORDER BY document_id"
    ) == [("tx-a",), ("tx-b",)]


class TestFieldOwnership:
    """记录未提及的列必须保持原值。

    治理字段（审校状态、许可批准、人工编辑时间）与摄取产出的内容字段同表，
    整行覆盖会让每次重新摄取悄悄抹掉人工维护的结果，且不产生任何报错。
    """

    def test_absent_columns_are_preserved(self, store):
        store.upsert("documents", [_document("a")])
        store.upsert("documents", [{"document_id": "a", "review_status": "approved"}])
        store.upsert("documents", [_document("a", title="改过标题")])

        row = store.fetch("SELECT review_status, title FROM documents WHERE document_id='a'")
        assert row[0][0] == "approved", "摄取侧不产出的字段不得被置空"
        assert row[0][1] == "改过标题"

    def test_explicit_null_still_clears(self, store):
        """显式写入 None 仍应清空——省略与置空是两件事。"""
        store.upsert("documents", [_document("a", title="有标题")])
        store.upsert("documents", [{"document_id": "a", "title": None}])
        row = store.fetch("SELECT title FROM documents WHERE document_id='a'")
        assert row[0][0] is None

    def test_mixed_field_sets_in_one_batch(self, store):
        """同一批次内字段集不同的记录必须各按自身字段写入。"""
        store.upsert("documents", [_document("a"), _document("b")])
        store.upsert(
            "documents",
            [
                {"document_id": "a", "review_status": "approved"},
                {"document_id": "b", "license_status": "cleared", "title": "B2"},
            ],
        )
        rows = dict(
            (row[0], row[1:])
            for row in store.fetch(
                "SELECT document_id, review_status, license_status, title FROM documents ORDER BY document_id"
            )
        )
        assert rows["a"] == ("approved", None, "a")
        assert rows["b"] == (None, "cleared", "B2")

    def test_counts_distinguish_insert_from_update(self, store):
        store.upsert("documents", [_document("a")])
        result = store.upsert("documents", [{"document_id": "a", "title": "A2"}, _document("b")])
        assert result.updated == 1
        assert result.inserted == 1
        assert store.count("documents") == 2

    def test_new_row_missing_required_column_is_rejected(self, store):
        """新建与更新在必填列上的要求本就不同。

        更新已有行时不必提供 ``snapshot_url``；但新建一行时缺了它，
        写进去的就是一条无法溯源的记录，必须当场失败而不是留到检索时才发现。
        """
        with pytest.raises(sqlite3.IntegrityError):
            store.upsert("documents", [{"document_id": "b", "title": "B"}])


class TestIndexReplayCost:
    """检索索引重放不得随规模平方增长。

    FTS5 里标识列是 ``UNINDEXED``，等值查询只能全表扫描。若逐行删除，
    在已填满的索引上重放一次全量增量需要数十亿次行访问，耗时以小时计。
    这里用一个足够大的批次确保退化会被测出来，而不是只在真实语料上才暴露。
    """

    def test_full_replay_stays_fast(self, store):
        writer = DeltaWriter(store)
        delta = KnowledgeDelta()
        delta.extend("documents", [_document("a")])
        delta.extend("chunks", [_chunk(f"c{i}", "a", f"正文 {i}") for i in range(4000)])
        writer.apply(delta)
        assert store.count("chunks_fts") == 4000

        started = time.perf_counter()
        writer.apply(delta)
        elapsed = time.perf_counter() - started

        assert store.count("chunks_fts") == 4000, "重放不得让索引行翻倍"
        assert elapsed < 20, f"索引重放耗时 {elapsed:.1f}s，疑似退化为逐行全表扫描"


class TestDedupPersistence:
    def test_cluster_keeps_its_grouping_key(self, store):
        """成簇依据必须落库：缺了它就无法解释这一簇为何成立。"""
        store.upsert(
            "dedup_clusters",
            [
                {
                    "cluster_id": "cl1",
                    "kind": "exact_duplicate",
                    "primary_document_id": "a",
                    "member_count": 2,
                    "normalized_hash": "hash_a",
                }
            ],
        )
        row = store.fetch("SELECT normalized_hash FROM dedup_clusters WHERE cluster_id='cl1'")
        assert row[0][0] == "hash_a"

    def test_cluster_fields_do_not_fall_into_unknown(self, store):
        result = store.upsert(
            "dedup_clusters",
            [
                {
                    "cluster_id": "cl2",
                    "kind": "exact_duplicate",
                    "primary_document_id": "a",
                    "member_count": 2,
                    "normalized_hash": "hash_a",
                }
            ],
        )
        assert result.unknown_fields == ()


class TestTombstones:
    def test_tombstone_removes_chunks_but_keeps_document(self, store):
        writer = DeltaWriter(store)
        seed = KnowledgeDelta()
        seed.extend("documents", [_document("a")])
        seed.extend("chunks", [_chunk("c1", "a")])
        writer.apply(seed)

        delta = KnowledgeDelta()
        delta.tombstones.append(
            Tombstone("a", "rev_a", "official/demo", "a.md", "abc123", None, "deleted_upstream")
        )
        result = writer.apply(delta)

        assert result.tombstoned == 1
        assert result.chunks_removed == 1
        assert store.count("chunks") == 0
        assert store.count("chunks_fts") == 0, "已删除正文不得继续出现在检索索引里"
        # 旧链接仍需可解析并提示已移除（ARCHITECTURE §4.7）
        row = store.fetch("SELECT lifecycle_state, snapshot_url FROM documents WHERE document_id='a'")
        assert row[0][0] == "tombstoned"
        assert row[0][1] == "/doc/a@rev_a"

    def test_tombstone_is_idempotent(self, store):
        writer = DeltaWriter(store)
        seed = KnowledgeDelta()
        seed.extend("documents", [_document("a")])
        seed.extend("chunks", [_chunk("c1", "a")])
        writer.apply(seed)

        delta = KnowledgeDelta()
        delta.tombstones.append(
            Tombstone("a", "rev_a", "official/demo", "a.md", "abc123", None, "deleted_upstream")
        )
        writer.apply(delta)
        digest = store.knowledge_digest()
        writer.apply(delta)
        assert store.knowledge_digest() == digest
        assert store.count("tombstones") == 1

    def test_rename_is_expressed_as_tombstone_plus_new_document(self, store):
        """路径变化必然产生新身份；重命名展开为删除加新增（ADR-006）。"""
        writer = DeltaWriter(store)
        seed = KnowledgeDelta()
        seed.extend("documents", [_document("old")])
        writer.apply(seed)

        delta = KnowledgeDelta()
        delta.extend("documents", [_document("new")])
        delta.tombstones.append(
            Tombstone(
                "old", "rev_old", "official/demo", "old.md", "abc", None,
                "renamed", superseded_by="new",
            )
        )
        writer.apply(delta)
        assert store.count("documents") == 2
        row = store.fetch("SELECT superseded_by FROM tombstones WHERE document_id='old'")
        assert row[0][0] == "new"


class TestFileArtifactRemoval:
    """按文件清除派生产物。

    增量更新时必须先清后写。文件内容一变，``content_hash`` 随之改变，
    ``chunk_id`` 也就变了——新切片是新主键，覆盖写碰不到旧切片。
    只依赖 upsert 会让上一版的切片永远留在库里并继续被检索命中。
    """

    def _seed(self, store):
        from arkts_wiki.identity import document_id

        doc_id = document_id("repo", "a.md")
        store.upsert("documents", [_document(doc_id, file_path="a.md", repo_path="repo")])
        store.upsert("chunks", [_chunk("old1", doc_id), _chunk("old2", doc_id)])
        store.sync_chunk_index([_chunk("old1", doc_id), _chunk("old2", doc_id)])
        store.upsert(
            "symbols",
            [_symbol("s1", repo_path="repo", file_path="a.md")],
        )
        store.upsert(
            "relations",
            [
                {
                    "relation_id": "r1",
                    "kind": "file_imports_local",
                    "source": "file:repo#a.md",
                    "target": "local_module:./b",
                    "confidence": 1.0,
                    "evidence": "import",
                }
            ],
        )
        return doc_id

    def test_removes_chunks_symbols_and_relations(self, store):
        self._seed(store)
        removed = store.remove_file_artifacts("repo", ["a.md"])
        assert removed["chunks"] == 2
        assert removed["symbols"] == 1
        assert removed["relations"] == 1
        assert store.count("chunks") == 0
        assert store.count("symbols") == 0
        assert store.count("relations") == 0

    def test_removes_from_search_index(self, store):
        """检索索引必须同步清除，否则删掉的内容仍能被搜到。"""
        self._seed(store)
        assert store.count("chunks_fts") == 2
        store.remove_file_artifacts("repo", ["a.md"])
        assert store.count("chunks_fts") == 0

    def test_document_row_is_kept(self, store):
        """文档行由墓碑处理，不在文件级清除的职责内。"""
        doc_id = self._seed(store)
        store.remove_file_artifacts("repo", ["a.md"])
        assert store.fetch("SELECT count(*) FROM documents WHERE document_id=?", (doc_id,))[0][0] == 1

    def test_other_files_are_untouched(self, store):
        from arkts_wiki.identity import document_id

        self._seed(store)
        other = document_id("repo", "b.md")
        store.upsert("documents", [_document(other, file_path="b.md", repo_path="repo")])
        store.upsert("chunks", [_chunk("keep", other)])

        store.remove_file_artifacts("repo", ["a.md"])
        assert store.count("chunks") == 1

    def test_empty_input_is_a_noop(self, store):
        self._seed(store)
        assert store.remove_file_artifacts("repo", []) == {
            "chunks": 0,
            "sections": 0,
            "symbols": 0,
            "relations": 0,
        }
        assert store.count("chunks") == 2


class TestKnowledgeDigest:
    def test_digest_is_stable_across_insertion_order(self, tmp_path):
        docs = [_document("a"), _document("b"), _document("c")]
        with SqliteKnowledgeStore(str(tmp_path / "one.db")) as first:
            first.upsert("documents", docs)
            digest_one = first.knowledge_digest()
        with SqliteKnowledgeStore(str(tmp_path / "two.db")) as second:
            second.upsert("documents", list(reversed(docs)))
            digest_two = second.knowledge_digest()
        assert digest_one == digest_two

    def test_digest_reflects_content_change(self, store):
        store.upsert("documents", [_document("a")])
        before = store.knowledge_digest()
        store.upsert("documents", [_document("a", normalized_hash="changed")])
        assert store.knowledge_digest() != before

    def test_digest_ignores_non_fact_columns(self, store):
        """摘要只覆盖事实；时间戳一类字段变化不应改变摘要（DAT-011）。"""
        store.upsert("documents", [_document("a", indexed_at="2026-01-01T00:00:00+08:00")])
        before = store.knowledge_digest()
        store.upsert("documents", [_document("a", indexed_at="2026-08-05T12:00:00+08:00")])
        assert store.knowledge_digest() == before
