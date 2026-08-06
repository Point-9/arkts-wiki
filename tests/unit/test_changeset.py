"""变更集的分类与不变式验证（ARCHITECTURE.md §3.1、§4.7、ADR-007）。

重点在三件事：

1. 差异在**浅克隆**镜像上依然可用——语料仓库全部是浅克隆；
2. 重命名一律展开为 D+A，语义单独承载；
3. 跨目录重命名的置信度必须降级——相似度分不清"真移动"与"内容雷同"。
"""

from __future__ import annotations

import pytest

from arkts_wiki.errors import ContractViolation
from arkts_wiki.sync import gitmirror
from arkts_wiki.sync.changeset import (
    PREV_REF,
    ChangeSet,
    ChangeSetBuilder,
    FileChange,
    cross_directory_penalty,
)

from tests.fixtures.git_fixture import build_git_fixture

SOURCE = {"id": "fixture", "repo_path": "fixture/demo"}


@pytest.fixture(scope="module")
def fixture(tmp_path_factory):
    root = tmp_path_factory.mktemp("gitfx")
    try:
        return build_git_fixture(str(root))
    except (RuntimeError, FileNotFoundError) as exc:
        pytest.skip(f"无法构造 git 夹具: {exc}")


@pytest.fixture(scope="module")
def changeset(fixture):
    builder = ChangeSetBuilder(fixture.mirror)
    return builder.build(SOURCE, fixture.head_commit, rules_fingerprint="rules-1")


class TestShallowMirrorDiff:
    """浅克隆下差异必须可用（ADR-007）。"""

    def test_mirror_is_shallow(self, fixture):
        out = gitmirror.run(fixture.mirror, ["rev-parse", "--is-shallow-repository"]).strip()
        assert out == "true", "夹具应为浅克隆，否则验证的不是真实条件"

    def test_previous_commit_comes_from_pinned_ref(self, fixture):
        builder = ChangeSetBuilder(fixture.mirror)
        assert builder.previous_commit() == fixture.base_commit

    def test_missing_prev_ref_means_initial(self, fixture, tmp_path):
        """没有上次记录时必须判为首次，而不是报错或产出空差异。"""
        clone = str(tmp_path / "noprev.git")
        gitmirror.run(fixture.mirror, ["clone", "--quiet", "--bare", fixture.mirror, clone])
        gitmirror.run(clone, ["update-ref", "-d", PREV_REF])
        builder = ChangeSetBuilder(clone)
        assert builder.previous_commit() is None
        result = builder.build(SOURCE, fixture.head_commit)
        assert result.is_initial
        assert result.trigger == "initial"
        assert all(item.status == "A" for item in result.changes)
        assert result.warnings


class TestChangeClassification:
    def test_only_amd_statuses(self, changeset):
        assert {item.status for item in changeset.changes} <= {"A", "M", "D"}

    def test_added_file(self, changeset):
        assert "docs/added.md" in changeset.paths("A")

    def test_modified_file(self, changeset):
        assert "docs/modify.md" in changeset.paths("M")

    def test_deleted_file(self, changeset):
        assert "docs/delete.md" in changeset.paths("D")

    def test_unchanged_file_is_absent(self, changeset):
        """未变化的文件不得出现在变更集里，否则增量退化为全量。"""
        assert "docs/keep.md" not in changeset.paths()

    def test_no_duplicate_paths(self, changeset):
        paths = changeset.paths()
        assert len(paths) == len(set(paths))


class TestRenameExpansion:
    """重命名一律展开为 D+A（§4.7）。"""

    def test_pure_rename_becomes_delete_plus_add(self, changeset):
        assert "docs/rename-pure.md" in changeset.paths("D")
        assert "docs/renamed-pure.md" in changeset.paths("A")

    def test_rename_relation_is_recorded(self, changeset):
        pairs = {(item.source_path, item.target_path) for item in changeset.rename_relations}
        assert ("docs/rename-pure.md", "docs/renamed-pure.md") in pairs

    def test_pure_rename_has_high_similarity(self, changeset):
        relation = next(
            item for item in changeset.rename_relations
            if item.target_path == "docs/renamed-pure.md"
        )
        assert relation.similarity == 100
        assert relation.same_directory is True
        assert relation.confidence == pytest.approx(1.0)

    def test_cross_directory_confidence_is_discounted(self, changeset):
        """跨目录相似文件极可能是各自独立的文档，置信度必须降级。"""
        cross = [item for item in changeset.rename_relations if not item.same_directory]
        if not cross:
            pytest.skip("本次 git 未把跨目录相似文件判为重命名")
        for relation in cross:
            assert relation.confidence < relation.similarity / 100

    def test_relations_do_not_affect_changes(self, changeset):
        """重命名关系只承载语义，不得改变 changes 的内容。"""
        for relation in changeset.rename_relations:
            assert relation.target_path in changeset.paths("A")


class TestInvariants:
    def test_validate_rejects_duplicate_path(self):
        bad = ChangeSet(repo_path="r", source_id="s", new_commit="c", old_commit="b")
        bad.changes = [
            FileChange(status="A", path="a.md", new_blob="x"),
            FileChange(status="M", path="a.md", old_blob="x", new_blob="y"),
        ]
        with pytest.raises(ContractViolation, match="出现多次"):
            bad.validate()

    def test_validate_rejects_missing_blob(self):
        bad = ChangeSet(repo_path="r", source_id="s", new_commit="c", old_commit="b")
        bad.changes = [FileChange(status="A", path="a.md")]
        with pytest.raises(ContractViolation, match="new_blob"):
            bad.validate()

    def test_validate_rejects_rename_status(self):
        bad = ChangeSet(repo_path="r", source_id="s", new_commit="c", old_commit="b")
        bad.changes = [FileChange(status="R", path="a.md", new_blob="x")]  # type: ignore[arg-type]
        with pytest.raises(ContractViolation, match="A/M/D"):
            bad.validate()

    def test_same_commit_yields_no_changes(self, fixture):
        """commit 未变时必须是空变更集，供上层做无变化短路。"""
        builder = ChangeSetBuilder(fixture.mirror)
        result = builder.build(
            SOURCE, fixture.base_commit, old_commit=fixture.base_commit
        )
        assert result.unchanged
        assert result.stats()["total"] == 0


class TestCrossDirectoryPenalty:
    def test_same_directory_keeps_full_confidence(self):
        same, factor = cross_directory_penalty("docs/a.md", "docs/b.md")
        assert same is True and factor == 1.0

    def test_cross_directory_is_discounted(self):
        same, factor = cross_directory_penalty("docs/a.md", "notes/a.md")
        assert same is False and factor < 1.0

    def test_root_level_files_count_as_same_directory(self):
        same, _ = cross_directory_penalty("a.md", "b.md")
        assert same is True
