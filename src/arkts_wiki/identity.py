"""标识与哈希的唯一实现（ARCHITECTURE.md §4.2）。

本模块是系统内所有稳定标识的唯一来源。任何新增标识必须在此定义，
禁止在其他模块中另行实现哈希逻辑。

两条经实测确认的强制规则：

1. **哈希输入必须做确定性转义。** 上游声明文件中存在未配对的 UTF-16 代理项字符，
   直接对字符串做哈希时，不同的代理项会被统一替换为 U+FFFD，导致不同符号得到
   相同标识并在入库时相互覆盖。本模块使用 ``json.dumps(..., ensure_ascii=True)``
   将输入规范化为纯 ASCII，代理项被转义为 ``\\udXXX`` 字面量，从而保持可区分。

2. **同一作用域内的重复标识键必须追加出现序号。** 重载签名共享
   ``qualified_name`` 与 ``kind``（实测仅 ArkUI 范围内就有 874 组重载、
   涉及 1,847 个符号），同一文件内不同类的同名方法亦然。若不追加序号，
   这些相互独立的 API 事实会在入库时被主键覆盖而丢失。
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Iterable

__all__ = [
    "IDENTITY_VERSION",
    "hash_parts",
    "OccurrenceCounter",
    "document_id",
    "revision_id",
    "chunk_id",
    "symbol_id",
    "relation_id",
    "cluster_id",
    "exclusion_id",
    "snapshot_id",
    "idempotency_key",
    "doc_snapshot_url",
    "chunk_snapshot_url",
    "symbol_snapshot_url",
]

# 变更本模块的哈希构成或长度必须提升版本，并触发全量重建与评测集重跑。
IDENTITY_VERSION = "identity-1.0.0"

_ID_LENGTH = 24
_DIGEST_LENGTH = 64


def _normalize(part: object) -> str:
    if part is None:
        return "\u0000null"
    if isinstance(part, bool):
        return "true" if part else "false"
    if isinstance(part, (int, float)):
        return repr(part)
    if isinstance(part, (list, tuple)):
        return "\u0001".join(_normalize(item) for item in part)
    return str(part)


def hash_parts(*parts: object, length: int = _DIGEST_LENGTH) -> str:
    """对任意组成部分做确定性哈希。

    输入先规范化为字符串列表，再以 ``ensure_ascii=True`` 序列化为纯 ASCII。
    这保证了未配对代理项等非法 UTF-8 序列被转义而非替换，不同输入不会碰撞。
    """
    payload = json.dumps(
        [_normalize(part) for part in parts],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("ascii")).hexdigest()
    return digest[:length]


class OccurrenceCounter:
    """在一个作用域内为重复的标识键分配稳定的出现序号。

    使用方式是每个作用域（通常是单个文件）创建一个实例，按解析顺序调用。
    序号只依赖出现顺序，因此在内容不变时可重现；内容变化导致顺序变化时，
    受影响符号的标识随之变化，这是预期行为。
    """

    __slots__ = ("_seen",)

    def __init__(self) -> None:
        self._seen: Counter[tuple] = Counter()

    def next_suffix(self, *key: object) -> str:
        normalized = tuple(_normalize(item) for item in key)
        index = self._seen[normalized]
        self._seen[normalized] += 1
        return "" if index == 0 else f"#{index}"

    def total(self) -> int:
        return sum(self._seen.values())

    def duplicates(self) -> int:
        return sum(count - 1 for count in self._seen.values() if count > 1)


def document_id(repo_path: str, file_path: str) -> str:
    return hash_parts("doc", repo_path, file_path, length=_ID_LENGTH)


def revision_id(doc_id: str, blob_oid: str) -> str:
    return hash_parts("rev", doc_id, blob_oid, length=_ID_LENGTH)


def chunk_id(doc_id: str, heading_path: Iterable[str], chunk_index: int, text_hash: str) -> str:
    return hash_parts("chunk", doc_id, list(heading_path), chunk_index, text_hash, length=_ID_LENGTH)


def section_id(doc_id: str, heading_path: Iterable[str], section_index: int) -> str:
    """章节标识。

    必须纳入序号：同一文档内完全相同的标题路径可能出现多次
    （例如多个同名的“示例”子节），不区分会让它们在入库时相互覆盖。
    """
    return hash_parts("section", doc_id, list(heading_path), section_index, length=_ID_LENGTH)


def symbol_id(
    repo_path: str,
    file_path: str,
    scope: str | None,
    name: str,
    kind: str,
    suffix: str = "",
) -> str:
    """符号标识。

    ``scope`` 对声明文件为 ``qualified_name`` 的父级路径，对工程代码为所属类名；
    ``suffix`` 由 :class:`OccurrenceCounter` 提供，用于区分重载与同名符号。
    """
    return hash_parts("sym", repo_path, file_path, scope or "", name, kind, suffix, length=_ID_LENGTH)


def relation_id(kind: str, source: str, target: str) -> str:
    return hash_parts("rel", kind, source, target, length=_ID_LENGTH)


def cluster_id(kind: str, key: str) -> str:
    return hash_parts("cluster", kind, key, length=_ID_LENGTH)


def exclusion_id(scope: str, repo_path: str, relative_path: str | None) -> str:
    return hash_parts("excl", scope, repo_path, relative_path or "", length=_ID_LENGTH)


def snapshot_id(source_id: str, commit_or_digest: str) -> str:
    """快照标识保持人类可读，便于目录定位与人工核对。"""
    return f"{source_id}__{commit_or_digest[:12]}"


def idempotency_key(repo_path: str, target_ref: str, rules_fingerprint: str) -> str:
    """同步任务幂等键（GIT-009）。"""
    return hash_parts("job", repo_path, target_ref, rules_fingerprint, length=_ID_LENGTH)


def doc_snapshot_url(doc_id: str, rev_id: str) -> str:
    return f"/doc/{doc_id}@{rev_id}"


def chunk_snapshot_url(doc_id: str, rev_id: str, chunk: str) -> str:
    return f"/doc/{doc_id}@{rev_id}#chunk-{chunk}"


def symbol_snapshot_url(sym_id: str) -> str:
    return f"/symbol/{sym_id}"
