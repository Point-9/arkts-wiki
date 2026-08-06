"""P3 验收：AC-GIT-02 / AC-GIT-03 / AC-GIT-13（SRS §12）。

三条标准各自守住增量链路的一个侧面：

* **AC-GIT-02**：差异分类符合冻结夹具，重命名按删除加新增处理并留有记录；
* **AC-GIT-03**：提交与规则均未变化时不重解析；仅规则变化时重建并记录触发原因；
* **AC-GIT-13**：变更文件的切片同步刷新，**无关文件保持不变**。

最后一条最容易被忽略。"多做了"不会报错，只会让增量退化成全量、
并且悄悄改写本不该动的行——本文件用逐行比对而非计数来验证。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.identity import document_id
from arkts_wiki.ingest.pipeline import IngestPipeline
from arkts_wiki.ingest.sources import GitMirrorSource
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.sync.changeset import ChangeSetBuilder
from arkts_wiki.sync.orchestrator import SyncOrchestrator

from tests.fixtures.git_fixture import build_git_fixture

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
REPO_PATH = "fixture/demo"
UNRELATED = "docs/keep.md"
MODIFIED = "docs/modify.md"
DELETED = "docs/delete.md"
ADDED = "docs/added.md"


def _config_dir(root, ref: str) -> str:
    directory = root / f"config_{ref[:8]}"
    directory.mkdir()
    for name in ("ingest_rules.json", "chunking.json", "retrieval.json"):
        source = os.path.join(REPO_ROOT, "config", name)
        (directory / name).write_text(
            open(source, encoding="utf-8").read(), encoding="utf-8", newline="\n"
        )
    (directory / "m0_sources.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "set_id": "acceptance",
                "git_sources": [
                    {"id": "demo", "repo_path": REPO_PATH, "ref": ref, "authority_level": "A"}
                ],
                "file_sources": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="\n",
    )
    return str(directory)


def _pipeline(configs, mirror_root, work_root) -> IngestPipeline:
    return IngestPipeline(
        configs,
        mirror_root=mirror_root,
        data_root=work_root,
        work_root=work_root,
        parser_service_dir=os.path.join(work_root, "no-parser-service"),
    )


def _document_rows(store, doc_id: str):
    return store.fetch(
        "SELECT document_id, normalized_hash, chunk_count, snapshot_url FROM documents "
        "WHERE document_id = ?",
        (doc_id,),
    )


def _chunk_rows(store, doc_id: str):
    return store.fetch(
        "SELECT chunk_id, content_hash, chars, line_start, line_end FROM chunks "
        "WHERE document_id = ? ORDER BY chunk_id",
        (doc_id,),
    )


@pytest.fixture(scope="module")
def applied(tmp_path_factory):
    """建旧提交知识库，记录变更前状态，再应用一次增量。"""
    root = tmp_path_factory.mktemp("acgit")
    try:
        fixture = build_git_fixture(str(root))
    except (RuntimeError, FileNotFoundError) as exc:
        pytest.skip(f"无法构造 git 夹具: {exc}")

    mirror_root = root / "mirrors"
    target = mirror_root / "fixture" / "demo.git"
    target.parent.mkdir(parents=True)
    os.rename(fixture.mirror, target)

    db_path = str(root / "knowledge.db")
    work = root / "work"
    configs = ConfigBundle(_config_dir(root, fixture.base_commit))
    pipeline = _pipeline(configs, str(mirror_root), str(work))
    base = pipeline.run(["demo"], db_path=db_path)
    assert base.ok, base.to_dict()

    with SqliteKnowledgeStore(db_path, create=False) as store:
        before = {
            "unrelated_doc": _document_rows(store, document_id(REPO_PATH, UNRELATED)),
            "unrelated_chunks": _chunk_rows(store, document_id(REPO_PATH, UNRELATED)),
            "modified_chunks": _chunk_rows(store, document_id(REPO_PATH, MODIFIED)),
        }

    changeset = ChangeSetBuilder(str(target)).build(
        {"id": "demo", "repo_path": REPO_PATH},
        fixture.head_commit,
        old_commit=fixture.base_commit,
    )
    incremental = pipeline.run_incremental(
        {"id": "demo", "repo_path": REPO_PATH, "ref": fixture.head_commit, "authority_level": "A"},
        GitMirrorSource(str(target), fixture.head_commit),
        changeset,
        db_path,
    )

    with SqliteKnowledgeStore(db_path, create=False) as store:
        after = {
            "unrelated_doc": _document_rows(store, document_id(REPO_PATH, UNRELATED)),
            "unrelated_chunks": _chunk_rows(store, document_id(REPO_PATH, UNRELATED)),
            "modified_chunks": _chunk_rows(store, document_id(REPO_PATH, MODIFIED)),
        }

    return {
        "root": root,
        "mirror_root": str(mirror_root),
        "mirror": str(target),
        "db_path": db_path,
        "fixture": fixture,
        "changeset": changeset,
        "incremental": incremental,
        "before": before,
        "after": after,
    }


class TestAcGit02:
    """差异分类符合冻结夹具，重命名按删除加新增处理并留有记录。"""

    def test_all_change_kinds_present(self, applied):
        stats = applied["changeset"].stats()
        assert stats["added"] > 0
        assert stats["modified"] > 0
        assert stats["deleted"] > 0

    def test_expected_paths_are_classified(self, applied):
        changeset = applied["changeset"]
        assert ADDED in changeset.paths("A")
        assert MODIFIED in changeset.paths("M")
        assert DELETED in changeset.paths("D")
        assert UNRELATED not in changeset.paths()

    def test_rename_is_expanded_with_record(self, applied):
        """重命名展开为删除加新增，语义单独留痕。"""
        changeset = applied["changeset"]
        assert "docs/rename-pure.md" in changeset.paths("D")
        assert "docs/renamed-pure.md" in changeset.paths("A")
        recorded = {
            (item.source_path, item.target_path) for item in changeset.rename_relations
        }
        assert ("docs/rename-pure.md", "docs/renamed-pure.md") in recorded

    def test_no_rename_status_leaks_through(self, applied):
        assert {item.status for item in applied["changeset"].changes} <= {"A", "M", "D"}


class TestAcGit03:
    """提交与规则均未变化时不重解析；仅规则变化时重建并记录触发原因。"""

    def _orchestrator(self, applied, fingerprint: str, suffix: str):
        return SyncOrchestrator(
            applied["mirror_root"],
            lock_root=str(applied["root"] / f"locks_{suffix}"),
            state_root=str(applied["root"] / "sync_state"),
            rules_fingerprint=fingerprint,
        )

    def test_unchanged_input_is_skipped(self, applied):
        source = {"id": "demo", "repo_path": REPO_PATH, "ref": applied["fixture"].head_commit}
        orchestrator = self._orchestrator(applied, "rules-1", "a")
        assert orchestrator.run(source, lambda plan: []).status == "processed"
        second = orchestrator.run(source, lambda plan: [])
        assert second.status == "skipped_unchanged"

    def test_rules_change_triggers_rebuild_with_reason(self, applied):
        """触发原因必须可读，否则无法解释"为何这次重建了"。"""
        source = {"id": "demo", "repo_path": REPO_PATH, "ref": applied["fixture"].head_commit}
        self._orchestrator(applied, "rules-1", "b").run(source, lambda plan: [])
        plan = self._orchestrator(applied, "rules-9", "c").plan(source)
        assert plan.should_ingest is True
        assert "规则指纹变化" in plan.reason
        assert "rules-9" in plan.reason

    def test_only_changed_files_are_reparsed(self, applied):
        """仅重建受影响范围：解析量必须等于变更量。"""
        incremental = applied["incremental"]
        changeset = applied["changeset"]
        assert incremental.parsed_files == len(changeset.paths("A", "M"))


class TestAcGit13:
    """变更文件的切片同步刷新，无关文件保持不变。"""

    def test_modified_file_chunks_are_refreshed(self, applied):
        before = applied["before"]["modified_chunks"]
        after = applied["after"]["modified_chunks"]
        assert before and after
        assert before != after, "被修改文件的切片必须刷新"

    def test_no_stale_chunks_remain_for_modified_file(self, applied):
        """旧切片必须消失，而不是与新切片并存。

        内容变化会改变 chunk_id，只做覆盖写碰不到旧行，
        结果是同一文档同时存在新旧两版正文。
        """
        before_ids = {row[0] for row in applied["before"]["modified_chunks"]}
        after_ids = {row[0] for row in applied["after"]["modified_chunks"]}
        dropped = before_ids - after_ids
        if not dropped:
            pytest.skip("本次修改未改变任何切片标识")
        with SqliteKnowledgeStore(applied["db_path"], create=False) as store:
            surviving = [
                row[0]
                for row in store.fetch("SELECT chunk_id FROM chunks")
                if row[0] in dropped
            ]
        assert surviving == [], f"上一版切片残留: {surviving[:5]}"

    def test_unrelated_document_row_is_untouched(self, applied):
        assert applied["after"]["unrelated_doc"] == applied["before"]["unrelated_doc"]

    def test_unrelated_chunks_are_untouched(self, applied):
        """逐行比对而非计数：行数相同但内容被改写同样是缺陷。"""
        assert applied["after"]["unrelated_chunks"] == applied["before"]["unrelated_chunks"]

    def test_deleted_document_leaves_no_content(self, applied):
        with SqliteKnowledgeStore(applied["db_path"], create=False) as store:
            doc_id = document_id(REPO_PATH, DELETED)
            assert store.fetch(
                "SELECT count(*) FROM chunks WHERE document_id=?", (doc_id,)
            )[0][0] == 0
            assert store.fetch(
                "SELECT lifecycle_state FROM documents WHERE document_id=?", (doc_id,)
            )[0][0] == "tombstoned"

    def test_added_document_is_searchable(self, applied):
        with SqliteKnowledgeStore(applied["db_path"], create=False) as store:
            doc_id = document_id(REPO_PATH, ADDED)
            assert store.fetch(
                "SELECT count(*) FROM chunks WHERE document_id=?", (doc_id,)
            )[0][0] > 0
            indexed = store.fetch(
                "SELECT count(*) FROM chunks_fts f JOIN chunks c ON f.chunk_id = c.chunk_id "
                "WHERE c.document_id = ?",
                (doc_id,),
            )
            assert indexed[0][0] > 0, "新增内容必须进入检索索引"
