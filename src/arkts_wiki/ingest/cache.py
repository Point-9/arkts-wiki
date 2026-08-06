"""解析产物缓存（ARCHITECTURE.md §10 P1）。

**缓存键必须覆盖解析结果所依赖的全部输入。** 这一点比看上去容易出错：
解析产物并非只由文件内容决定，它还嵌入了路径派生的标识
（``document_id`` 由 ``repo_path + file_path`` 得出）与快照元信息。

只用 ``blob_oid`` 作键会造成**静默数据损坏**：git 中内容相同的文件共享同一 blob OID，
于是第二个文件会命中第一个文件的缓存，拿到别人的记录，
而它自己的记录彻底消失——总数不变，内容错位，极难发现。

缓存键同样必须包含 ``parser_version`` 与 ``profile_key``，否则解析器或切片规范
升级后会复用陈旧产物，造成“规则已变但内容未重建”的静默不一致（违反 GIT-005）。

缓存的作用是让**重跑**变便宜（崩溃后续跑、调试重放）。增量摄取的范围收敛
由变更集决定（P3），不依赖本缓存。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from typing import Any, Iterable

from ..identity import hash_parts

__all__ = ["CacheKey", "CacheStats", "ParseCache", "NullParseCache"]


@dataclass(frozen=True, slots=True)
class CacheKey:
    parser_id: str
    parser_version: str
    profile_key: str
    blob_oid: str
    scope_key: str = ""

    @classmethod
    def for_file(
        cls,
        parser_id: str,
        parser_version: str,
        profile_key: str,
        *,
        blob_oid: str,
        repo_path: str,
        file_path: str,
        content_key: str,
    ) -> "CacheKey":
        """构造单文件缓存键。

        ``scope_key`` 覆盖路径与快照身份：产物里嵌了由路径派生的标识和快照元信息，
        不纳入键就会让内容相同的不同文件相互串味。
        """
        return cls(
            parser_id,
            parser_version,
            profile_key,
            blob_oid,
            scope_key=hash_parts("scope", repo_path, file_path, content_key, length=24),
        )

    def digest(self) -> str:
        return hash_parts(
            "parsecache",
            self.parser_id,
            self.parser_version,
            self.profile_key,
            self.blob_oid,
            self.scope_key,
            length=40,
        )


@dataclass(slots=True)
class CacheStats:
    hits: int = 0
    misses: int = 0
    writes: int = 0
    errors: int = 0

    @property
    def lookups(self) -> int:
        return self.hits + self.misses

    @property
    def hit_rate(self) -> float | None:
        return round(self.hits / self.lookups, 4) if self.lookups else None

    def to_dict(self) -> dict:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "writes": self.writes,
            "errors": self.errors,
            "hit_rate": self.hit_rate,
        }


class ParseCache:
    """基于文件系统的解析产物缓存。

    采用两级目录分片避免单目录条目过多；写入走临时文件加原子替换，
    保证并发写入或中途失败不会留下半截缓存。
    """

    __slots__ = ("_root", "_stats", "_enabled")

    def __init__(self, root: str, *, enabled: bool = True) -> None:
        self._root = os.path.abspath(root)
        self._stats = CacheStats()
        self._enabled = enabled

    @property
    def root(self) -> str:
        return self._root

    @property
    def stats(self) -> CacheStats:
        return self._stats

    def _path(self, key: CacheKey) -> str:
        digest = key.digest()
        return os.path.join(self._root, key.parser_id, digest[:2], f"{digest}.json")

    def get(self, key: CacheKey) -> dict[str, list[dict]] | None:
        if not self._enabled:
            self._stats.misses += 1
            return None
        path = self._path(key)
        if not os.path.exists(path):
            self._stats.misses += 1
            return None
        try:
            with open(path, encoding="utf-8", errors="surrogatepass") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            # 缓存损坏等同于未命中；不得让缓存问题影响正确性
            self._stats.errors += 1
            self._stats.misses += 1
            return None
        self._stats.hits += 1
        return payload["sections"]

    def put(self, key: CacheKey, sections: dict[str, list[dict]]) -> None:
        if not self._enabled:
            return
        path = self._path(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "key": {
                "parser_id": key.parser_id,
                "parser_version": key.parser_version,
                "profile_key": key.profile_key,
                "blob_oid": key.blob_oid,
            },
            "sections": sections,
        }
        directory = os.path.dirname(path)
        # 必须原样保存：部分上游声明（如 SDK 的 UTF-16 Char 内建类型）含未配对代理项，
        # 普通 UTF-8 编不出来。缓存**不得**在此做净化——净化会让命中缓存与重新解析
        # 产生不同结果，使增量结果不再可信（DAT-023）。surrogatepass 可精确往返。
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", errors="surrogatepass", dir=directory, delete=False, suffix=".tmp"
        )
        try:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            handle.close()
            os.replace(handle.name, path)
            self._stats.writes += 1
        except Exception:  # noqa: BLE001 - 缓存是优化手段，写不进去不应中断摄取
            handle.close()
            try:
                os.unlink(handle.name)
            except OSError:
                pass
            self._stats.errors += 1

    def contains(self, key: CacheKey) -> bool:
        return self._enabled and os.path.exists(self._path(key))

    @staticmethod
    def profile_key(*parts: Any) -> str:
        """把影响解析结果的配置折叠为单一键。

        只应纳入**真正影响输出**的配置项；纳入无关项会导致缓存被无谓失效。
        """
        return hash_parts("profile", *parts, length=16)


class NullParseCache(ParseCache):
    """禁用缓存的实现，用于验证「无缓存与有缓存结果一致」。"""

    def __init__(self) -> None:
        super().__init__(root=os.devnull, enabled=False)

    def put(self, key: CacheKey, sections: dict[str, list[dict]]) -> None:  # noqa: D102
        return

    def contains(self, key: CacheKey) -> bool:  # noqa: D102
        return False


def cacheable_sections(result_sections: Iterable[tuple[str, list[dict]]]) -> dict[str, list[dict]]:
    return {section: list(records) for section, records in result_sections}
