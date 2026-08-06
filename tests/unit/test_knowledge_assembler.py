"""知识装配器的单元测试。

重点锁住两类容易被遗漏的记录：

* 追溯链记录（repositories/source_snapshots/document_revisions）；
* 跨快照符号候选的解析状态。
"""

from __future__ import annotations

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.knowledge import DeltaAssembler, SymbolIndex


def _snapshot(snapshot_id: str = "src__abc") -> dict:
    return {
        "snapshot_id": snapshot_id,
        "source_id": "src",
        "repo_path": "official/demo",
        "source_kind": "git",
        "commit": "abc123",
        "source_commit_committed_at": "2026-08-05T12:00:00+08:00",
        "authority_level": "A",
        "corpus_dialect": "openharmony",
        "lifecycle_state": "published",
        "created_at": "2026-08-05T12:30:00+08:00",
        "included_manifest_digest": "digest-1",
        "rules": {
            "ingest_rules_version": "ingest-1.0.0",
            "classification_version": "1.0.0",
            "rules_fingerprint": "rules-1",
        },
    }


def _document(doc_id: str = "doc-a") -> dict:
    return {
        "document_id": doc_id,
        "revision_id": f"rev-{doc_id}",
        "file_path": f"{doc_id}.md",
        "title": doc_id,
        "language": "zh-cn",
        "doc_type": "guide",
        "source_format": "markdown",
        "raw_hash": f"raw-{doc_id}",
        "normalized_hash": f"norm-{doc_id}",
        "chunks": 1,
    }


def _chunk(chunk_id: str = "chunk-a", **overrides) -> dict:
    record = {
        "chunk_id": chunk_id,
        "document_id": "doc-a",
        "revision_id": "rev-doc-a",
        "chunk_index": 0,
        "heading_path": ["Guide", "State"],
        "section_title": "State",
        "text": "body",
        "embed_text": "body",
        "content_hash": f"hash-{chunk_id}",
        "line_start": 10,
        "line_end": 20,
        "page_start": 1,
        "page_end": 1,
    }
    record.update(overrides)
    return record


def _symbol(symbol_id: str = "sym-a", name: str = "Text") -> dict:
    return {
        "symbol_id": symbol_id,
        "file_path": "api.d.ts",
        "kind": "class",
        "name": name,
        "qualified_name": name,
        "extraction_mode": "declaration",
        "authority_level": "A",
    }


class TestProvenanceAssembly:
    def test_emits_repository_snapshot_and_revision_rows(self):
        assembler = DeltaAssembler(upstream_remotes={"official/demo": "https://github.com/acme/demo.git"})
        snapshot = _snapshot()
        delta, _ = assembler.assemble(
            [snapshot],
            {
                snapshot["snapshot_id"]: {
                    "documents": [_document()],
                    "chunks": [],
                    "symbols": [],
                    "relations": [],
                }
            },
            snapshot_files={
                snapshot["snapshot_id"]: [
                    {
                        "path": "doc-a.md",
                        "blob_oid": "blob-a",
                        "size": 42,
                        "category": "md",
                        "decision": "included",
                        "ingest_role": "document",
                    }
                ]
            },
        )

        repositories = delta.records("repositories")
        source_snapshots = delta.records("source_snapshots")
        file_revisions = delta.records("file_revisions")
        revisions = delta.records("document_revisions")

        assert len(repositories) == 1
        assert repositories[0]["repo_path"] == "official/demo"
        assert repositories[0]["platform"] == "github"

        assert len(source_snapshots) == 1
        assert source_snapshots[0]["snapshot_id"] == snapshot["snapshot_id"]
        assert source_snapshots[0]["rules_fingerprint"] == "rules-1"

        assert len(file_revisions) == 1
        assert file_revisions[0]["file_path"] == "doc-a.md"
        assert file_revisions[0]["status"] == "current"

        assert len(revisions) == 1
        assert revisions[0]["revision_id"] == "rev-doc-a"
        assert revisions[0]["document_id"] == "doc-a"
        assert revisions[0]["source_commit"] == "abc123"

    def test_chunking_profile_is_emitted(self):
        assembler = DeltaAssembler()
        snapshot = _snapshot()
        delta, _ = assembler.assemble(
            [snapshot],
            {snapshot["snapshot_id"]: {"documents": [], "chunks": [], "symbols": [], "relations": []}},
            profiles={
                "chunking": {
                    "chunking_profile_version": "chunk-md-1.2.1",
                    "target_max_chars": 1800,
                    "hard_max_chars": 4000,
                    "min_chars": 200,
                    "overlap_chars": 150,
                    "atomic_hard_cap_chars": 6000,
                    "embed_text_max_chars": 6800,
                    "atomic_block_kinds": ["code_fence", "table"],
                    "rules": {"packing": "..."},
                    "frozen_at": "2026-08-05",
                }
            },
        )
        profiles = delta.records("chunking_profiles")
        assert len(profiles) == 1
        assert profiles[0]["profile_version"] == "chunk-md-1.2.1"
        assert profiles[0]["target_chars"] == 1800
        assert 'code_fence' in profiles[0]["atomic_rules_json"]

    def test_sections_come_from_the_parser(self):
        """章节由解析器产出，装配层只补齐来源字段。

        真实层级与标题行号都保留；没有正文的章节也必须留下来——
        从切片反推时这类章节会凭空消失。
        """
        assembler = DeltaAssembler()
        snapshot = _snapshot()
        delta, _ = assembler.assemble(
            [snapshot],
            {
                snapshot["snapshot_id"]: {
                    "documents": [_document()],
                    "sections": [
                        {
                            "section_id": "sec-1",
                            "document_id": "doc-a",
                            "revision_id": "rev-doc-a",
                            "heading_path": ["Guide", "State"],
                            "title": "State",
                            "level": 3,          # 跳级：路径深度 2，真实层级 3
                            "line_start": 8,     # 标题行，而非正文首行
                            "line_end": 40,
                        },
                        {
                            "section_id": "sec-2",
                            "document_id": "doc-a",
                            "revision_id": "rev-doc-a",
                            "heading_path": ["Guide", "占位"],
                            "title": "占位",
                            "level": 3,
                            "line_start": 41,
                            "line_end": 41,
                        },
                    ],
                    "chunks": [_chunk("c1", line_start=10, line_end=40)],
                    "symbols": [],
                    "relations": [],
                }
            },
        )
        sections = delta.records("sections")
        assert len(sections) == 2, "无正文的章节不得丢失"
        first = sections[0]
        assert first["level"] == 3, "层级必须是真实标题层级，不是路径深度"
        assert first["line_start"] == 8, "区间应从标题行起算"
        assert first["title"] == "State"

    def test_repository_row_is_emitted_once_per_repo(self):
        assembler = DeltaAssembler()
        first = _snapshot("src__111")
        second = dict(_snapshot("src__222"))
        delta, _ = assembler.assemble(
            [first, second],
            {
                first["snapshot_id"]: {"documents": [_document("a")], "chunks": [], "symbols": [], "relations": []},
                second["snapshot_id"]: {"documents": [_document("b")], "chunks": [], "symbols": [], "relations": []},
            },
        )
        assert len(delta.records("repositories")) == 1
        assert len(delta.records("source_snapshots")) == 2


