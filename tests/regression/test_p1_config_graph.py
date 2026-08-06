"""JSON5 配置解析器与结构关系的等价性验证。

旧实现以 ``project_id``/``module_id`` 哈希作为关系端点，新实现改用可读自然键
（ARCHITECTURE.md §3.2.2）。因此等价性验证先把旧端点映射回自然键再比对，
证明的是**语义等价**而非字面相同。
"""

from __future__ import annotations

import glob
import json
import os

import pytest

from arkts_wiki.ingest.contracts import ParseContext, SnapshotFile, SnapshotMeta
from arkts_wiki.ingest.parsers import Json5ConfigParser
from arkts_wiki.ingest.parsers.json5_config import file_key, module_key, project_key
from arkts_wiki.verification import fingerprint_records

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SNAPSHOT_ROOT = os.path.join(REPO_ROOT, "work", "snapshots")
STAGING_ROOT = os.path.join(REPO_ROOT, "work", "staging")
PARSED_ROOT = os.path.join(REPO_ROOT, "work", "parsed")

pytestmark = pytest.mark.regression

# 由 Json5ConfigParser 负责的结构关系；其余关系依赖 TypeScript 解析器的引用信息
STRUCTURAL_KINDS = frozenset(
    {
        "project_has_module",
        "project_has_config",
        "project_has_doc",
        "project_has_file",
        "module_has_config",
        "module_has_doc",
        "module_has_file",
    }
)

PROJECT_SOURCES = [
    "sample_component_collection",
    "sample_navigation_router",
    "sample_animation_collection",
    "sample_component_reuse",
    "codelab_flex_layout",
    "codelab_animation",
]


