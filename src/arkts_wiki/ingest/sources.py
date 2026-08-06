"""快照来源读取器（L1 → L2 边界）。

git 镜像与只读文件目录是两种来源，但**入库判定、统计、物化与快照落盘完全相同**。
重构前这两条路径各写一遍，约六成代码重复，两边的判定逻辑已经开始漂移
（文件来源没有应用文档级排除，也没有补齐 ``arkts_language_version``/``config_role``）。

因此把差异收敛为一个很窄的接口：如何枚举条目、如何得到内容标识、如何读内容、
以及快照标识取自什么。其余一律由 :mod:`arkts_wiki.ingest.snapshot` 统一处理。
"""

from __future__ import annotations

import hashlib
import os
from abc import ABC, abstractmethod
from contextlib import contextmanager
from typing import Iterator

from ..safety import PathSafety
from ..sync import gitmirror

__all__ = ["SourceEntry", "SourceReader", "GitMirrorSource", "FileTreeSource", "SourceUnavailable"]


class SourceUnavailable(RuntimeError):
    """来源不存在或不可读；属于可预期状况，由编排层记录后跳过。"""


class SourceEntry:
    """来源中的一个条目。``blob_oid`` 可能延后计算（文件来源需读内容才知道）。"""

    __slots__ = ("path", "mode", "size", "blob_oid", "_origin")

    def __init__(
        self,
        path: str,
        mode: str,
        size: int | None,
        blob_oid: str | None = None,
        origin: str | None = None,
    ) -> None:
        self.path = path
        self.mode = mode
        self.size = size
        self.blob_oid = blob_oid
        self._origin = origin

    @property
    def origin(self) -> str | None:
        return self._origin


class SourceReader(ABC):
    """快照来源的读取接口。"""

    source_kind: str

    @abstractmethod
    def entries(self) -> list[SourceEntry]:
        """按路径升序枚举全部条目。"""

    @abstractmethod
    def blob_oid(self, entry: SourceEntry) -> str:
        """返回条目的内容标识；只对判定为入库的条目调用。"""

    @abstractmethod
    def open(self) -> "AbstractContentReader":
        """打开内容读取会话（上下文管理器）。"""

    @abstractmethod
    def describe(self) -> dict:
        """来源特有的快照元数据。"""

    @abstractmethod
    def snapshot_suffix(self, manifest_digest: str) -> str:
        """快照标识的后缀部分。"""


class AbstractContentReader(ABC):
    @abstractmethod
    def read(self, entry: SourceEntry) -> bytes: ...

    def close(self) -> None:  # pragma: no cover - 默认无需清理
        pass

    def __enter__(self) -> "AbstractContentReader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class GitMirrorSource(SourceReader):
    """从裸镜像的固定 commit 读取。快照标识由 commit 决定。"""

    source_kind = "git"

    def __init__(self, mirror_path: str, ref: str = "HEAD") -> None:
        if not os.path.isdir(mirror_path):
            raise SourceUnavailable(f"镜像不存在: {mirror_path}")
        self._mirror = mirror_path
        self._ref = ref
        self._commit = gitmirror.resolve_commit(mirror_path, ref)
        self._meta = gitmirror.commit_meta(mirror_path, self._commit)

    @property
    def commit(self) -> str:
        return self._commit

    def entries(self) -> list[SourceEntry]:
        return [
            SourceEntry(path=item["path"], mode=item["mode"], size=item["size"], blob_oid=item["oid"])
            for item in gitmirror.ls_tree(self._mirror, self._commit)
        ]

    def blob_oid(self, entry: SourceEntry) -> str:
        assert entry.blob_oid is not None
        return entry.blob_oid

    def open(self) -> AbstractContentReader:
        return _GitContentReader(self._mirror)

    def describe(self) -> dict:
        return {
            "source_kind": "git",
            "ref": self._ref,
            "commit": self._commit,
            "tree": self._meta["tree"],
            "source_commit_committed_at": self._meta["committed_at"],
        }

    def snapshot_suffix(self, manifest_digest: str) -> str:
        return self._commit[:12]


class _GitContentReader(AbstractContentReader):
    __slots__ = ("_reader",)

    def __init__(self, mirror: str) -> None:
        self._reader = gitmirror.BlobReader(mirror)

    def read(self, entry: SourceEntry) -> bytes:
        assert entry.blob_oid is not None
        return self._reader.read(entry.blob_oid)

    def close(self) -> None:
        self._reader.close()


class FileTreeSource(SourceReader):
    """从只读证据目录读取（如随附的规范 PDF）。

    没有 commit 可用，因此快照标识由**入库内容清单摘要**决定：
    同样的内容必然得到同样的快照标识，这正是 DAT-011 要求的可复现性。
    """

    source_kind = "file"

    def __init__(self, root_path: str) -> None:
        if not os.path.isdir(root_path):
            raise SourceUnavailable(f"来源目录不存在: {root_path}")
        self._root = os.path.abspath(root_path)

    def entries(self) -> list[SourceEntry]:
        found: list[SourceEntry] = []
        for dirpath, dirnames, filenames in os.walk(self._root, followlinks=False):
            # 符号链接与 junction 一律不跟随，避免逃逸出只读证据区（NFR-SEC-003）
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                if os.path.islink(full):
                    continue
                rel = os.path.relpath(full, self._root).replace(os.sep, "/")
                found.append(
                    SourceEntry(path=rel, mode="100644", size=os.path.getsize(full), origin=full)
                )
        found.sort(key=lambda item: item.path)
        return found

    def blob_oid(self, entry: SourceEntry) -> str:
        if entry.blob_oid is None:
            entry.blob_oid = hashlib.sha256(self._read_bytes(entry)).hexdigest()
        return entry.blob_oid

    def _read_bytes(self, entry: SourceEntry) -> bytes:
        origin = entry.origin or os.path.join(self._root, entry.path.replace("/", os.sep))
        PathSafety.assert_within(origin, self._root)
        with open(origin, "rb") as handle:
            return handle.read()

    def open(self) -> AbstractContentReader:
        return _FileContentReader(self)

    def describe(self) -> dict:
        return {"source_kind": "file", "commit": None}

    def snapshot_suffix(self, manifest_digest: str) -> str:
        return manifest_digest[:12]


class _FileContentReader(AbstractContentReader):
    __slots__ = ("_source",)

    def __init__(self, source: FileTreeSource) -> None:
        self._source = source

    def read(self, entry: SourceEntry) -> bytes:
        return self._source._read_bytes(entry)


@contextmanager
def open_content(reader: SourceReader) -> Iterator[AbstractContentReader]:
    handle = reader.open()
    try:
        yield handle
    finally:
        handle.close()
