"""PDF 解析器（对应 DAT-004、DAT-021、DAT-022、MAN-002）。

三条由实测确立的规则：

1. **物理页序号与印刷页码必须同时记录**。二者常不相等（ArkTS 规范相差 12 页），
   只给其中一种会让用户定位错位（DAT-021）。

2. **章节归属只能精确到页，需以页内标题文本匹配提升精度**。PDF 书签的目标
   只能定位到页，而单页内可存在多个章节起点（实测同一页上有三个书签），
   因此先取页首生效章节，再用标题文本在页内重定位，并逐切片记录归属方式（DAT-022）。

3. **书签顺序不可排序**。书签的文档顺序本身就是层级嵌套依据，
   按（页, 层级）排序会破坏父子回溯，使章节路径错乱。
"""

from __future__ import annotations

import os
import re
from typing import Any

from ...identity import chunk_id, doc_snapshot_url, document_id, revision_id, section_id
from ..cache import ParseCache
from ..contracts import ParseContext, SnapshotFile
from ..text import normalize_pdf_text, sha256_bytes, sha256_text
from .. import FileParser

__all__ = ["PdfParser"]

# 目录页特征：形如 "3.8 Type Object . . . . . . 32" 的点引导行
_DOT_LEADER_RE = re.compile(r"\.\s*\.\s*\.[\s.]*\d+\s*$")
_TOC_LINE_RATIO = 0.3
_TOC_MIN_LINES = 5


def is_toc_page(text: str) -> bool:
    """目录页不作为正文切片，避免点引导行污染检索结果。"""
    lines = [line for line in text.split("\n") if line.strip()]
    if len(lines) < _TOC_MIN_LINES:
        return False
    hits = sum(1 for line in lines if _DOT_LEADER_RE.search(line))
    return hits / len(lines) >= _TOC_LINE_RATIO


def squash(text: str) -> str:
    return re.sub(r"\W+", "", text).lower()


def flatten_outline(reader) -> list[dict[str, Any]]:
    """展平书签为带层级与标题路径的列表，页码为 1 基。

    刻意不做排序：书签的文档顺序即层级嵌套依据。
    """
    entries: list[dict[str, Any]] = []

    def walk(items, level: int) -> None:
        for item in items:
            if isinstance(item, list):
                walk(item, level + 1)
                continue
            try:
                page_index = reader.get_destination_page_number(item)
            except Exception:  # noqa: BLE001 - 损坏的目标项跳过但不中断
                continue
            title = (getattr(item, "title", None) or "").strip()
            if not title:
                continue
            entries.append({"title": title, "level": level, "page": page_index + 1})

    try:
        walk(reader.outline, 1)
    except Exception:  # noqa: BLE001 - 无大纲或大纲损坏
        return []

    for index, entry in enumerate(entries):
        path = [entry["title"]]
        level = entry["level"]
        for previous in range(index - 1, -1, -1):
            if entries[previous]["level"] < level:
                path.append(entries[previous]["title"])
                level = entries[previous]["level"]
                if level == 1:
                    break
        path.reverse()
        entry["path"] = path
    return entries


def build_pdf_sections(entries: list[dict[str, Any]], total_pages: int) -> list[dict[str, Any]]:
    """把书签大纲转为章节，页区间由相邻书签界定。

    章节终于**下一个起始页不小于自己的书签**前一页：后续书签可能与本节
    同页开始（一页多节），直接取“下一条”会得到结束页小于起始页的倒置区间。
    """
    sections: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        page_end = total_pages
        for later in entries[index + 1 :]:
            if later["page"] > entry["page"]:
                page_end = later["page"] - 1
                break
        sections.append(
            {
                "heading_path": list(entry["path"]),
                "title": entry["title"],
                "level": entry["level"],
                "page_start": entry["page"],
                "page_end": max(page_end, entry["page"]),
            }
        )
    return sections


def section_at_page_start(entries: list[dict[str, Any]], page: int) -> dict[str, Any] | None:
    """该页开始时生效的章节：最后一个起始页严格小于当前页的书签。"""
    found = None
    for entry in entries:
        if entry["page"] < page:
            found = entry
    return found


def split_paragraphs(text: str, hard_max: int) -> list[str]:
    paragraphs = [item.strip() for item in re.split(r"\n\s*\n", text) if item.strip()]
    out: list[str] = []
    for paragraph in paragraphs:
        if len(paragraph) <= hard_max:
            out.append(paragraph)
            continue
        buffer: list[str] = []
        for line in paragraph.split("\n"):
            candidate = "\n".join(buffer + [line])
            if buffer and len(candidate) > hard_max:
                out.append("\n".join(buffer))
                buffer = [line]
            else:
                buffer.append(line)
        if buffer:
            out.append("\n".join(buffer))
    return out


