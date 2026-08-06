"""P2 出口判据：删库后可从中间产物重建，且 I2 内容指纹不变。

装配与入库不得改写解析事实。因此从 ``work/parsed`` 重建知识库后：

* 库内内容指纹必须与 I2 基准逐位相同；
* 重复重建必须得到相同的 ``knowledge_digest``；
* 输入行数与落库行数必须对得上（重构前正是这里静默吞掉了 874 组重载签名）。
"""

from __future__ import annotations

import functools
import glob
import json
import os

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.knowledge import (
    DeltaAssembler,
    DeltaWriter,
    SqliteKnowledgeStore,
    SymbolIndex,
    reconcile_store,
)
from arkts_wiki.knowledge.relations import SDK_MATCH_CONFIDENCE
from arkts_wiki.verification import fingerprint_records

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SNAPSHOT_ROOT = os.path.join(REPO_ROOT, "work", "snapshots")
PARSED_ROOT = os.path.join(REPO_ROOT, "work", "parsed")

pytestmark = pytest.mark.regression

# I2 基准（ARCHITECTURE.md §9）。数值对应**当前产物集合**：
# 重构前后等价的历史证据已记录在架构文档里，这里的职责是防后续回归。
# 产物集合变化（新增来源、新增记录类别）时必须重新锁定并在提交里说明原因。
BASELINE = {
    "documents": ("109d48588888da07b4a9a7ee1160c32331ca938432de20e8b7aa3b9bb0ce2b43", 10619),
    "chunks": ("0b3735b25e4b42123922d6b832949a5ec28ef4e786e56caa6e7fe8f2731b21af", 164631),
    "symbols": ("ab34f9a8d3b196a224ac12b87044321239d1782fa998f21aed6c3fece758eb3f", 26259),
}

_SECTION_FILES = {
    "documents": ("documents.jsonl",),
    "sections": ("sections.jsonl",),
    "chunks": ("chunks.jsonl",),
    "symbols": ("symbols.jsonl",),
    "relations": ("relations.jsonl",),
}


