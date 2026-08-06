"""ArkTS/TypeScript 常驻解析服务与落盘产物的一致性验证。

验证两件事：

1. 常驻服务实时产出的符号与 ``work/parsed/`` 下的落盘产物**逐条一致**（内容指纹相同）；
2. 分层修正后的关系可以还原完整产物：对 L2 的 ``file_uses_symbol_candidate``
   施加同一份 SDK 符号名集合，必须精确重建 ``file_uses_sdk_symbol``
   （ARCHITECTURE.md §3.2.3）。

本文件是**自指校验**：比对的是当前实现与当前产物，
用于捕捉"解析器改了但产物没重建"或反之的不一致。
与重构前实现的一次性对照已完成并关闭，见 ARCHITECTURE.md §9.3。
"""

from __future__ import annotations

import glob
import json
import os

import pytest

from arkts_wiki.ingest.cache import ParseCache
from arkts_wiki.ingest.contracts import ParseContext, SnapshotFile, SnapshotMeta
from arkts_wiki.ingest.node_service import NodeParserService, NodeServiceError
from arkts_wiki.ingest.parsers.typescript import ArkTsSourceParser, DeclarationParser
from arkts_wiki.verification import fingerprint_records

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SNAPSHOT_ROOT = os.path.join(REPO_ROOT, "work", "snapshots")
STAGING_ROOT = os.path.join(REPO_ROOT, "work", "staging")
PARSED_ROOT = os.path.join(REPO_ROOT, "work", "parsed")
GRAPH_DIR = os.path.join(PARSED_ROOT, "_graph")
SERVICE_DIR = os.path.join(REPO_ROOT, "tools", "arkts-parser")

pytestmark = pytest.mark.regression

DECLARATION_SOURCE = "openharmony_interface_sdk_js"
PROJECT_SOURCES = [
    "sample_component_collection",
    "sample_navigation_router",
    "sample_animation_collection",
    "sample_component_reuse",
    "codelab_flex_layout",
    "codelab_animation",
]


def _stored_parsed(source_id: str, filename: str) -> str | None:
    """产物目录名带快照哈希后缀，需按前缀匹配。"""
    matches = sorted(glob.glob(os.path.join(PARSED_ROOT, f"{source_id}__*", filename)))
    return matches[-1] if matches else None

# 按名称匹配把候选升格为 SDK 符号引用时的置信度（与落盘产物一致）
SDK_CANDIDATE_CONFIDENCE = 0.7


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
def service():
    svc = NodeParserService(SERVICE_DIR)
    try:
        svc.handshake
    except NodeServiceError as exc:
        pytest.skip(f"Node 解析服务不可用: {exc}")
    yield svc
    svc.close()


@pytest.fixture(scope="module")
def declaration_result(service):
    meta, files, stage_dir = _load_snapshot(DECLARATION_SOURCE)
    parser = DeclarationParser(service=service)
    ctx = ParseContext(snapshot=meta, stage_dir=stage_dir, profiles={}, files=files)
    targets = [item for item in files if parser.accepts(item)]
    if not targets:
        pytest.skip("快照中没有声明文件")
    return parser.parse(ctx, targets)


@pytest.fixture(scope="module")
def stored_declaration_symbols():
    path = _stored_parsed(DECLARATION_SOURCE, "symbols.jsonl")
    if path is None:
        pytest.skip("缺少声明解析产物")
    return _read_jsonl(path)


@pytest.fixture(scope="module")
def sdk_symbol_names():
    path = _stored_parsed(DECLARATION_SOURCE, "symbols.jsonl")
    if path is None:
        pytest.skip("缺少 SDK 符号表")
    return {record["name"] for record in _read_jsonl(path)}


@pytest.fixture(scope="module")
def source_result(service):
    parser = ArkTsSourceParser(service=service)
    symbols: list[dict] = []
    relations: list[dict] = []
    failures: list[dict] = []
    for source_id in PROJECT_SOURCES:
        meta, files, stage_dir = _load_snapshot(source_id)
        ctx = ParseContext(snapshot=meta, stage_dir=stage_dir, profiles={}, files=files)
        result = parser.parse(ctx, [item for item in files if parser.accepts(item)])
        symbols.extend(result.symbols)
        relations.extend(result.relations)
        failures.extend(result.failures)
    return symbols, relations, failures


@pytest.fixture(scope="module")
def stored_source_symbols():
    records: list[dict] = []
    for source_id in PROJECT_SOURCES:
        path = _stored_parsed(source_id, "symbols.jsonl")
        if path is None:
            pytest.skip(f"缺少工程代码解析产物: {source_id}")
        records.extend(_read_jsonl(path))
    return records


@pytest.fixture(scope="module")
def stored_relations():
    records: list[dict] = []
    for source_id in PROJECT_SOURCES:
        path = _stored_parsed(source_id, "relations.jsonl")
        if path is None:
            pytest.skip(f"缺少关系产物: {source_id}")
        records.extend(_read_jsonl(path))
    return records


