"""不变式 I3：增量等价（ARCHITECTURE.md §9、§10 P3）。

**判据**：从旧提交的知识库出发应用一次增量，结果必须等于直接在新提交上全量重建。

这条判据很硬，因为它同时覆盖三件事：

* 增量**做够了**——变更文件的新内容都进了库；
* 增量**没多做**——未变更文件的行原封不动；
* 增量**清干净了**——删除文件的全部派生产物（含符号与关系）都已移除。

比较用 ``content_digest`` 而非 ``knowledge_digest``：后者含墓碑与
``superseded_by``，而全量重建只看得到一个提交，无从知道哪些文档曾经存在过。
把历史派生物纳入比较会让 I3 永远不可能成立，而它们的缺失并不说明增量有错。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.ingest.pipeline import IngestPipeline
from arkts_wiki.ingest.sources import GitMirrorSource
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.sync.changeset import ChangeSetBuilder

from tests.fixtures.git_fixture import build_git_fixture

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
REPO_PATH = "fixture/demo"


def _config_dir(root) -> str:
    directory = root / "config"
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
                "set_id": "i3",
                "git_sources": [
                    {"id": "demo", "repo_path": REPO_PATH, "authority_level": "A"}
                ],
                "file_sources": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="\n",
    )
    return str(directory)


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    root = tmp_path_factory.mktemp("i3")
    try:
        fixture = build_git_fixture(str(root))
    except (RuntimeError, FileNotFoundError) as exc:
        pytest.skip(f"无法构造 git 夹具: {exc}")

    mirror_root = root / "mirrors"
    target = mirror_root / "fixture" / "demo.git"
    target.parent.mkdir(parents=True)
    os.rename(fixture.mirror, target)

    configs = ConfigBundle(_config_dir(root))
    return configs, fixture, str(mirror_root), str(target), root


def _pipeline(configs, mirror_root, work_root) -> IngestPipeline:
    return IngestPipeline(
        configs,
        mirror_root=mirror_root,
        data_root=work_root,
        work_root=work_root,
        # 夹具只含 Markdown，无需 Node；显式指向不存在的目录避免隐式依赖
        parser_service_dir=os.path.join(work_root, "no-parser-service"),
    )


def _full_build(configs, mirror_root, work_root, commit, db_path):
    pipeline = _pipeline(configs, mirror_root, str(work_root))
    source = {"id": "demo", "repo_path": REPO_PATH, "ref": commit, "authority_level": "A"}
    result = pipeline.run(["demo"], db_path=db_path)
    return pipeline, source, result


@pytest.fixture(scope="module")
def digests(env):
    """构造三个库：旧提交全量、新提交全量、以及在旧库上做增量。"""
    configs, fixture, mirror_root, mirror, root = env

    base_work = root / "work_base"
    base_db = str(root / "base.db")
    base_pipeline = _pipeline(configs, mirror_root, str(base_work))
    base_source = {
        "id": "demo", "repo_path": REPO_PATH, "ref": fixture.base_commit, "authority_level": "A"
    }
    base_pipeline._configs.sources.data["git_sources"][0]["ref"] = fixture.base_commit
    base_result = base_pipeline.run(["demo"], db_path=base_db)
    assert base_result.ok, base_result.to_dict()

    full_work = root / "work_full"
    full_db = str(root / "full.db")
    full_pipeline = _pipeline(configs, mirror_root, str(full_work))
    full_pipeline._configs.sources.data["git_sources"][0]["ref"] = fixture.head_commit
    full_result = full_pipeline.run(["demo"], db_path=full_db)
    assert full_result.ok, full_result.to_dict()

    changeset = ChangeSetBuilder(mirror).build(
        {"id": "demo", "repo_path": REPO_PATH},
        fixture.head_commit,
        old_commit=fixture.base_commit,
    )

    incremental_source = {
        "id": "demo", "repo_path": REPO_PATH, "ref": fixture.head_commit, "authority_level": "A"
    }
    incremental = base_pipeline.run_incremental(
        incremental_source,
        GitMirrorSource(mirror, fixture.head_commit),
        changeset,
        base_db,
    )
    return base_db, full_db, changeset, incremental


class TestIncrementalEquivalence:
    def test_changeset_covers_every_kind(self, digests):
        """先确认夹具真的产生了各类变更，否则等价性验证是空的。"""
        _, _, changeset, _ = digests
        stats = changeset.stats()
        assert stats["added"] > 0 and stats["modified"] > 0 and stats["deleted"] > 0

    def test_incremental_only_parses_changed_files(self, digests):
        """增量的代价必须与变更量成正比，而不是与语料规模成正比。"""
        _, _, changeset, incremental = digests
        assert incremental.parsed_files == len(changeset.paths("A", "M"))
        assert incremental.removed_files == len(changeset.paths("D"))

    def test_content_digest_matches_full_rebuild(self, digests):
        """I3：增量结果必须等于同提交全量重建。"""
        base_db, full_db, _, _ = digests
        with SqliteKnowledgeStore(base_db, create=False) as incremental_store:
            with SqliteKnowledgeStore(full_db, create=False) as full_store:
                assert incremental_store.content_digest() == full_store.content_digest()

    def test_live_document_sets_match(self, digests):
        """逐条比对文档集合：摘要不等时先失败在这里，报错更直观。"""
        base_db, full_db, _, _ = digests
        query = (
            "SELECT document_id FROM documents "
            "WHERE lifecycle_state IS NOT 'tombstoned' ORDER BY document_id"
        )
        with SqliteKnowledgeStore(base_db, create=False) as incremental_store:
            with SqliteKnowledgeStore(full_db, create=False) as full_store:
                assert incremental_store.fetch(query) == full_store.fetch(query)

    def test_deleted_file_artifacts_are_gone(self, digests):
        """删除文件的切片必须彻底消失，而不是只把文档标记为墓碑。"""
        base_db, _, _, _ = digests
        with SqliteKnowledgeStore(base_db, create=False) as store:
            rows = store.fetch(
                "SELECT count(*) FROM chunks c JOIN documents d ON c.document_id = d.document_id "
                "WHERE d.lifecycle_state = 'tombstoned'"
            )
            assert rows[0][0] == 0

    def test_tombstone_keeps_old_link_resolvable(self, digests):
        """旧链接必须仍可解析并提示已移除（§4.7）。"""
        base_db, _, _, _ = digests
        with SqliteKnowledgeStore(base_db, create=False) as store:
            rows = store.fetch(
                "SELECT snapshot_url FROM documents WHERE lifecycle_state = 'tombstoned'"
            )
            assert rows
            assert all(row[0] for row in rows)

    def test_integrity_holds_after_incremental(self, digests):
        base_db, _, _, _ = digests
        with SqliteKnowledgeStore(base_db, create=False) as store:
            assert all(value == 0 for value in store.check_integrity().values())


class TestRenameHandling:
    def test_rename_produces_superseded_relation(self, digests):
        """重命名只产出低置信度线索，不改变文档身份（§4.7）。"""
        base_db, _, changeset, _ = digests
        if not changeset.rename_relations:
            pytest.skip("本次 git 未判定出重命名")
        with SqliteKnowledgeStore(base_db, create=False) as store:
            rows = store.fetch(
                "SELECT confidence FROM relations WHERE kind = 'superseded_by'"
            )
            assert rows
            assert all(0 < row[0] <= 1.0 for row in rows)

    def test_superseded_relations_excluded_from_content_digest(self, digests):
        """历史派生物不得影响内容摘要，否则 I3 无法成立。"""
        base_db, full_db, _, _ = digests
        with SqliteKnowledgeStore(base_db, create=False) as store:
            has_superseded = store.fetch(
                "SELECT count(*) FROM relations WHERE kind = 'superseded_by'"
            )[0][0]
        if not has_superseded:
            pytest.skip("本次未产生 superseded_by 关系")
        with SqliteKnowledgeStore(base_db, create=False) as incremental_store:
            with SqliteKnowledgeStore(full_db, create=False) as full_store:
                assert incremental_store.knowledge_digest() != full_store.knowledge_digest()
                assert incremental_store.content_digest() == full_store.content_digest()
