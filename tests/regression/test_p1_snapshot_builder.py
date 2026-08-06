"""SnapshotBuilder 与落盘快照的一致性验证。

git 与文件两类来源合并为同一条路径后，产出的 ``files.jsonl`` 必须与
``work/snapshots/`` 下的落盘产物逐条一致：判定、原因、内容标识、附加字段全部相同（DAT-011）。

合并同时修正了文件来源路径的两处遗漏（未应用文档级排除、未补齐
``arkts_language_version``/``config_role``）。这些修正对当前语料**不改变输出**，
测试对此显式断言——否则"修正"就成了未经验证的行为变更。

本文件是**自指校验**：比对当前实现与当前产物。
与重构前实现的一次性对照已完成并关闭，见 ARCHITECTURE.md §9.3。
"""

from __future__ import annotations

import glob
import json
import os

import pytest

from arkts_wiki.ingest.snapshot import SnapshotBuilder
from arkts_wiki.ingest.sources import FileTreeSource, GitMirrorSource, SourceUnavailable

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SNAPSHOT_ROOT = os.path.join(REPO_ROOT, "work", "snapshots")
MIRROR_ROOT = os.path.join(REPO_ROOT, "sync", "mirrors")
DATA_ROOT = os.path.join(REPO_ROOT, "data")
RULES_PATH = os.path.join(REPO_ROOT, "sync", "rules", "exclusions.jsonl")

pytestmark = pytest.mark.regression

GIT_SOURCE_IDS = ["openharmony_interface_sdk_js", "openharmony_docs"]
FILE_SOURCE_ID = "arkts_specification_pdf"


