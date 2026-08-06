"""解析器可复现性验证（ARCHITECTURE.md §9 I2 / §10 P1）。

对同一快照，重新运行解析器并与磁盘上的产物比对内容指纹，二者必须一致。

**用途已经演进**：重构期间参照物是旧脚本的产物，用于证明行为等价，
该结论已经确立；此后参照物是当前产物，用于防止解析器行为悄悄漂移。
这是唯一能抓住"解析器改了但产物没重跑"的机制——只比对磁盘指纹
（``test_behavior_fingerprint``）做不到这一点，因为两边读的是同一批文件。
"""

from __future__ import annotations

import glob
import json
import os

import pytest

from arkts_wiki.ingest import ParserRegistry
from arkts_wiki.ingest.cache import NullParseCache, ParseCache
from arkts_wiki.ingest.contracts import ParseContext, SnapshotFile, SnapshotMeta
from arkts_wiki.ingest.parsers import MarkdownParser, PdfParser
from arkts_wiki.verification import fingerprint_records

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SNAPSHOT_ROOT = os.path.join(REPO_ROOT, "work", "snapshots")
STAGING_ROOT = os.path.join(REPO_ROOT, "work", "staging")
PARSED_ROOT = os.path.join(REPO_ROOT, "work", "parsed")

pytestmark = pytest.mark.regression


def _latest(pattern: str) -> str | None:
    matches = sorted(glob.glob(os.path.join(SNAPSHOT_ROOT, pattern)))
    return matches[-1] if matches else None


