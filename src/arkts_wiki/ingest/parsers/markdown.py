"""Markdown 解析器（对应 DAT-003、DAT-014、DAT-016、DAT-019）。

产出文档级与切片级记录。文档身份由 ``repo_path + file_path`` 决定，
因此路径变化必然产生新身份，这与重命名策略保持一致（rename-policy-2.0.0）。
"""

from __future__ import annotations

import os
import re
from typing import Any

from ...identity import chunk_id, doc_snapshot_url, document_id, revision_id, section_id
from ..blocks import build_sections, scan_blocks
from ..cache import ParseCache
from ..chunking import pack_chunks
from ..contracts import ParseContext, SnapshotFile
from ..text import normalize_markdown_text, sha256_bytes, sha256_text, split_lines
from .. import FileParser

__all__ = ["MarkdownParser"]

# 正文中的版本证据（DAT-016 的 content_inferred 一类）
_VERSION_PATTERNS = (
    re.compile(r"从\s*API\s*version\s*(\d+)\s*开始", re.IGNORECASE),
    re.compile(r"API\s*version\s*(\d+)\s*及以上", re.IGNORECASE),
    re.compile(r"since\s+API\s+version\s+(\d+)", re.IGNORECASE),
    re.compile(r"API\s*Level\s*(\d+)", re.IGNORECASE),
)
_DEPRECATION_MARKERS = ("已废弃", "废弃", "deprecated", "Deprecated")

# 路径到文档类型的映射，按先后顺序取首个命中
_DOC_TYPE_BY_PATH = (
    ("application-dev/reference", "reference"),
    ("application-dev/faqs", "troubleshooting"),
    ("application-dev/performance", "howto"),
    ("application-dev/quick-start", "tutorial"),
    ("application-dev/ui", "howto"),
    ("application-dev/arkts-utils", "explanation"),
    ("release-notes", "release_note"),
)


def detect_language(path: str) -> tuple[str, str]:
    """从路径识别语言并给出翻译键。

    翻译关系由 ``zh-cn/`` 与 ``en/`` 的镜像路径这一结构证据建立（DAT-019），
    不依赖内容相似度，因此不会把内容雷同的不同文档错误配对。
    """
    if path.startswith("zh-cn/"):
        return "zh-CN", path[len("zh-cn/"):]
    if path.startswith("en/"):
        return "en", path[len("en/"):]
    return "unknown", path


def detect_doc_type(path: str) -> str:
    for prefix, doc_type in _DOC_TYPE_BY_PATH:
        if prefix in path:
            return doc_type
    return "explanation"


def extract_version_evidence(text: str) -> dict[str, Any]:
    levels: set[int] = set()
    samples: list[str] = []
    for pattern in _VERSION_PATTERNS:
        for match in pattern.finditer(text):
            levels.add(int(match.group(1)))
            if len(samples) < 3:
                samples.append(match.group(0))
    return {
        "api_levels": sorted(levels),
        "samples": samples,
        "version_status": "content_inferred" if levels else "unknown",
        "has_deprecation_marker": any(marker in text for marker in _DEPRECATION_MARKERS),
    }