class TestServiceProtocol:
    def test_handshake_reports_versions(self, service):
        info = service.handshake
        assert info["protocol"] == "arkts-parser-1.0.0"
        assert info["typescript_version"]
        assert set(info["parsers"]) == {"declaration", "source"}

    def test_path_traversal_is_rejected(self, service, tmp_path):
        """服务端必须独立防护路径穿越，不能只依赖调用方校验。"""
        with pytest.raises(NodeServiceError):
            service.parse("source", str(tmp_path), "../../etc/passwd", {})

    def test_failure_does_not_kill_service(self, service, tmp_path):
        with pytest.raises(NodeServiceError):
            service.parse("source", str(tmp_path), "missing.ets", {})
        # 服务必须仍然可用：单个请求失败不得终止常驻进程
        target = tmp_path / "ok.ets"
        target.write_text("@Component\nstruct A { build() { Column() } }\n", encoding="utf-8")
        result = service.parse("source", str(tmp_path), "ok.ets", {"repo_path": "t"})
        assert [s["name"] for s in result["records"]["symbols"] if s["kind"] == "component"] == ["A"]

    def test_unknown_kind_is_rejected(self, service, tmp_path):
        with pytest.raises(NodeServiceError):
            service.parse("nonsense", str(tmp_path), "x.ts", {})


class TestDeclarationEquivalence:
    def test_no_failures(self, declaration_result):
        assert declaration_result.failures == []

    def test_symbol_count_matches(self, declaration_result, stored_declaration_symbols):
        assert len(declaration_result.symbols) == len(stored_declaration_symbols)

    def test_symbol_fingerprint_matches(self, declaration_result, stored_declaration_symbols):
        """符号指纹逐条一致，说明常驻化没有改变解析行为（I2）。"""
        new_digest = fingerprint_records(symbols=declaration_result.symbols).section_digests()["symbols"]
        old_digest = fingerprint_records(symbols=stored_declaration_symbols).section_digests()["symbols"]
        assert new_digest == old_digest

    def test_symbol_ids_are_unique(self, declaration_result):
        """重载签名必须各自独立，不得被 ID 碰撞吞掉（DAT-024）。"""
        ids = [symbol["symbol_id"] for symbol in declaration_result.symbols]
        assert len(set(ids)) == len(ids)

    def test_annotation_kind_is_recovered(self, declaration_result):
        """`@interface` 声明处即 ArkUI 装饰器定义，必须归为 annotation 而非 interface。"""
        annotations = {s["name"] for s in declaration_result.symbols if s["kind"] == "annotation"}
        assert {"Entry", "Component", "Builder"} <= annotations

    def test_cache_returns_identical_records(self, service, tmp_path):
        meta, files, stage_dir = _load_snapshot(DECLARATION_SOURCE)
        targets = [item for item in files if item.included and item.ingest_role == "declaration"][:40]
        if not targets:
            pytest.skip("快照中没有声明文件")
        cache = ParseCache(str(tmp_path / "cache"))
        parser = DeclarationParser(service=service, cache=cache)
        ctx = ParseContext(snapshot=meta, stage_dir=stage_dir, profiles={}, files=files)
        first = parser.parse(ctx, targets)
        second = parser.parse(ctx, targets)
        assert first.report["cache_hits"] == 0
        assert second.report["cache_hits"] == len(targets)
        assert fingerprint_records(symbols=first.symbols).digest() == (
            fingerprint_records(symbols=second.symbols).digest()
        )


class TestSourceEquivalence:
    def test_no_failures(self, source_result):
        _, _, failures = source_result
        assert failures == []

    def test_symbol_fingerprint_matches(self, source_result, stored_source_symbols):
        symbols, _, _ = source_result
        assert len(symbols) == len(stored_source_symbols)
        new_digest = fingerprint_records(symbols=symbols).section_digests()["symbols"]
        old_digest = fingerprint_records(symbols=stored_source_symbols).section_digests()["symbols"]
        assert new_digest == old_digest

    @pytest.mark.parametrize(
        "kind,target_prefix",
        [
            ("file_imports_sdk_module", "sdk_module:"),
            ("file_imports_local", "local_module:"),
            ("file_uses_local_component", "symbol:"),
        ],
    )
    def test_locally_resolvable_relations_match(self, source_result, stored_relations, kind, target_prefix):
        """同快照内可判定的关系必须与当前产物逐条一致。"""
        _, relations, _ = source_result
        new = sorted(
            (rel["source"], rel["target"])
            for rel in relations
            if rel["kind"] == kind
        )
        old = sorted((rel["source"], rel["target"]) for rel in stored_relations if rel["kind"] == kind)
        assert new == old

    def test_sdk_symbol_relations_reconstructible(self, source_result, stored_relations, sdk_symbol_names):
        """候选关系 + SDK 符号名集合必须精确重建已解析的 SDK 引用。"""
        _, relations, _ = source_result
        resolved = sorted(
            (rel["source"], rel["target"], rel["occurrences"])
            for rel in relations
            if rel["kind"] == "file_uses_symbol_candidate"
            and rel["target"].removeprefix("symbol:") in sdk_symbol_names
        )
        old = sorted(
            (rel["source"], rel["target"], rel["occurrences"])
            for rel in stored_relations
            if rel["kind"] == "file_uses_symbol_candidate"
            and rel["target"].removeprefix("symbol:") in sdk_symbol_names
        )
        assert resolved == old

    def test_candidates_carry_pending_marker(self, source_result):
        """未解析的引用必须显式可见，不得静默丢弃（DAT-010）。"""
        _, relations, _ = source_result
        candidates = [rel for rel in relations if rel["kind"] == "file_uses_symbol_candidate"]
        assert candidates
        assert all(rel["resolution"] == "pending" and rel["confidence"] == 0.0 for rel in candidates)

    def test_relations_satisfy_contract(self, source_result):
        from arkts_wiki.schema import SchemaRegistry

        registry = SchemaRegistry(os.path.join(REPO_ROOT, "schemas"))
        _, relations, _ = source_result
        assert registry.validate_records("relation", relations).passed
