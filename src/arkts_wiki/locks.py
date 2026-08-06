"""仓库级排他锁与幂等键（ARCHITECTURE.md §4.6，对应 GIT-009）。

要求：同一来源不得由多个同步任务并发写入；任务必须幂等。

实现选择跨平台的原子文件创建（``O_CREAT|O_EXCL``）而非平台专有的文件锁 API，
理由是同步任务的持锁时间以分钟计，锁竞争极低，而可移植性与可观察性更重要：
锁文件本身携带持有者信息，便于诊断卡死的任务。
"""

from __future__ import annotations

import errno
import json
import os
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .identity import idempotency_key

__all__ = ["LockError", "LockInfo", "RepositoryLock", "idempotency_key"]


class LockError(RuntimeError):
    """未能获取锁。调用方应放弃本次任务而非强行继续。"""


@dataclass(frozen=True, slots=True)
class LockInfo:
    name: str
    pid: int
    host: str
    acquired_at: str
    payload: dict


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class RepositoryLock:
    """针对单个来源的排他锁。

    使用方式::

        with RepositoryLock(lock_root, "official/openharmony_gitcode/docs") as lock:
            ...

    ``stale_after`` 用于回收因进程崩溃而残留的锁：超过该时长且持有进程已不存在时，
    锁会被判定为过期并回收，回收动作写入 ``recovered_from`` 供审计。
    """

    __slots__ = ("_root", "_name", "_path", "_payload", "_stale_after", "_acquired", "recovered_from")

    def __init__(
        self,
        lock_root: str,
        name: str,
        *,
        payload: dict | None = None,
        stale_after: float = 6 * 3600,
    ) -> None:
        self._root = os.path.abspath(lock_root)
        self._name = name
        self._path = os.path.join(self._root, name.replace("/", "__") + ".lock")
        self._payload = payload or {}
        self._stale_after = stale_after
        self._acquired = False
        self.recovered_from: LockInfo | None = None

    @property
    def path(self) -> str:
        return self._path

    def _read(self) -> LockInfo | None:
        try:
            with open(self._path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None
        return LockInfo(
            name=data.get("name", self._name),
            pid=int(data.get("pid", -1)),
            host=data.get("host", ""),
            acquired_at=data.get("acquired_at", ""),
            payload=data.get("payload") or {},
        )

    def _process_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            try:
                import ctypes

                handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
                if not handle:
                    return False
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            except Exception:  # noqa: BLE001 - 判定失败时保守认为存活
                return True
        try:
            os.kill(pid, 0)
        except OSError as exc:
            return exc.errno != errno.ESRCH
        return True

    def _is_stale(self) -> bool:
        try:
            age = time.time() - os.path.getmtime(self._path)
        except OSError:
            return False
        if age < self._stale_after:
            return False
        info = self._read()
        if info is None:
            return True
        if info.host != socket.gethostname():
            # 跨主机无法判断进程存活，只能依据时长
            return True
        return not self._process_alive(info.pid)

    def acquire(self, *, timeout: float = 0.0, poll_interval: float = 1.0) -> "RepositoryLock":
        os.makedirs(self._root, exist_ok=True)
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            try:
                fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._is_stale():
                    self.recovered_from = self._read()
                    try:
                        os.unlink(self._path)
                    except OSError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    holder = self._read()
                    raise LockError(
                        f"来源 {self._name} 已被占用"
                        + (f"（pid={holder.pid} host={holder.host} since={holder.acquired_at}）" if holder else "")
                    )
                time.sleep(poll_interval)
                continue

            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "name": self._name,
                        "pid": os.getpid(),
                        "host": socket.gethostname(),
                        "acquired_at": _now(),
                        "payload": self._payload,
                    },
                    handle,
                    ensure_ascii=False,
                )
            self._acquired = True
            return self

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            os.unlink(self._path)
        except OSError:
            pass
        self._acquired = False

    def __enter__(self) -> "RepositoryLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()
