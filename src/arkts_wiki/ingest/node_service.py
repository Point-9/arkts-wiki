"""Node 常驻解析服务客户端（ADR-002）。

为什么是常驻进程：ArkTS/TypeScript 语法解析必须用官方 TypeScript Compiler API，
而声明文件有数千个。每文件启动一次 Node 会把进程启动开销放大到与解析本身同量级，
并且要靠命令行拼接传参，易错且有长度上限。改为一个长期存活的子进程 +
stdin/stdout JSON-lines 协议后，启动成本只付一次。

三个必须显式处理的失效模式：

* **stderr 阻塞**：子进程写 stderr 而无人读取时，管道缓冲区写满会让子进程永久阻塞，
  主进程则在等响应，形成死锁。因此 stderr 由独立线程持续排空。
* **子进程猝死**：读到 EOF 说明进程已死。此时必须立即报错，不能无限等待。
* **子进程假死**：解析陷入病态输入可能长时间不返回。因此每次请求带超时，
  超时即判定该进程不可用并终止，下次调用自动重启，单个坏文件不会拖垮整批。
"""

from __future__ import annotations

import collections
import json
import os
import queue
import shutil
import subprocess
import threading
from typing import Any

from ..logging_setup import StageLogger

__all__ = ["NodeParserService", "NodeServiceError", "NodeServiceUnavailable"]

_DEFAULT_TIMEOUT = 120.0
_STDERR_KEEP = 50


class NodeServiceError(RuntimeError):
    """解析服务调用失败。"""


class NodeServiceUnavailable(NodeServiceError):
    """Node 运行时或服务脚本不可用，无法启动解析服务。"""


class NodeParserService:
    """常驻 Node 解析服务的客户端。

    非线程安全：一个实例对应一个子进程，请求按顺序发出。需要并行时创建多个实例。
    """

    def __init__(
        self,
        service_dir: str,
        node_executable: str | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        self._service_dir = os.path.abspath(service_dir)
        self._script = os.path.join(self._service_dir, "server.mjs")
        self._node = node_executable or shutil.which("node") or "node"
        self._timeout = timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=_STDERR_KEEP)
        self._readers: list[threading.Thread] = []
        self._job_id = 0
        self._handshake: dict[str, Any] = {}
        self._log = StageLogger("ingest.node_service")

    # -- 生命周期 -------------------------------------------------------

    @property
    def handshake(self) -> dict[str, Any]:
        """服务端自述的版本信息；参与解析缓存键，必须在解析前取得。"""
        self._ensure_started()
        return dict(self._handshake)

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self.close()
        if not os.path.exists(self._script):
            raise NodeServiceUnavailable(f"未找到解析服务脚本: {self._script}")
        try:
            proc = subprocess.Popen(
                [self._node, self._script],
                cwd=self._service_dir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as exc:
            raise NodeServiceUnavailable(f"无法启动 Node ({self._node}): {exc}") from exc

        self._proc = proc
        self._lines = queue.Queue()
        self._stderr_tail.clear()
        self._readers = [
            threading.Thread(target=self._pump_stdout, args=(proc,), daemon=True),
            threading.Thread(target=self._pump_stderr, args=(proc,), daemon=True),
        ]
        for thread in self._readers:
            thread.start()

        response = self._exchange({"op": "hello"})
        self._handshake = {
            "protocol": response.get("protocol"),
            "typescript_version": response.get("typescript_version"),
            "node_version": response.get("node_version"),
            "parsers": response.get("parsers", {}),
        }
        self._log.info("node_service_started", **self._handshake)

    def _pump_stdout(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            self._lines.put(line)
        self._lines.put(None)  # EOF 哨兵：让等待方立刻知道进程已结束

    def _pump_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self._stderr_tail.append(text)

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write(b'{"op":"shutdown"}\n')
                    proc.stdin.flush()
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        self._readers = []

    def _terminate(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def __enter__(self) -> "NodeParserService":
        self._ensure_started()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- 协议 -----------------------------------------------------------

    def _exchange(self, request: dict[str, Any]) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise NodeServiceError("解析服务未启动")
        self._job_id += 1
        request["job_id"] = self._job_id
        payload = json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self._terminate()
            raise NodeServiceError(f"写入解析服务失败（进程可能已退出）: {exc}{self._stderr_hint()}") from exc

        try:
            line = self._lines.get(timeout=self._timeout)
        except queue.Empty:
            self._terminate()
            raise NodeServiceError(
                f"解析服务 {self._timeout}s 未响应，已终止；下次调用将重启{self._stderr_hint()}"
            ) from None
        if line is None:
            self._terminate()
            raise NodeServiceError(f"解析服务已退出{self._stderr_hint()}")

        try:
            response = json.loads(line)
        except json.JSONDecodeError as exc:
            self._terminate()
            raise NodeServiceError(f"解析服务返回了非 JSON 帧: {exc}{self._stderr_hint()}") from exc

        if response.get("job_id") != self._job_id:
            # 请求与响应错位意味着协议状态已不可信，继续用下去会把结果张冠李戴
            self._terminate()
            raise NodeServiceError(
                f"响应与请求错位: 期望 job_id={self._job_id}，实际 {response.get('job_id')}"
            )
        if not response.get("ok"):
            raise NodeServiceError(response.get("error") or "解析服务返回失败但未给出原因")
        return response

    def _stderr_hint(self) -> str:
        if not self._stderr_tail:
            return ""
        return "；stderr: " + " | ".join(list(self._stderr_tail)[-3:])

    # -- 解析 -----------------------------------------------------------

    def parse(self, kind: str, stage_dir: str, rel_path: str, context: dict[str, Any]) -> dict[str, Any]:
        """解析单个文件。

        失败抛 :class:`NodeServiceError`；调用方负责隔离为单文件失败（DAT-010）。
        """
        self._ensure_started()
        response = self._exchange(
            {"op": "parse", "kind": kind, "stage": stage_dir, "path": rel_path, "context": context}
        )
        return {
            "records": response.get("records", {}),
            "diagnostics": response.get("diagnostics", {}),
            "neutralization": response.get("neutralization", {}),
            "lines": response.get("lines"),
            "mode": response.get("mode"),
        }
