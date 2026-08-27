"""线程安全的完整 RuntimeBundle 路由与热切换。

一次 lease 固定知识快照、索引、能力声明与 AI 搜索依赖。激活只在候选已完整
打开并自检后进入短临界区；旧 bundle 等最后一个请求归还 lease 后再关闭。
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from ..errors import ConfigurationError
from .contracts import CONTRACT_VERSION

__all__ = ["RuntimeBundle", "RuntimeRouter"]

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class RuntimeBundle:
    release_id: str
    search: Any
    library: Any
    knowledge_db: str | None = None
    backend: Any | None = None
    store: Any | None = None
    ai: Any | None = None
    catalog: Any | None = None
    manifest: Mapping[str, Any] = field(default_factory=dict)
    extra_closers: Sequence[Callable[[], None]] = field(default_factory=tuple)
    validator: Callable[[RuntimeBundle], None] | None = None
    _closed: bool = field(default=False, init=False, repr=False)
    _close_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def self_check(self) -> None:
        if not self.release_id:
            raise ConfigurationError("RuntimeBundle 缺少 release_id")
        if self.knowledge_db is not None and not os.path.isfile(self.knowledge_db):
            raise ConfigurationError(f"RuntimeBundle 知识快照不存在: {self.knowledge_db}")
        if self.knowledge_db and ".building" in os.path.normpath(self.knowledge_db).split(os.sep):
            raise ConfigurationError("不得加载 .building 中的未完成 RuntimeBundle")
        capabilities = getattr(self.search, "capabilities", None)
        capability_release = getattr(capabilities, "index_release_id", None)
        if capability_release is not None and capability_release != self.release_id:
            raise ConfigurationError(
                f"能力声明属于 {capability_release}，RuntimeBundle 却是 {self.release_id}"
            )
        if self.manifest:
            declared = self.manifest.get("release_id")
            if declared != self.release_id:
                raise ConfigurationError(
                    f"manifest 属于 {declared!r}，RuntimeBundle 却是 {self.release_id}"
                )
            if "search_contract_version" in self.manifest:
                declared_contract = self.manifest.get("search_contract_version")
                if declared_contract != CONTRACT_VERSION:
                    raise ConfigurationError(
                        f"{self.release_id} 的搜索响应契约是 {declared_contract!r}，"
                        f"当前运行时要求 {CONTRACT_VERSION!r}"
                    )
            if self.manifest.get("validation_passed") is not True:
                raise ConfigurationError(f"{self.release_id} 未通过候选验证，不得加载")
            for gate in ("build_ok", "quality_ok", "publishable"):
                if gate in self.manifest and self.manifest.get(gate) is not True:
                    raise ConfigurationError(
                        f"{self.release_id} 的 {gate} 未通过，不得加载 RuntimeBundle"
                    )
            self._verify_assets()
        if self.validator is not None:
            self.validator(self)

    def _verify_assets(self) -> None:
        assets_value = self.manifest.get("assets") or ()
        assets = (
            assets_value.values()
            if isinstance(assets_value, Mapping)
            else assets_value
        )
        if not assets:
            return
        if not self.knowledge_db:
            raise ConfigurationError("manifest 声明了资产但 RuntimeBundle 缺少基准路径")
        root = os.path.dirname(os.path.abspath(self.knowledge_db))
        for asset in assets:
            relative = str(asset.get("path") or "")
            if not relative or os.path.isabs(relative):
                raise ConfigurationError(f"RuntimeBundle 资产路径必须是相对路径: {relative!r}")
            absolute = os.path.abspath(os.path.join(root, relative))
            if os.path.commonpath((root, absolute)) != root or not os.path.isfile(absolute):
                raise ConfigurationError(f"RuntimeBundle 资产不存在或越界: {relative}")
            expected_size = asset.get("size")
            if expected_size is not None and os.path.getsize(absolute) != int(expected_size):
                raise ConfigurationError(f"RuntimeBundle 资产大小不匹配: {relative}")
            expected_hash = asset.get("sha256")
            if expected_hash and _sha256_file(absolute) != str(expected_hash):
                raise ConfigurationError(f"RuntimeBundle 资产校验和不匹配: {relative}")

    def close(self) -> None:
        """幂等关闭所有持有的数据库、mmap 与后端资源。"""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        seen: set[int] = set()
        for resource in (*self.extra_closers, self.ai, self.backend, self.store):
            if resource is None or id(resource) in seen:
                continue
            seen.add(id(resource))
            closer = resource if callable(resource) and not hasattr(resource, "close") else getattr(resource, "close", None)
            if closer is not None:
                try:
                    closer()
                except Exception:
                    # 旧 bundle 已退出路由；一个资源关闭失败不能阻止其余数据库/mmap
                    # 被释放，也不能让成功响应在 lease 归还阶段变成 500。
                    _LOGGER.exception("RuntimeBundle resource cleanup failed")

    @property
    def closed(self) -> bool:
        return self._closed


@dataclass(slots=True)
class _Slot:
    bundle: RuntimeBundle
    leases: int = 0
    retired: bool = False
    closed: bool = False


class RuntimeRouter:
    """把每个请求固定到完整旧 bundle 或完整新 bundle。"""

    def __init__(self, initial: RuntimeBundle) -> None:
        initial.self_check()
        self._condition = threading.Condition(threading.RLock())
        self._current = _Slot(initial)
        self._retired: list[_Slot] = []
        self._shutdown = False

    @property
    def release_id(self) -> str:
        with self._condition:
            return self._current.bundle.release_id

    @contextmanager
    def lease(self) -> Iterator[RuntimeBundle]:
        with self._condition:
            if self._shutdown:
                raise RuntimeError("RuntimeRouter 已关闭")
            slot = self._current
            slot.leases += 1
        try:
            yield slot.bundle
        finally:
            close: RuntimeBundle | None = None
            with self._condition:
                slot.leases -= 1
                if slot.leases < 0:  # pragma: no cover - 结构性防御
                    raise RuntimeError("RuntimeBundle lease 计数失衡")
                if slot.retired and slot.leases == 0 and not slot.closed:
                    slot.closed = True
                    close = slot.bundle
                self._condition.notify_all()
            if close is not None:
                close.close()

    def activate(
        self,
        candidate: RuntimeBundle,
        *,
        commit_registry: Callable[[], None],
        rollback_registry: Callable[[], None] | None = None,
    ) -> str:
        """自检后原子交换；registry 提交失败时恢复旧 runtime。"""
        candidate.self_check()
        close_old: RuntimeBundle | None = None
        with self._condition:
            if self._shutdown:
                candidate.close()
                raise RuntimeError("RuntimeRouter 已关闭")
            old = self._current
            if candidate.release_id == old.bundle.release_id:
                candidate.close()
                raise ConfigurationError(f"{candidate.release_id} 已是当前 RuntimeBundle")
            replacement = _Slot(candidate)
            self._current = replacement
            try:
                commit_registry()
            except Exception:
                self._current = old
                if rollback_registry is not None:
                    try:
                        rollback_registry()
                    except Exception as rollback_error:  # pragma: no cover - 双故障保留原因
                        raise RuntimeError("registry 提交与恢复同时失败") from rollback_error
                candidate.close()
                raise
            old.retired = True
            self._retired.append(old)
            if old.leases == 0:
                old.closed = True
                close_old = old.bundle
            self._condition.notify_all()
        if close_old is not None:
            close_old.close()
        return old.bundle.release_id

    def wait_for_retired(self, timeout: float | None = None) -> bool:
        """等待所有旧请求归还 lease；用于受控停机与测试。"""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while any(not slot.closed for slot in self._retired):
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True

    def close(self) -> None:
        close: RuntimeBundle | None = None
        with self._condition:
            if self._shutdown:
                return
            self._shutdown = True
            slot = self._current
            slot.retired = True
            self._retired.append(slot)
            if slot.leases == 0 and not slot.closed:
                slot.closed = True
                close = slot.bundle
            self._condition.notify_all()
        if close is not None:
            close.close()


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
