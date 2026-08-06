"""文本规范化（服务于内容哈希与去重，对应 DAT-008）。

Markdown 与 PDF 采用**不同的**规范化规则，二者不可互换：

* Markdown 保留行内空白（缩进承载列表与代码语义），只去行尾空白；
* PDF 提取文本的行内空白由排版引擎决定，同一段文字在不同抽取路径下
  空白数量可能不同，因此必须折叠行内空白，否则内容哈希不稳定。

规范化结果直接决定 ``normalized_hash`` 与 ``content_hash``，进而决定去重与
增量判定，任何改动都会使既有内容哈希失效。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

__all__ = [
    "json_line",
    "normalize_markdown_text",
    "normalize_pdf_text",
    "sha256_text",
    "sha256_bytes",
    "split_lines",
]


def json_line(record: Any) -> bytes:
    """把一条记录序列化为可安全落盘的 JSONL 字节串。

    默认不转义非 ASCII，使中文产物保持可读且紧凑。但部分上游声明
    （如 SDK 的 UTF-16 Char 内建类型）含**未配对代理项**，UTF-8 编不出来。
    此时退回 ASCII 转义：``\\ud800`` 形式是合法 JSON，``json.loads`` 可精确还原，
    且与旧 Node 脚本的 ``JSON.stringify`` 行为一致，新旧产物可直接比对。

    宁可逐条回退也不全局开 ``ensure_ascii``：后者会把全部中文转义，
    产物体积膀胀且人工排查时完全不可读。
    """
    text = json.dumps(record, ensure_ascii=False, sort_keys=True)
    try:
        return text.encode("utf-8") + b"\n"
    except UnicodeEncodeError:
        return json.dumps(record, ensure_ascii=True, sort_keys=True).encode("ascii") + b"\n"

_WHITESPACE_RE = re.compile(r"[ \t\u00a0]+")


def split_lines(text: str) -> list[str]:
    """统一换行后按行切分，保证跨平台产出一致。"""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _collapse_blank_runs(lines: list[str]) -> str:
    out: list[str] = []
    blank = False
    for line in lines:
        if line == "":
            if blank:
                continue
            blank = True
        else:
            blank = False
        out.append(line)
    return "\n".join(out).strip()


def normalize_markdown_text(text: str) -> str:
    return _collapse_blank_runs([line.rstrip() for line in split_lines(text)])


def normalize_pdf_text(text: str) -> str:
    return _collapse_blank_runs([_WHITESPACE_RE.sub(" ", line).strip() for line in text.split("\n")])


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    """原始字节哈希，用于 ``raw_hash``（与规范化哈希互补，见 DAT-008）。"""
    return hashlib.sha256(data).hexdigest()
