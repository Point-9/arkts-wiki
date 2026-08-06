"""切片规范的实现（对应 DAT-014 / DAT-014a / DAT-015）。

三条经实测确定的规则，改动任一条都会改变全部切片边界：

1. **原子块不得被截断**。代码块、表格、HTML 块超过目标长度时整块成片；
   超过原子硬上限时按**结构边界**切分（表格按行并重复表头、代码块按行并补齐围栏），
   使每段仍是完整可渲染结构。实测存在单行即达 144,095 字符的表格行，
   此时无法在不截断的前提下继续切分，只能保留完整正文而仅截断检索文本。

2. **缓冲区未达 min_chars 时不得提前切断**。否则形如 ``**Procedure**`` 的
   短前导块会在遇到大代码块时被孤立成十余字符的无用切片。

3. **重叠只作用于检索文本**。正文 ``text`` 与行号区间必须保持精确，
   否则来源定位（SEA-007）失效。
"""

from __future__ import annotations

from typing import Any

__all__ = ["split_text_block", "split_atomic_block", "pack_chunks"]


def split_text_block(block: dict[str, Any], hard_max: int) -> list[dict[str, Any]]:
    """文本块按行边界切分，保持行号准确。单行超限时不再细分。"""
    text = block["text"]
    if len(text) <= hard_max:
        return [block]

    lines = text.split("\n")
    parts: list[dict[str, Any]] = []
    buffer: list[str] = []
    start_line = block["start"]
    cursor = block["start"]

    for line in lines:
        candidate = "\n".join(buffer + [line])
        if buffer and len(candidate) > hard_max:
            parts.append({**block, "text": "\n".join(buffer), "start": start_line, "end": cursor - 1})
            buffer = [line]
            start_line = cursor
        else:
            buffer.append(line)
        cursor += 1

    if buffer:
        parts.append({**block, "text": "\n".join(buffer), "start": start_line, "end": cursor - 1})
    return parts


def split_atomic_block(block: dict[str, Any], cap: int) -> list[dict[str, Any]]:
    """原子块超过硬上限时按结构边界切分，任何单行都不被截断。"""
    text = block["text"]
    if len(text) <= cap:
        return [block]

    lines = text.split("\n")
    closing = "```"

    if block["kind"] == "table":
        header = lines[:2]
        body = lines[2:]
        body_start = block["start"] + 2
        header_text = "\n".join(header)
    elif block["kind"] == "code_fence":
        opening = lines[0]
        closing = lines[-1] if len(lines) > 1 else "```"
        body = lines[1:-1] if len(lines) > 2 else lines[1:]
        body_start = block["start"] + 1
        header_text = opening
    else:
        body = lines
        body_start = block["start"]
        header_text = ""

    parts: list[dict[str, Any]] = []
    buffer: list[str] = []
    start_line = body_start
    cursor = body_start

    def emit() -> None:
        if not buffer:
            return
        if block["kind"] == "table":
            text_out = "\n".join([header_text, *buffer])
        elif block["kind"] == "code_fence":
            text_out = "\n".join([header_text, *buffer, closing])
        else:
            text_out = "\n".join(buffer)
        parts.append({**block, "text": text_out, "start": start_line, "end": cursor - 1, "atomic_split": True})

    for line in body:
        projected = sum(len(item) + 1 for item in buffer) + len(line) + len(header_text)
        if buffer and projected > cap:
            emit()
            buffer = []
            start_line = cursor
        buffer.append(line)
        cursor += 1
    emit()

    return parts or [block]


def pack_chunks(section: dict[str, Any], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """把一个标题节内的块贪心装填为切片。"""
    atomic = set(cfg["atomic_block_kinds"])
    cap = cfg.get("atomic_hard_cap_chars", cfg["hard_max_chars"] * 5)

    units: list[dict[str, Any]] = []
    for block in section["blocks"]:
        if block["kind"] in atomic:
            units.extend(split_atomic_block(block, cap))
        else:
            units.extend(split_text_block(block, cfg["hard_max_chars"]))

    chunks: list[dict[str, Any]] = []
    buffer: list[dict[str, Any]] = []
    buffer_len = 0

    def flush() -> None:
        nonlocal buffer, buffer_len
        if not buffer:
            return
        text = "\n\n".join(unit["text"] for unit in buffer)
        chunks.append(
            {
                "text": text,
                "line_start": min(unit["start"] for unit in buffer),
                "line_end": max(unit["end"] for unit in buffer),
                "block_kinds": sorted({unit["kind"] for unit in buffer}),
                "oversized": len(text) > cfg["hard_max_chars"],
                "atomic_split": any(unit.get("atomic_split") for unit in buffer),
                "code_langs": sorted(
                    {
                        unit.get("info", "").split()[0]
                        for unit in buffer
                        if unit["kind"] == "code_fence" and unit.get("info")
                    }
                ),
            }
        )
        buffer = []
        buffer_len = 0

    for unit in units:
        size = len(unit["text"])
        # 仅当已积累到 min_chars 才允许提前切断，避免短标签块被孤立
        if buffer and buffer_len >= cfg["min_chars"] and buffer_len + size > cfg["target_max_chars"]:
            flush()
        buffer.append(unit)
        buffer_len += size + 2
        if buffer_len >= cfg["hard_max_chars"]:
            flush()
    flush()

    if len(chunks) >= 2 and len(chunks[-1]["text"]) < cfg["min_chars"]:
        merged = chunks[-2]["text"] + "\n\n" + chunks[-1]["text"]
        if len(merged) <= cfg["hard_max_chars"]:
            last = chunks.pop()
            previous = chunks[-1]
            previous["text"] = merged
            previous["line_end"] = max(previous["line_end"], last["line_end"])
            previous["block_kinds"] = sorted(set(previous["block_kinds"]) | set(last["block_kinds"]))
            previous["code_langs"] = sorted(set(previous["code_langs"]) | set(last["code_langs"]))
            previous["atomic_split"] = previous.get("atomic_split") or last.get("atomic_split")

    return chunks
