"""Markdown 块扫描与章节化（对应 DAT-003）。

按行扫描而非依赖第三方 Markdown 解析库，原因是本系统只需要**结构边界**
（标题层级、代码块、表格、HTML 块的起止与行号），不需要渲染语义；
而行号必须绝对精确，因为它直接决定检索结果的来源定位（SEA-007）。

块的完整性是切片规范的前提：代码块、表格与 HTML 块被识别为原子块后，
切片阶段才有可能保证它们不被截断（DAT-014）。
"""

from __future__ import annotations

import re
from typing import Any

__all__ = ["HEADING_RE", "scan_blocks", "build_sections"]

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_OPEN_RE = re.compile(r"^(\s{0,3})(`{3,}|~{3,})(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:\-]*-[\s:\-|]*\|?\s*$")
_HTML_OPEN_RE = re.compile(r"^\s{0,3}<(/?[A-Za-z][A-Za-z0-9-]*)")


def scan_blocks(lines: list[str]) -> list[dict[str, Any]]:
    """把行序列扫描为块序列。

    行号为 1 基且闭区间，与源文件严格对应。
    未闭合的代码围栏会一直延伸到文件末尾并标记 ``unclosed``，
    该情况必须被记录而非静默修正，否则上游文档缺陷会被掩盖。
    """
    blocks: list[dict[str, Any]] = []
    index = 0
    total = len(lines)

    while index < total:
        line = lines[index]

        fence = _FENCE_OPEN_RE.match(line)
        if fence:
            marker = fence.group(2)
            info = fence.group(3).strip()
            start = index
            index += 1
            closed = False
            while index < total:
                candidate = lines[index].strip()
                if candidate.startswith(marker[0] * len(marker)) and set(candidate) <= {marker[0]}:
                    index += 1
                    closed = True
                    break
                index += 1
            blocks.append(
                {
                    "kind": "code_fence",
                    "start": start + 1,
                    "end": index,
                    "text": "\n".join(lines[start:index]),
                    "info": info,
                    "unclosed": not closed,
                }
            )
            continue

        heading = HEADING_RE.match(line)
        if heading:
            blocks.append(
                {
                    "kind": "heading",
                    "start": index + 1,
                    "end": index + 1,
                    "text": line,
                    "level": len(heading.group(1)),
                    "title": heading.group(2).strip(),
                }
            )
            index += 1
            continue

        if line.strip() == "":
            index += 1
            continue

        if "|" in line and index + 1 < total and _TABLE_SEP_RE.match(lines[index + 1]) and "|" in lines[index + 1]:
            start = index
            index += 2
            while index < total and lines[index].strip() != "" and "|" in lines[index]:
                index += 1
            blocks.append(
                {"kind": "table", "start": start + 1, "end": index, "text": "\n".join(lines[start:index])}
            )
            continue

        if _HTML_OPEN_RE.match(line) and not line.lstrip().startswith("<!--"):
            start = index
            while index < total and lines[index].strip() != "":
                index += 1
            blocks.append(
                {"kind": "html", "start": start + 1, "end": index, "text": "\n".join(lines[start:index])}
            )
            continue

        start = index
        while index < total:
            nxt = lines[index]
            if nxt.strip() == "":
                break
            if index > start and (HEADING_RE.match(nxt) or _FENCE_OPEN_RE.match(nxt)):
                break
            index += 1
        blocks.append({"kind": "text", "start": start + 1, "end": index, "text": "\n".join(lines[start:index])})

    return blocks


def build_sections(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按标题层级组织章节。

    标题路径保留完整层级链，使脱离上下文的切片仍可被正确理解与召回。
    首个标题之前的内容自成一节，标题路径为空。
    """
    sections: list[dict[str, Any]] = []
    stack: list[tuple[int, str]] = []
    current: dict[str, Any] = {
        "heading_path": [],
        "level": 0,
        "title": None,
        "blocks": [],
        "heading_line": None,
    }

    for block in blocks:
        if block["kind"] == "heading":
            if current["blocks"] or current["title"] is not None:
                sections.append(current)
            while stack and stack[-1][0] >= block["level"]:
                stack.pop()
            stack.append((block["level"], block["title"]))
            current = {
                "heading_path": [title for _, title in stack],
                "level": block["level"],
                "title": block["title"],
                "blocks": [],
                "heading_line": block["start"],
            }
        else:
            current["blocks"].append(block)

    if current["blocks"] or current["title"] is not None:
        sections.append(current)
    return sections