class PdfParser(FileParser):
    parser_id = "pdf"
    parser_version = "1.0.0"
    accepts_categories = frozenset({"pdf"})
    accepts_roles = frozenset({"document"})

    def __init__(self, cache: ParseCache | None = None) -> None:
        super().__init__(cache)

    def profile_key(self, ctx: ParseContext) -> str:
        # 抽取库版本会影响文本抽取结果，必须参与缓存键
        import pypdf

        chunking = ctx.profile("chunking")
        return ParseCache.profile_key(
            self.parser_id, chunking["chunking_profile_version"], f"pypdf={pypdf.__version__}"
        )

    def parse_file(self, ctx: ParseContext, file: SnapshotFile, abs_path: str) -> dict[str, list[dict]]:
        from pypdf import PdfReader

        cfg = ctx.profile("chunking")
        snapshot = ctx.snapshot
        reader = PdfReader(abs_path)
        encrypted = bool(getattr(reader, "is_encrypted", False))
        outline = flatten_outline(reader)

        try:
            page_labels = list(reader.page_labels)
        except Exception:  # noqa: BLE001 - 无页标签时回退
            page_labels = []

        pages: list[dict[str, Any]] = []
        empty_pages: list[int] = []
        for index, page in enumerate(reader.pages):
            try:
                raw_text = page.extract_text() or ""
            except Exception as exc:  # noqa: BLE001 - 单页失败记录后继续
                empty_pages.append(index + 1)
                pages.append({"page": index + 1, "text": "", "toc": False, "error": str(exc)})
                continue
            text = normalize_pdf_text(raw_text)
            if not text:
                empty_pages.append(index + 1)
            pages.append({"page": index + 1, "text": text, "toc": is_toc_page(text)})

        total_chars = sum(len(item["text"]) for item in pages)
        doc_id = document_id(snapshot.repo_path, file.path)
        rev_id = revision_id(doc_id, file.blob_oid or "")

        if total_chars == 0:
            # 无可提取正文即判定为扫描件，进入人工处理清单等待 OCR（MAN-013 为 P1）
            return {
                "deferred": [
                    {
                        "stage": f"parse:{self.parser_id}",
                        "item_id": file.path,
                        "reason": "no_extractable_text",
                        "pages": len(pages),
                    }
                ]
            }

        metadata_title = ""
        try:
            metadata_title = (getattr(reader.metadata, "title", None) or "").strip()
        except Exception:  # noqa: BLE001 - 元数据损坏时回退到文件名
            metadata_title = ""
        document_title = metadata_title or os.path.splitext(os.path.basename(file.path))[0]

        chunks: list[dict] = []
        index = 0
        buffer: list[dict[str, Any]] = []
        buffer_len = 0
        buffer_section: tuple[tuple[str, ...], str | None, str] | None = None

        def flush() -> None:
            nonlocal buffer, buffer_len, buffer_section, index
            if not buffer:
                return
            text = "\n\n".join(unit["text"] for unit in buffer)
            normalized = normalize_pdf_text(text)
            if not normalized:
                buffer, buffer_len, buffer_section = [], 0, None
                return
            heading_path = list(buffer_section[0]) if buffer_section else []
            section_title = buffer_section[1] if buffer_section else None
            attribution = buffer_section[2] if buffer_section else "none"
            page_start = min(unit["page"] for unit in buffer)
            page_end = max(unit["page"] for unit in buffer)
            label_start = page_labels[page_start - 1] if len(page_labels) >= page_start else None
            label_end = page_labels[page_end - 1] if len(page_labels) >= page_end else None
            heading_prefix = " > ".join(heading_path)
            embed_text = (
                f"{document_title}\n{heading_prefix}\n{text}" if heading_prefix else f"{document_title}\n{text}"
            )
            embed_limit = cfg.get("embed_text_max_chars")
            embed_truncated = bool(embed_limit and len(embed_text) > embed_limit)
            if embed_truncated:
                embed_text = embed_text[:embed_limit]
            content_hash = sha256_text(normalized)

            chunks.append(
                {
                    "schema_version": 1,
                    "chunk_id": chunk_id(doc_id, heading_path, index, content_hash),
                    "document_id": doc_id,
                    "revision_id": rev_id,
                    "snapshot_id": snapshot.snapshot_id,
                    "repo_path": snapshot.repo_path,
                    "commit": snapshot.commit,
                    "content_digest": snapshot.content_digest,
                    "file_path": file.path,
                    "chunk_index": index,
                    "heading_path": heading_path,
                    "section_title": section_title,
                    "section_attribution": attribution,
                    "text": text,
                    "embed_text": embed_text,
                    "content_hash": content_hash,
                    "chars": len(text),
                    "page_start": page_start,
                    "page_end": page_end,
                    "page_label_start": label_start,
                    "page_label_end": label_end,
                    "locator": f"p.{page_start}" if page_start == page_end else f"p.{page_start}-{page_end}",
                    "printed_locator": (
                        None
                        if label_start is None
                        else (f"p.{label_start}" if label_start == label_end else f"p.{label_start}-{label_end}")
                    ),
                    "front_matter": not heading_path,
                    "embed_truncated": embed_truncated,
                    "oversized": len(text) > cfg["hard_max_chars"],
                    "language": "en",
                    "authority_level": snapshot.authority_level,
                    "lifecycle_state": snapshot.lifecycle_state,
                    "arkts_language_version": snapshot.arkts_language_version,
                    "corpus_dialect": snapshot.corpus_dialect,
                    "chunking_profile_version": cfg["chunking_profile_version"],
                    "source_format": "pdf",
                    "snapshot_url": doc_snapshot_url(doc_id, rev_id),
                }
            )
            index += 1
            buffer, buffer_len, buffer_section = [], 0, None

        toc_pages = [item["page"] for item in pages if item["toc"]]
        matched_headings = 0
        unmatched_headings = 0

        for page in pages:
            if not page["text"] or page["toc"]:
                continue
            paragraphs = split_paragraphs(page["text"], cfg["hard_max_chars"])
            starts = [entry for entry in outline if entry["page"] == page["page"]]

            assignment: dict[int, dict[str, Any]] = {}
            cursor = 0
            for entry in starts:
                key = squash(entry["title"])
                hit = None
                if key:
                    for position in range(cursor, len(paragraphs)):
                        head = squash(paragraphs[position])[:400]
                        if head.startswith(key) or key in head:
                            hit = position
                            break
                if hit is None:
                    unmatched_headings += 1
                    continue
                assignment[hit] = entry
                cursor = hit + 1
                matched_headings += 1

            at_start = section_at_page_start(outline, page["page"])
            current: tuple[tuple[str, ...], str | None, str] = (
                (tuple(at_start["path"]), at_start["title"], "page_start") if at_start else ((), None, "none")
            )

            for position, paragraph in enumerate(paragraphs):
                if position in assignment:
                    entry = assignment[position]
                    current = (tuple(entry["path"]), entry["title"], "bookmark_text_match")
                # 章节切换必须切断，保证切片不跨章节
                if buffer and buffer_section != current:
                    flush()
                if buffer and buffer_len >= cfg["min_chars"] and buffer_len + len(paragraph) > cfg["target_max_chars"]:
                    flush()
                buffer_section = current
                buffer.append({"page": page["page"], "text": paragraph})
                buffer_len += len(paragraph) + 2
                if buffer_len >= cfg["hard_max_chars"]:
                    flush()
        flush()

        with open(abs_path, "rb") as handle:
            raw_bytes = handle.read()

        document = {
            "schema_version": 1,
            "document_id": doc_id,
            "revision_id": rev_id,
            "snapshot_id": snapshot.snapshot_id,
            "repo_path": snapshot.repo_path,
            "content_digest": snapshot.content_digest,
            "upstream_url": snapshot.upstream_url,
            "upstream_url_status": snapshot.upstream_url_status,
            "file_path": file.path,
            "blob_oid": file.blob_oid,
            "title": document_title,
            "language": "en",
            "doc_type": "reference",
            "source_format": "pdf",
            "authority_level": snapshot.authority_level,
            "lifecycle_state": snapshot.lifecycle_state,
            "arkts_language_version": snapshot.arkts_language_version,
            "corpus_dialect": snapshot.corpus_dialect,
            "raw_hash": sha256_bytes(raw_bytes),
            "normalized_hash": sha256_text(normalize_pdf_text("\n".join(item["text"] for item in pages))),
            "bytes": len(raw_bytes),
            "pages": len(pages),
            "pages_without_text": len(empty_pages),
            "toc_pages_skipped": len(toc_pages),
            "toc_page_samples": toc_pages[:20],
            "empty_page_samples": empty_pages[:20],
            "extractable": True,
            "encrypted": encrypted,
            "outline_entries": len(outline),
            "headings_matched_in_text": matched_headings,
            "headings_unmatched_in_text": unmatched_headings,
            "has_page_labels": bool(page_labels),
            "chars": total_chars,
            "chars_per_page": round(total_chars / len(pages), 1) if pages else 0,
            "chunks": len(chunks),
            "version_status": "source_inferred",
            "chunking_profile_version": cfg["chunking_profile_version"],
            "snapshot_url": doc_snapshot_url(doc_id, rev_id),
        }

        section_rows = [
            {
                "schema_version": 1,
                "section_id": section_id(doc_id, section["heading_path"], position),
                "document_id": doc_id,
                "revision_id": rev_id,
                "snapshot_id": snapshot.snapshot_id,
                "file_path": file.path,
                "section_index": position,
                "heading_path": section["heading_path"],
                "title": section["title"],
                "level": section["level"],
                "page_start": section["page_start"],
                "page_end": section["page_end"],
            }
            for position, section in enumerate(build_pdf_sections(outline, len(pages)))
        ]
        return {"documents": [document], "sections": section_rows, "chunks": chunks}