class MarkdownParser(FileParser):
    parser_id = "markdown"
    parser_version = "1.0.0"
    accepts_categories = frozenset({"md"})
    accepts_roles = frozenset({"document"})

    def __init__(self, cache: ParseCache | None = None) -> None:
        super().__init__(cache)

    def profile_key(self, ctx: ParseContext) -> str:
        chunking = ctx.profile("chunking")
        return ParseCache.profile_key(self.parser_id, chunking["chunking_profile_version"])

    def parse_file(self, ctx: ParseContext, file: SnapshotFile, abs_path: str) -> dict[str, list[dict]]:
        cfg = ctx.profile("chunking")
        snapshot = ctx.snapshot

        with open(abs_path, "rb") as handle:
            raw = handle.read()
        text = raw.decode("utf-8-sig", errors="replace")
        lines = split_lines(text)

        blocks = scan_blocks(lines)
        sections = build_sections(blocks)
        headings = [block for block in blocks if block["kind"] == "heading"]

        first_h1 = next((block["title"] for block in headings if block["level"] == 1), None)
        title = first_h1 or (
            headings[0]["title"] if headings else os.path.splitext(os.path.basename(file.path))[0]
        )

        language, translation_key = detect_language(file.path)
        normalized = normalize_markdown_text(text)
        doc_id = document_id(snapshot.repo_path, file.path)
        rev_id = revision_id(doc_id, file.blob_oid or "")
        evidence = extract_version_evidence(text)

        chunks: list[dict] = []
        section_rows: list[dict] = []
        index = 0
        for section_index, section in enumerate(sections):
            heading_path = section["heading_path"]
            blocks_in_section = section["blocks"]
            # 章节区间从**标题行**起算：只取正文首行会让跳转落在标题之后。
            # 没有标题的前言节则从首个块起算。
            body_start = min((block["start"] for block in blocks_in_section), default=None)
            body_end = max((block["end"] for block in blocks_in_section), default=None)
            line_start = section["heading_line"] or body_start
            section_rows.append(
                {
                    "schema_version": 1,
                    "section_id": section_id(doc_id, heading_path, section_index),
                    "document_id": doc_id,
                    "revision_id": rev_id,
                    "snapshot_id": snapshot.snapshot_id,
                    "file_path": file.path,
                    "section_index": section_index,
                    "heading_path": heading_path,
                    "title": section["title"],
                    "level": section["level"],
                    "line_start": line_start,
                    "line_end": body_end if body_end is not None else line_start,
                }
            )
            packed = pack_chunks(section, cfg)
            for position, chunk in enumerate(packed):
                normalized_chunk = normalize_markdown_text(chunk["text"])
                if not normalized_chunk:
                    continue
                content_hash = sha256_text(normalized_chunk)
                heading_prefix = " > ".join(heading_path)
                embed_text = (
                    f"{title}\n{heading_prefix}\n{chunk['text']}"
                    if heading_prefix
                    else f"{title}\n{chunk['text']}"
                )
                overlap_from = None
                if position > 0 and cfg["overlap_chars"] > 0:
                    tail = packed[position - 1]["text"][-cfg["overlap_chars"]:]
                    embed_text = f"{title}\n{heading_prefix}\n…{tail}\n{chunk['text']}"
                    overlap_from = index - 1
                embed_limit = cfg.get("embed_text_max_chars")
                embed_truncated = bool(embed_limit and len(embed_text) > embed_limit)
                if embed_truncated:
                    embed_text = embed_text[:embed_limit]

                chunks.append(
                    {
                        "schema_version": 1,
                        "chunk_id": chunk_id(doc_id, heading_path, index, content_hash),
                        "document_id": doc_id,
                        "revision_id": rev_id,
                        "snapshot_id": snapshot.snapshot_id,
                        "repo_path": snapshot.repo_path,
                        "commit": snapshot.commit,
                        "file_path": file.path,
                        "chunk_index": index,
                        "heading_path": heading_path,
                        "section_title": section["title"],
                        "section_level": section["level"],
                        "text": chunk["text"],
                        "embed_text": embed_text,
                        "content_hash": content_hash,
                        "chars": len(chunk["text"]),
                        "line_start": chunk["line_start"],
                        "line_end": chunk["line_end"],
                        "block_kinds": chunk["block_kinds"],
                        "code_langs": chunk["code_langs"],
                        "oversized": chunk["oversized"],
                        "atomic_split": bool(chunk.get("atomic_split")),
                        "embed_truncated": embed_truncated,
                        "overlap_from_chunk_index": overlap_from,
                        "language": language,
                        "authority_level": snapshot.authority_level,
                        "corpus_dialect": snapshot.corpus_dialect,
                        "source_format": "markdown",
                        "chunking_profile_version": cfg["chunking_profile_version"],
                        "snapshot_url": doc_snapshot_url(doc_id, rev_id),
                    }
                )
                index += 1

        document = {
            "schema_version": 1,
            "document_id": doc_id,
            "revision_id": rev_id,
            "snapshot_id": snapshot.snapshot_id,
            "repo_path": snapshot.repo_path,
            "commit": snapshot.commit,
            "source_commit_committed_at": snapshot.source_commit_committed_at,
            "file_path": file.path,
            "blob_oid": file.blob_oid,
            "title": title,
            "language": language,
            "translation_key": translation_key,
            "doc_type": detect_doc_type(file.path),
            "source_format": "markdown",
            "authority_level": snapshot.authority_level,
            "corpus_dialect": snapshot.corpus_dialect,
            "lifecycle_state": snapshot.lifecycle_state or "published",
            "raw_hash": sha256_bytes(raw),
            "normalized_hash": sha256_text(normalized),
            "bytes": len(raw),
            "lines": len(lines),
            "headings": len(headings),
            "max_heading_level": max((block["level"] for block in headings), default=0),
            "sections": len(sections),
            "chunks": len(chunks),
            "code_blocks": sum(1 for block in blocks if block["kind"] == "code_fence"),
            "unclosed_code_blocks": sum(
                1 for block in blocks if block["kind"] == "code_fence" and block.get("unclosed")
            ),
            "tables": sum(1 for block in blocks if block["kind"] == "table"),
            "api_levels": evidence["api_levels"],
            "version_status": evidence["version_status"],
            "version_evidence_samples": evidence["samples"],
            "has_deprecation_marker": evidence["has_deprecation_marker"],
            "chunking_profile_version": cfg["chunking_profile_version"],
            "snapshot_url": doc_snapshot_url(doc_id, rev_id),
        }

        # 无可索引正文的文档（例如只有标题的存根）不产出切片，
        # 由调用方归入 empty_documents 而非解析失败，避免拉低解析成功率指标。
        return {"documents": [document], "sections": section_rows, "chunks": chunks}