def _read_jsonl(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _load_sources() -> tuple[dict, dict]:
    with open(os.path.join(REPO_ROOT, "config", "m0_sources.json"), encoding="utf-8") as handle:
        config = json.load(handle)
    git = {item["id"]: item for item in config["git_sources"]}
    files = {item["id"]: item for item in config["file_sources"]}
    return git, files


def _load_rules() -> dict:
    with open(os.path.join(REPO_ROOT, "config", "ingest_rules.json"), encoding="utf-8") as handle:
        return json.load(handle)


def _load_exclusions() -> tuple[set[str], dict[str, dict[str, dict]]]:
    repo_level: set[str] = set()
    doc_level: dict[str, dict[str, dict]] = {}
    if not os.path.exists(RULES_PATH):
        return repo_level, doc_level
    for record in _read_jsonl(RULES_PATH):
        if record.get("status") != "active":
            continue
        if record["scope"] == "repository":
            repo_level.add(record["repo_path"])
        elif record["scope"] == "document" and record.get("repo_path"):
            doc_level.setdefault(record["repo_path"], {})[record["relative_path"]] = {
                "rule": record["rule"],
                "reason": record.get("reason"),
                "exclusion_id": record["exclusion_id"],
            }
    return repo_level, doc_level


def _stored_snapshot(source_id: str) -> tuple[list[dict], dict]:
    matches = sorted(glob.glob(os.path.join(SNAPSHOT_ROOT, f"{source_id}__*")))
    if not matches:
        pytest.skip(f"缺少落盘快照: {source_id}")
    directory = matches[-1]
    with open(os.path.join(directory, "snapshot.json"), encoding="utf-8") as handle:
        meta = json.load(handle)
    return _read_jsonl(os.path.join(directory, "files.jsonl")), meta


def _drop_nulls(record: dict) -> dict:
    """去掉取值为空的可选字段。

    历史背景（解释当前约定的来历）：合并前 git 与文件两条路径在这件事上不一致——
    git 路径对入库项无条件写出 ``arkts_language_version``（Markdown 下为 null），
    文件路径则根本不写。合并后统一为“空值则省略”；读取方一律用 ``get`` 取值，语义不变。
    """
    return {key: value for key, value in record.items() if value is not None}


def _build(source: dict, reader, tmp_path, exclusions):
    builder = SnapshotBuilder(
        _load_rules(),
        snapshot_root=str(tmp_path / "snapshots"),
        stage_root=str(tmp_path / "staging"),
        materialize=False,
    )
    return builder.build(source, reader, exclusions)


@pytest.fixture(scope="module", params=GIT_SOURCE_IDS)
def git_case(request, tmp_path_factory):
    source_id = request.param
    git_sources, _ = _load_sources()
    source = git_sources[source_id]
    mirror = os.path.join(MIRROR_ROOT, source["repo_path"].replace("/", os.sep) + ".git")
    try:
        reader = GitMirrorSource(mirror, source.get("ref", "HEAD"))
    except SourceUnavailable as exc:
        pytest.skip(str(exc))
    _, doc_exclusions = _load_exclusions()
    result = _build(
        source,
        reader,
        tmp_path_factory.mktemp(f"git_{source_id}"),
        doc_exclusions.get(source["repo_path"], {}),
    )
    stored_files, stored_meta = _stored_snapshot(source_id)
    return result, stored_files, stored_meta


@pytest.fixture(scope="module")
def file_case(tmp_path_factory):
    _, file_sources = _load_sources()
    source = file_sources[FILE_SOURCE_ID]
    root = os.path.join(DATA_ROOT, source["root_path"].replace("/", os.sep))
    try:
        reader = FileTreeSource(root)
    except SourceUnavailable as exc:
        pytest.skip(str(exc))
    result = _build(source, reader, tmp_path_factory.mktemp("file"), {})
    stored_files, stored_meta = _stored_snapshot(FILE_SOURCE_ID)
    return result, stored_files, stored_meta


class TestGitSourceEquivalence:
    def test_snapshot_id_matches(self, git_case):
        result, _, stored_meta = git_case
        assert result.snapshot_id == stored_meta["snapshot_id"]

    def test_file_records_match_exactly(self, git_case):
        result, stored_files, _ = git_case
        produced = [_drop_nulls(item.to_dict()) for item in result.files]
        assert len(produced) == len(stored_files)
        assert produced == [_drop_nulls(item) for item in stored_files]

    def test_only_difference_is_omitted_null_fields(self, git_case):
        """逐字段严格核对：字段值与字段集合均需与落盘产物一致。

        唯一允许的差异是“产物写了显式 null、实时输出省略该键”。
        不允许新增字段，否则结构变更会在无人审阅的情况下溢出到下游。
        """
        result, stored_files, _ = git_case
        for produced, stored in zip(result.files, stored_files):
            new_record = produced.to_dict()
            for key, value in stored.items():
                assert new_record.get(key) == value, f"{produced.path}.{key}"
            extra = set(new_record) - set(stored)
            assert not extra, f"{produced.path} 多出字段 {extra}"

    def test_counts_match(self, git_case):
        result, _, stored_meta = git_case
        for key in ("included", "excluded", "deferred", "tree_entries", "included_bytes"):
            assert result.counts[key] == stored_meta["counts"][key], key
        assert result.counts["included_by_category"] == stored_meta["counts"]["included_by_category"]
        assert result.counts["excluded_reasons"] == stored_meta["counts"]["excluded_reasons"]

    def test_manifest_digest_matches(self, git_case):
        result, _, stored_meta = git_case
        assert result.included_manifest_digest == stored_meta["included_manifest_digest"]

    def test_meta_carries_commit(self, git_case):
        result, _, stored_meta = git_case
        assert result.meta.commit == stored_meta["commit"]
        assert result.meta.source_kind == "git"

    def test_document_exclusions_are_applied(self, git_case):
        """已入库排除规则必须带 exclusion_id 落到记录上，保证可追溯（MIG-005）。"""
        result, stored_files, _ = git_case
        produced = [item for item in result.files if item.exclusion_id]
        expected = [item for item in stored_files if item.get("exclusion_id")]
        assert len(produced) == len(expected)
        assert [item.exclusion_id for item in produced] == [item["exclusion_id"] for item in expected]


class TestFileSourceEquivalence:
    def test_snapshot_id_matches(self, file_case):
        result, _, stored_meta = file_case
        assert result.snapshot_id == stored_meta["snapshot_id"]

    def test_file_records_match_exactly(self, file_case):
        """合并路径后文件来源多走了文档级排除与字段补齐，输出仍须逐条不变。"""
        result, stored_files, _ = file_case
        produced = [_drop_nulls(item.to_dict()) for item in result.files]
        assert produced == [_drop_nulls(item) for item in stored_files]

    def test_manifest_digest_matches(self, file_case):
        result, _, stored_meta = file_case
        assert result.included_manifest_digest == stored_meta["included_manifest_digest"]

    def test_meta_uses_content_digest(self, file_case):
        result, _, _ = file_case
        assert result.meta.commit is None
        assert result.meta.content_digest == result.included_manifest_digest
        assert result.meta.content_key == result.included_manifest_digest


class TestDeterminism:
    def test_repeated_build_is_identical(self, tmp_path):
        """同来源同规则重复构建必须完全一致（DAT-011）。"""
        _, file_sources = _load_sources()
        source = file_sources[FILE_SOURCE_ID]
        root = os.path.join(DATA_ROOT, source["root_path"].replace("/", os.sep))
        try:
            reader = FileTreeSource(root)
        except SourceUnavailable as exc:
            pytest.skip(str(exc))
        first = _build(source, reader, tmp_path / "a", {})
        second = _build(source, FileTreeSource(root), tmp_path / "b", {})
        assert first.snapshot_id == second.snapshot_id
        assert first.included_manifest_digest == second.included_manifest_digest
        assert [item.to_dict() for item in first.files] == [item.to_dict() for item in second.files]

    def test_manifest_digest_ignores_excluded_entries(self, tmp_path):
        """排除规则的调整不应改变"内容是否变化"的判断。"""
        _, file_sources = _load_sources()
        source = dict(file_sources[FILE_SOURCE_ID])
        root = os.path.join(DATA_ROOT, source["root_path"].replace("/", os.sep))
        try:
            reader = FileTreeSource(root)
        except SourceUnavailable as exc:
            pytest.skip(str(exc))
        base = _build(source, reader, tmp_path / "base", {})

        rules = _load_rules()
        widened = dict(rules)
        widened["deny_path_globs"] = [*rules["deny_path_globs"], "**/*.nonexistent"]
        builder = SnapshotBuilder(
            widened,
            snapshot_root=str(tmp_path / "s2"),
            stage_root=str(tmp_path / "g2"),
            materialize=False,
        )
        widened_result = builder.build(source, FileTreeSource(root), {})
        assert widened_result.included_manifest_digest == base.included_manifest_digest


class TestMaterialization:
    def test_materializes_only_included_files(self, tmp_path):
        _, file_sources = _load_sources()
        source = file_sources[FILE_SOURCE_ID]
        root = os.path.join(DATA_ROOT, source["root_path"].replace("/", os.sep))
        try:
            reader = FileTreeSource(root)
        except SourceUnavailable as exc:
            pytest.skip(str(exc))
        builder = SnapshotBuilder(
            _load_rules(),
            snapshot_root=str(tmp_path / "snapshots"),
            stage_root=str(tmp_path / "staging"),
            materialize=True,
        )
        result = builder.build(source, reader, {})
        assert result.failures == ()
        assert result.materialized == result.counts["included"]
        staged = {
            os.path.relpath(os.path.join(base, name), result.stage_dir).replace(os.sep, "/")
            for base, _, names in os.walk(result.stage_dir)
            for name in names
        }
        assert staged == {item.path for item in result.files if item.included}

    def test_unsafe_paths_are_recorded_not_written(self, tmp_path):
        """路径穿越必须被拒绝并记录，而不是静默跳过或写到暂存区之外。"""
        from arkts_wiki.ingest.snapshot import _safe_write

        stage = tmp_path / "stage"
        stage.mkdir()
        with pytest.raises(ValueError):
            _safe_write(str(stage), "../escape.txt", b"x")
        assert not (tmp_path / "escape.txt").exists()