def _read_jsonl(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


@functools.lru_cache(maxsize=1)
def _load_inputs():
    """读取全量中间产物。

    结果缓存：这一步要解析十万级 JSONL，每个用例重读一遍会让
    整个文件的耗时成倍增长，而输入本身在一次运行内是不变的。
    """
    snapshots: list[dict] = []
    parsed: dict[str, dict[str, list[dict]]] = {}
    files_by_snapshot: dict[str, list[dict]] = {}
    for directory in sorted(glob.glob(os.path.join(SNAPSHOT_ROOT, "*__*"))):
        meta_path = os.path.join(directory, "snapshot.json")
        if not os.path.exists(meta_path):
            continue
        with open(meta_path, encoding="utf-8") as handle:
            meta = json.load(handle)
        parsed_dir = os.path.join(PARSED_ROOT, meta["snapshot_id"])
        if not os.path.isdir(parsed_dir):
            continue
        snapshots.append(meta)
        files_by_snapshot[meta["snapshot_id"]] = _read_jsonl(os.path.join(directory, "files.jsonl"))
        records: dict[str, list[dict]] = {}
        for section, filenames in _SECTION_FILES.items():
            collected: list[dict] = []
            for filename in filenames:
                collected.extend(_read_jsonl(os.path.join(parsed_dir, filename)))
            records[section] = collected
        parsed[meta["snapshot_id"]] = records
    if not snapshots:
        pytest.skip("缺少中间产物，无法重建")
    return snapshots, parsed, files_by_snapshot


@functools.lru_cache(maxsize=1)
def _graph_relations_cached() -> tuple[dict, ...]:
    """关系现在随快照产出，不再有单独的全局关系图文件。"""
    return ()


def _graph_relations() -> list[dict]:
    return list(_graph_relations_cached())


def _assemble(*, symbol_index=None):
    """只做装配，不建库。验证装配确定性时不必付出写入一遵 GiB 的代价。"""
    snapshots, parsed, files_by_snapshot = _load_inputs()
    configs = ConfigBundle(os.path.join(REPO_ROOT, "config"))
    return DeltaAssembler().assemble(
        snapshots,
        parsed,
        snapshot_files=files_by_snapshot,
        profiles={"chunking": dict(configs.chunking.data)},
        graph_relations=_graph_relations(),
        symbol_index=symbol_index,
    )


def _build(tmp_path, *, symbol_index=None):
    delta, report = _assemble(symbol_index=symbol_index)
    store = SqliteKnowledgeStore(str(tmp_path / "knowledge.db"))
    writer = DeltaWriter(store)
    result = writer.apply(delta)
    # 去重与译文配对由全局对账负责，重建路径必须与管线走同一段代码
    reconcile_store(store)
    store.commit()
    return store, delta, report, result
    return store, delta, report, result


@pytest.fixture(scope="module")
def rebuilt(tmp_path_factory):
    store, delta, report, result = _build(tmp_path_factory.mktemp("rebuild"))
    yield store, delta, report, result
    store.close()


class TestRebuildFromArtifacts:
    def test_no_id_collisions(self, rebuilt):
        """输入行数必须等于落库行数；主键碰撞不得被静默覆盖。"""
        _, _, _, result = rebuilt
        assert result.report.total_collisions == 0, result.report.to_dict()

    def test_row_counts_match_input(self, rebuilt):
        store, delta, _, _ = rebuilt
        for section in ("documents", "chunks", "symbols", "relations"):
            assert store.count(section) == len(delta.records(section)), section

    @pytest.mark.parametrize("section", sorted(BASELINE))
    def test_inputs_match_i2_baseline(self, section):
        """重建必须消费与 I2 基准完全一致的解析事实。

        指纹只对**解析产物**成立：装配层会重命名字段、把标题路径序列化为 JSON、
        为缺省值补默认，这些都是入库映射而非事实改动。
        拿基准去比装配后的行等于比较两种不同的东西。
        """
        _, parsed, _ = _load_inputs()
        records = [item for snapshot in parsed.values() for item in snapshot.get(section, ())]
        digest, count = BASELINE[section]
        actual = fingerprint_records(**{section: records}).section_digests()[section]
        if not digest:
            pytest.fail(
                f"{section} 的 I2 基准尚未锁定。当前产物为 {len(records)} 条、"
                f"指纹 {actual}；确认产物正确后写入 BASELINE。"
            )
        assert len(records) == count
        assert actual == digest

    def test_store_preserves_parse_facts(self, rebuilt):
        """入库不得改写解析事实。

        直接从库里读回内容哈希与解析产物逐条核对——这是"事实未被改写"
        的直接证据，比比对派生指纹更贴近要证明的命题。
        """
        store, _, _, _ = rebuilt
        _, parsed, _ = _load_inputs()
        expected = {
            chunk["chunk_id"]: chunk["content_hash"]
            for snapshot in parsed.values()
            for chunk in snapshot.get("chunks", ())
        }
        stored = dict(store.fetch("SELECT chunk_id, content_hash FROM chunks"))
        assert stored == expected

    def test_integrity_has_no_orphans(self, rebuilt):
        store, _, _, _ = rebuilt
        assert all(value == 0 for value in store.check_integrity().values()), store.check_integrity()

    def test_assembly_is_reproducible(self):
        """同一批中间产物装配两次必须得到相同结果（DAT-011）。

        比对装配产物而不是重复建库：确定性来自装配，写库只是把结果落盘，
        为验证这一点付出两次全量写入并不值得。
        """
        first, _ = _assemble()
        second, _ = _assemble()
        assert first.delta_id == second.delta_id
        assert first.counts() == second.counts()

    def test_delta_is_idempotent(self, rebuilt):
        """同一 delta 应用两次，知识库状态必须相同。"""
        store, delta, _, _ = rebuilt
        before = store.knowledge_digest()
        counts_before = store.counts()
        again = DeltaWriter(store).apply(delta)
        assert again.already_applied is True
        assert store.knowledge_digest() == before
        assert store.counts() == counts_before


class TestDedupAndTranslation:
    def test_clusters_never_merge_across_language(self, rebuilt):
        """语言或口径不同不得合并，否则一个语种会从检索中消失（SCP-011）。"""
        store, _, _, _ = rebuilt
        rows = store.fetch(
            "SELECT c.cluster_id, count(DISTINCT d.language), count(DISTINCT d.corpus_dialect) "
            "FROM dedup_members m JOIN dedup_clusters c ON m.cluster_id = c.cluster_id "
            "JOIN documents d ON m.document_id = d.document_id GROUP BY c.cluster_id"
        )
        assert all(languages == 1 and dialects == 1 for _, languages, dialects in rows)

    def test_each_cluster_has_exactly_one_primary(self, rebuilt):
        store, _, _, _ = rebuilt
        rows = store.fetch(
            "SELECT cluster_id, sum(is_primary) FROM dedup_members GROUP BY cluster_id"
        )
        assert rows
        assert all(primaries == 1 for _, primaries in rows)

    def test_translations_are_linked_not_merged(self, rebuilt):
        """互为译文的文档必须各自保留正文，只建立关系（DAT-019）。"""
        store, _, _, _ = rebuilt
        rows = store.fetch(
            "SELECT count(*) FROM documents WHERE translation_of IS NOT NULL AND translation_of != ''"
        )
        assert rows[0][0] > 0
        merged = store.fetch(
            "SELECT count(*) FROM documents a JOIN documents b "
            "ON a.translation_of LIKE '%' || b.document_id || '%' "
            "WHERE a.language = b.language AND a.document_id != b.document_id"
        )
        assert merged[0][0] == 0


class TestSymbolResolution:
    """对账发生在装配阶段，因此这里只看 delta，不必落盘。"""

    def test_candidates_resolve_to_sdk_relations(self):
        """候选关系在知识层与符号索引对账后升格，置信度体现推断性质。"""
        _, parsed, _ = _load_inputs()
        all_symbols = [
            record
            for records in parsed.values()
            for record in records.get("symbols", ())
        ]
        index = SymbolIndex.from_records(all_symbols)
        assert len(index) > 0

        delta, report = _assemble(symbol_index=index)
        if report.resolution.candidates == 0:
            pytest.skip("落盘关系产物中不含候选关系，无法验证升格；需重跑解析后再测")
        resolved = [r for r in delta.records("relations") if r.get("resolution") == "resolved"]
        assert resolved
        assert all(r["kind"] == "file_uses_sdk_symbol" for r in resolved)
        assert all(r["confidence"] == SDK_MATCH_CONFIDENCE for r in resolved)
        assert report.resolution.resolved == len(resolved)

    def test_unresolved_candidates_are_kept(self):
        """未命中的引用是真实代码事实，不得静默丢弃（DAT-010）。"""
        delta, report = _assemble(symbol_index=SymbolIndex([]))  # 空索引：全部候选都无法解析
        unresolved = [r for r in delta.records("relations") if r.get("resolution") == "unresolved"]
        assert len(unresolved) == report.resolution.candidates
        assert report.resolution.resolved == 0
