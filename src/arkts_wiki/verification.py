"""行为不变式的内容指纹（ARCHITECTURE.md §9）。

用途：在重构过程中证明「解析行为未改变」。

为什么不能直接用 `knowledge_digest`：该摘要包含 `document_id`、`chunk_id`、
`symbol_id` 等派生标识，而标识的哈希实现本身是可以被改进的（例如为消除
未配对代理项造成的碰撞而改变序列化方式）。标识变化并不意味着行为变化，
用它做重构安全网会产生假阳性，并诱导为了让摘要不变而保留已知缺陷。

内容指纹只覆盖「解析行为的直接产物」：内容哈希、切分边界、定位区间、
符号事实与关系事实，**不含任何派生标识、时间戳与运行环境信息**。
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
from collections import Counter
from typing import Iterable, Iterator

__all__ = [
    "FINGERPRINT_VERSION",
    "ContentFingerprint",
    "fingerprint_records",
    "fingerprint_parsed_root",
]

# 变更参与指纹的字段集合必须提升版本，并重新确立基准值。
FINGERPRINT_VERSION = "content-fingerprint-1.0.0"

# 每类记录参与指纹的字段。选取原则：
#   * 必须是解析行为的直接产物
#   * 不得包含派生标识（*_id）、时间戳、快照目录等与行为无关的信息
#   * 定位信息必须纳入，否则切分边界变化不会被发现
_DOCUMENT_FIELDS = (
    "repo_path",
    "file_path",
    "title",
    "language",
    "doc_type",
    "normalized_hash",
    "chunks",
    "version_status",
)
_CHUNK_FIELDS = (
    "repo_path",
    "file_path",
    "chunk_index",
    "content_hash",
    "chars",
    "line_start",
    "line_end",
    "page_start",
    "page_end",
    "heading_path",
)
_SYMBOL_FIELDS = (
    "repo_path",
    "file_path",
    "kind",
    "name",
    "qualified_name",
    "since",
    "line_start",
    "line_end",
    "extraction_mode",
    "symbol_confidence",
)
_RELATION_FIELDS = ("kind", "source", "target", "confidence")

_SECTIONS = (
    ("documents", _DOCUMENT_FIELDS),
    ("chunks", _CHUNK_FIELDS),
    ("symbols", _SYMBOL_FIELDS),
    ("relations", _RELATION_FIELDS),
)


class ContentFingerprint:
    """按类别累积记录并产出与实现无关的内容指纹。"""

    __slots__ = ("_lines", "_counts")

    def __init__(self) -> None:
        self._lines: dict[str, list[str]] = {name: [] for name, _ in _SECTIONS}
        self._counts: Counter[str] = Counter()

    def add(self, section: str, record: dict) -> None:
        fields = dict(_SECTIONS).get(section)
        if fields is None:
            raise KeyError(f"未知的指纹类别: {section}")
        self._lines[section].append(_render(record, fields))
        self._counts[section] += 1

    def extend(self, section: str, records: Iterable[dict]) -> None:
        for record in records:
            self.add(section, record)

    @property
    def counts(self) -> dict[str, int]:
        return dict(self._counts)

    def digest(self) -> str:
        hasher = hashlib.sha256()
        hasher.update(FINGERPRINT_VERSION.encode("ascii"))
        for section, _ in _SECTIONS:
            hasher.update(f"\n[{section}]\n".encode("ascii"))
            for line in sorted(self._lines[section]):
                hasher.update(line.encode("utf-8", "surrogatepass"))
                hasher.update(b"\n")
        return hasher.hexdigest()

    def section_digests(self) -> dict[str, str]:
        """分类别摘要，便于在不一致时快速定位是哪一类记录发生了变化。"""
        result: dict[str, str] = {}
        for section, _ in _SECTIONS:
            hasher = hashlib.sha256()
            for line in sorted(self._lines[section]):
                hasher.update(line.encode("utf-8", "surrogatepass"))
                hasher.update(b"\n")
            result[section] = hasher.hexdigest()
        return result

    def to_report(self) -> dict:
        return {
            "fingerprint_version": FINGERPRINT_VERSION,
            "digest": self.digest(),
            "section_digests": self.section_digests(),
            "counts": self.counts,
        }


def _render(record: dict, fields: tuple[str, ...]) -> str:
    parts: list[str] = []
    for field in fields:
        value = record.get(field)
        if isinstance(value, (list, tuple)):
            rendered = "\u0001".join(str(item) for item in value)
        elif isinstance(value, float):
            # 浮点直接 str 化会因表示差异产生假阳性，统一定点化
            rendered = f"{value:.6f}"
        elif value is None:
            rendered = "\u0000"
        else:
            rendered = str(value)
        parts.append(f"{field}={rendered}")
    return "\u001f".join(parts)


def fingerprint_records(
    *,
    documents: Iterable[dict] = (),
    chunks: Iterable[dict] = (),
    symbols: Iterable[dict] = (),
    relations: Iterable[dict] = (),
) -> ContentFingerprint:
    fingerprint = ContentFingerprint()
    fingerprint.extend("documents", documents)
    fingerprint.extend("chunks", chunks)
    fingerprint.extend("symbols", symbols)
    fingerprint.extend("relations", relations)
    return fingerprint


def _iter_jsonl(path: str) -> Iterator[dict]:
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


# 产物文件名 -> 指纹类别
_ARTIFACT_SECTIONS = {
    "documents.jsonl": "documents",
    "chunks.jsonl": "chunks",
    "symbols.jsonl": "symbols",
    "ets_symbols.jsonl": "symbols",
    "relations.jsonl": "relations",
}


def fingerprint_parsed_root(parsed_root: str) -> ContentFingerprint:
    """从解析产物目录计算内容指纹。

    同时适用于重构前的脚本产物与重构后的管线产物，二者应得到相同指纹。
    """
    fingerprint = ContentFingerprint()
    for name, section in sorted(_ARTIFACT_SECTIONS.items()):
        for path in sorted(glob.glob(os.path.join(parsed_root, "*", name))):
            fingerprint.extend(section, _iter_jsonl(path))
    return fingerprint