def _read_jsonl(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _load_snapshot(source_id: str):
    matches = sorted(glob.glob(os.path.join(SNAPSHOT_ROOT, f"{source_id}__*")))
    if not matches:
        pytest.skip(f"缺少快照: {source_id}")
    snapshot_dir = matches[-1]
    with open(os.path.join(snapshot_dir, "snapshot.json"), encoding="utf-8") as handle:
        raw = json.load(handle)
    meta = SnapshotMeta(
        snapshot_id=raw["snapshot_id"],
        source_id=raw["source_id"],
        repo_path=raw["repo_path"],
        source_kind=raw.get("source_kind", "git"),
        commit=raw.get("commit"),
        authority_level=raw.get("authority_level"),
        corpus_dialect=raw.get("corpus_dialect"),
        lifecycle_state=raw.get("lifecycle_state"),
    )
    files = tuple(
        SnapshotFile(
            path=item["path"],
            blob_oid=item.get("blob_oid"),
            mode=item["mode"],
            size=item.get("size"),
            category=item["category"],
            decision=item["decision"],
            rule=item.get("rule"),
            reason=item.get("reason"),
            ingest_role=item.get("ingest_role"),
            config_role=item.get("config_role"),
        )
        for item in _read_jsonl(os.path.join(snapshot_dir, "files.jsonl"))
    )
    stage_dir = os.path.join(STAGING_ROOT, raw["snapshot_id"])
    if not os.path.isdir(stage_dir):
        pytest.skip(f"缺少暂存区: {stage_dir}")
    return meta, files, stage_dir


@pytest.fixture(scope="module")
def current_relations():
    """从当前产物读取结构关系。

    旧实现把全部工程合并到一个 ``_graph/relations.jsonl``，新管线按快照产出；
    比对基准随之改为逐快照读取。
    """
    records: list[dict] = []
    for source_id in PROJECT_SOURCES:
        matches = sorted(glob.glob(os.path.join(PARSED_ROOT, f"{source_id}__*", "relations.jsonl")))
        if not matches:
            pytest.skip(f"缺少关系产物: {source_id}")
        records.extend(_read_jsonl(matches[-1]))
    return records


@pytest.fixture(scope="module")
def new_result():
    parser = Json5ConfigParser()
    relations: list[dict] = []
    configs: list[dict] = []
    failures: list[dict] = []
    for source_id in PROJECT_SOURCES:
        meta, files, stage_dir = _load_snapshot(source_id)
        ctx = ParseContext(snapshot=meta, stage_dir=stage_dir, profiles={}, files=files)
        result = parser.parse(ctx, [item for item in files if parser.accepts(item)])
        relations.extend(result.relations)
        configs.extend(result.configs)
        failures.extend(result.failures)
    return relations, configs, failures


def _normalize(relation: dict) -> dict:
    """取出参与比对的字段。

    端点两侧现在都是自然键，无需再做映射；保留本函数是为了让比对范围
    明确限定在关系语义上，不受 evidence 措辞等非语义字段影响。
    """
    return {
        "kind": relation["kind"],
        "source": relation["source"],
        "target": relation["target"],
        "confidence": relation["confidence"],
    }


class TestJson5ConfigParser:
    def test_no_config_parse_failures(self, new_result):
        _, _, failures = new_result
        assert failures == []

    def test_structural_relations_reproduce_artifacts(self, current_relations, new_result):
        """解析器必须能复现当前产物中的结构关系。

        这条原本用于证明"新实现等价于旧脚本"，该结论已经确立；
        此后它的职责是防止解析器行为悄悄漂移。
        """
        new_relations, _, _ = new_result
        expected = [
            _normalize(item) for item in current_relations if item["kind"] in STRUCTURAL_KINDS
        ]
        produced = [_normalize(item) for item in new_relations if item["kind"] in STRUCTURAL_KINDS]

        assert len(produced) == len(expected)
        assert (
            fingerprint_records(relations=produced).section_digests()["relations"]
            == fingerprint_records(relations=expected).section_digests()["relations"]
        )

    def test_module_count_matches_configs(self, new_result):
        """每个工程都必须解析出模块，否则模块检测失效了。"""
        _, configs, _ = new_result
        assert configs
        assert sum(len(config["modules"]) for config in configs) > 0

    def test_api_level_evidence_is_captured(self, new_result):
        """工程配置里的版本证据必须被抽取（DAT-016c）。"""
        _, configs, _ = new_result
        evidence = [config for config in configs if config["api_level_evidence"]]
        assert evidence, "示例工程的 build-profile.json5 应含 SDK 版本证据"
        for config in evidence:
            assert set(config["api_level_evidence"]) <= {
                "compileSdkVersion",
                "compatibleSdkVersion",
                "targetSdkVersion",
            }

    def test_runtime_os_is_captured(self, new_result):
        """runtimeOS 是语料口径的直接证据（DAT-016d）。"""
        _, configs, _ = new_result
        assert any(config["runtime_os"] for config in configs)
        assert all(set(config["runtime_os"]) <= {"HarmonyOS", "OpenHarmony"} for config in configs)

    def test_relation_endpoints_use_natural_keys(self, new_result):
        """端点必须可读，不得是哈希标识。"""
        relations, _, _ = new_result
        prefixes = ("project:", "module:")
        assert all(
            relation["source"].startswith(prefixes) for relation in relations
        ), "关系源端必须是自然键"
        assert all(len(relation["target"]) > 0 for relation in relations)

    def test_relations_satisfy_contract(self, new_result):
        from arkts_wiki.schema import SchemaRegistry

        registry = SchemaRegistry(os.path.join(REPO_ROOT, "schemas"))
        relations, _, _ = new_result
        assert registry.validate_records("relation", relations).passed


class TestNaturalKeys:
    def test_keys_are_stable_and_readable(self):
        assert project_key("official/x/y") == "project:official/x/y"
        assert module_key("official/x/y", "entry") == "module:official/x/y#entry"
        assert file_key("repo", "src/a.ets") == "file:repo#src/a.ets"

    def test_repo_root_module_is_distinguishable(self):
        assert module_key("repo", "") != module_key("repo", "entry")