def _read_jsonl(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _load_snapshot(source_pattern: str):
    snapshot_dir = _latest(source_pattern)
    if not snapshot_dir:
        pytest.skip(f"缺少快照: {source_pattern}")
    with open(os.path.join(snapshot_dir, "snapshot.json"), encoding="utf-8") as handle:
        raw = json.load(handle)
    meta = SnapshotMeta(
        snapshot_id=raw["snapshot_id"],
        source_id=raw["source_id"],
        repo_path=raw["repo_path"],
        source_kind=raw.get("source_kind", "git"),
        commit=raw.get("commit"),
        tree=raw.get("tree"),
        content_digest=raw.get("content_digest"),
        source_commit_committed_at=raw.get("source_commit_committed_at"),
        authority_level=raw.get("authority_level"),
        corpus_dialect=raw.get("corpus_dialect"),
        lifecycle_state=raw.get("lifecycle_state"),
        arkts_language_version=raw.get("arkts_language_version"),
        upstream_url=raw.get("upstream_url"),
        upstream_url_status=raw.get("upstream_url_status"),
    )
    files = [
        SnapshotFile(
            path=item["path"],
            blob_oid=item.get("blob_oid"),
            mode=item["mode"],
            size=item.get("size"),
            category=item["category"],
            decision=item["decision"],
            rule=item.get("rule"),
            reason=item.get("reason"),
            exclusion_id=item.get("exclusion_id"),
            ingest_role=item.get("ingest_role"),
            arkts_language_version=item.get("arkts_language_version"),
            config_role=item.get("config_role"),
        )
        for item in _read_jsonl(os.path.join(snapshot_dir, "files.jsonl"))
    ]
    stage_dir = os.path.join(STAGING_ROOT, raw["snapshot_id"])
    if not os.path.isdir(stage_dir):
        pytest.skip(f"缺少暂存区: {stage_dir}")
    return meta, files, stage_dir, os.path.join(PARSED_ROOT, raw["snapshot_id"])


@pytest.fixture(scope="module")
def chunking_profile() -> dict:
    with open(os.path.join(REPO_ROOT, "config", "chunking.json"), encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture(scope="module")
def markdown_case(chunking_profile):
    meta, files, stage_dir, parsed_dir = _load_snapshot("openharmony_docs__*")
    ctx = ParseContext(snapshot=meta, stage_dir=stage_dir, profiles={"chunking": chunking_profile})
    result = MarkdownParser(NullParseCache()).parse(ctx, files)
    legacy_documents = _read_jsonl(os.path.join(parsed_dir, "documents.jsonl"))
    legacy_chunks = _read_jsonl(os.path.join(parsed_dir, "chunks.jsonl"))
    return result, legacy_documents, legacy_chunks


class TestMarkdownParserEquivalence:
    """解析器必须能逐条复现当前产物。

    这组用例原本用于证明"新解析器等价于旧脚本"，该结论已经确立并记录在
    ARCHITECTURE.md §9；此后它的职责是防止解析器行为悄悄漂移——
    这是唯一能抓住"代码改了但产物没重跑"的机制，仅比对磁盘指纹做不到。
    """

    def test_no_parse_failures(self, markdown_case):
        result, _, _ = markdown_case
        assert result.failures == [], f"出现解析失败: {result.failures[:3]}"

    def test_document_count_matches_artifacts(self, markdown_case):
        result, artifact_documents, _ = markdown_case
        assert len(result.documents) == len(artifact_documents)

    def test_empty_stubs_are_retained(self, markdown_case):
        """无切片的空存根文档必须保留。

        它们不是解析失败，而是"确实没有可索引正文"，由调用方归类。
        直接丢弃会让解析成功率虚高，也让这类文档从溯源链上消失。
        """
        result, _, _ = markdown_case
        assert any(doc["chunks"] == 0 for doc in result.documents)

    def test_chunk_count_matches_artifacts(self, markdown_case):
        result, _, artifact_chunks = markdown_case
        assert len(result.chunks) == len(artifact_chunks)

    def test_chunk_fingerprint_identical(self, markdown_case):
        """切片的内容哈希、字符数与行号区间必须逐条一致。"""
        result, _, artifact_chunks = markdown_case
        new_digest = fingerprint_records(chunks=result.chunks).section_digests()["chunks"]
        old_digest = fingerprint_records(chunks=artifact_chunks).section_digests()["chunks"]
        assert new_digest == old_digest

    def test_document_fingerprint_identical(self, markdown_case):
        result, artifact_documents, _ = markdown_case
        new_digest = fingerprint_records(documents=result.documents).section_digests()["documents"]
        old_digest = fingerprint_records(documents=artifact_documents).section_digests()["documents"]
        assert new_digest == old_digest

    def test_records_satisfy_contract(self, markdown_case):
        from arkts_wiki.schema import SchemaRegistry

        registry = SchemaRegistry(os.path.join(REPO_ROOT, "schemas"))
        result, _, _ = markdown_case
        assert registry.validate_records("document", result.documents).passed
        assert registry.validate_records("chunk", result.chunks).passed


class TestParseCacheEquivalence:
    def test_cached_run_matches_uncached(self, chunking_profile, tmp_path):
        """缓存命中与重新解析必须产生完全相同的记录，否则增量结果不可信。"""
        meta, files, stage_dir, _ = _load_snapshot("codelab_flex_layout__*")
        markdown_files = [f for f in files if f.included and f.category == "md"]
        if not markdown_files:
            pytest.skip("该快照没有 Markdown 文件")

        ctx = ParseContext(snapshot=meta, stage_dir=stage_dir, profiles={"chunking": chunking_profile})
        uncached = MarkdownParser(NullParseCache()).parse(ctx, markdown_files)

        cache = ParseCache(str(tmp_path))
        MarkdownParser(cache).parse(ctx, markdown_files)
        cached = MarkdownParser(cache).parse(ctx, markdown_files)

        assert cached.report["cache_hits"] == len(markdown_files)
        assert cached.documents == uncached.documents
        assert cached.chunks == uncached.chunks


class TestRegistryRouting:
    def test_markdown_parser_only_takes_markdown(self, chunking_profile):
        meta, files, stage_dir, _ = _load_snapshot("codelab_flex_layout__*")
        registry = ParserRegistry([MarkdownParser(NullParseCache())])
        routed = registry.route(files)
        assert set(routed) == {"markdown"}
        assert all(item.category == "md" for item in routed["markdown"])

    def test_unrouted_files_are_reported(self, chunking_profile):
        """尚未迁移的解析器对应的文件必须被显式列出，不得静默消失。"""
        meta, files, stage_dir, _ = _load_snapshot("codelab_flex_layout__*")
        registry = ParserRegistry([MarkdownParser(NullParseCache())])
        unrouted = registry.unrouted(files)
        assert unrouted, "该快照应包含尚未迁移的 .ets 与 json5 文件"
        assert {item.category for item in unrouted} <= {"ets", "ts", "json5", "d_ts", "d_ets", "static_d_ets", "pdf"}


@pytest.fixture(scope="module")
def pdf_case(chunking_profile):
    meta, files, stage_dir, parsed_dir = _load_snapshot("arkts_specification_pdf__*")
    ctx = ParseContext(snapshot=meta, stage_dir=stage_dir, profiles={"chunking": chunking_profile})
    result = PdfParser(NullParseCache()).parse(ctx, files)
    legacy_documents = _read_jsonl(os.path.join(parsed_dir, "documents.jsonl"))
    legacy_chunks = _read_jsonl(os.path.join(parsed_dir, "chunks.jsonl"))
    return result, legacy_documents, legacy_chunks


class TestPdfParserEquivalence:
    def test_no_failures_and_no_deferred(self, pdf_case):
        result, _, _ = pdf_case
        assert result.failures == []
        assert result.deferred == [], "该批 PDF 已确认为可提取文本，不应出现扫描件"

    def test_counts_match_legacy(self, pdf_case):
        result, legacy_documents, legacy_chunks = pdf_case
        assert len(result.documents) == len(legacy_documents)
        assert len(result.chunks) == len(legacy_chunks)

    def test_chunk_fingerprint_identical(self, pdf_case):
        """切片的内容哈希与页区间必须逐条一致。"""
        result, _, legacy_chunks = pdf_case
        new_digest = fingerprint_records(chunks=result.chunks).section_digests()["chunks"]
        old_digest = fingerprint_records(chunks=legacy_chunks).section_digests()["chunks"]
        assert new_digest == old_digest

    def test_document_fingerprint_identical(self, pdf_case):
        result, legacy_documents, _ = pdf_case
        new_digest = fingerprint_records(documents=result.documents).section_digests()["documents"]
        old_digest = fingerprint_records(documents=legacy_documents).section_digests()["documents"]
        assert new_digest == old_digest

    def test_dual_page_locators_present(self, pdf_case):
        """物理页与印刷页必须同时存在（DAT-021）。"""
        result, _, _ = pdf_case
        assert all(chunk["locator"] for chunk in result.chunks)
        assert all(chunk["printed_locator"] for chunk in result.chunks)

    def test_section_attribution_recorded(self, pdf_case):
        result, _, _ = pdf_case
        modes = {chunk["section_attribution"] for chunk in result.chunks}
        assert modes <= {"bookmark_text_match", "page_start", "none"}
        assert "bookmark_text_match" in modes

    def test_records_satisfy_contract(self, pdf_case):
        from arkts_wiki.schema import SchemaRegistry

        registry = SchemaRegistry(os.path.join(REPO_ROOT, "schemas"))
        result, _, _ = pdf_case
        assert registry.validate_records("document", result.documents).passed
        assert registry.validate_records("chunk", result.chunks).passed