class TestProfileReferences:
    """内容引用的切片画像必须能在库里找到定义。"""

    def _assemble(self, chunks, profiles):
        assembler = DeltaAssembler()
        snapshot = _snapshot()
        return assembler.assemble(
            [snapshot],
            {
                snapshot["snapshot_id"]: {
                    "documents": [_document()],
                    "sections": [],
                    "chunks": chunks,
                    "symbols": [],
                    "relations": [],
                }
            },
            profiles=profiles,
        )

    def test_referenced_profile_must_be_provided(self):
        with pytest.raises(ConfigurationError, match="chunk-md-1.2.1"):
            self._assemble([_chunk("c1", chunking_profile_version="chunk-md-1.2.1")], None)

    def test_matching_profile_passes(self):
        delta, _ = self._assemble(
            [_chunk("c1", chunking_profile_version="chunk-md-1.2.1")],
            {"chunking": {"chunking_profile_version": "chunk-md-1.2.1"}},
        )
        assert len(delta.records("chunks")) == 1

    def test_version_mismatch_is_rejected(self):
        """提供的画像与内容实际使用的版本不一致，属于静默错配，必须报错。"""
        with pytest.raises(ConfigurationError, match="chunk-md-1.2.1"):
            self._assemble(
                [_chunk("c1", chunking_profile_version="chunk-md-1.2.1")],
                {"chunking": {"chunking_profile_version": "chunk-md-1.0.0"}},
            )

    def test_no_chunks_needs_no_profile(self):
        """只装配声明符号时没有切片，不该强行要求提供画像。"""
        delta, _ = self._assemble([], None)
        assert delta.records("chunking_profiles") == []


class TestCandidateResolution:
    def test_symbol_candidates_are_promoted_by_index(self):
        assembler = DeltaAssembler()
        snapshot = _snapshot()
        delta, report = assembler.assemble(
            [snapshot],
            {
                snapshot["snapshot_id"]: {
                    "documents": [],
                    "chunks": [],
                    "symbols": [_symbol()],
                    "relations": [
                        {
                            "relation_id": "r1",
                            "kind": "file_uses_symbol_candidate",
                            "source": "file:entry/src/main/ets/Home.ets",
                            "target": "symbol:Text",
                            "confidence": 0.0,
                            "evidence": "candidate",
                            "occurrences": 3,
                        }
                    ],
                }
            },
            symbol_index=SymbolIndex.from_records([_symbol()]),
        )

        relations = delta.records("relations")
        assert relations[0]["kind"] == "file_uses_sdk_symbol"
        assert relations[0]["resolution"] == "resolved"
        assert report.resolution is not None
        assert report.resolution.resolved == 1