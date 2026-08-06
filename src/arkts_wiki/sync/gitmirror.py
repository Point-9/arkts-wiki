"""从裸镜像以只读方式读取树与内容（L1）。

覆盖需求：MIG-003（无工作区读取 / 临时检出）、GIT-010（不执行来源脚本或 hook）、
NFR-SEC-003（路径穿越与符号链接逃逸防护）。

所有 git 调用都禁用 hook、凭据提示与后台 gc：语料来自外部仓库，
一旦允许执行来源提供的脚本，摄取过程本身就成了攻击面。
"""

from __future__ import annotations

import os
import re
import subprocess

__all__ = [
    "GitMirrorError",
    "MODE_BLOB",
    "MODE_GITLINK",
    "MODE_SYMLINK",
    "BlobReader",
    "commit_meta",
    "ls_tree",
    "resolve_commit",
    "run",
]

GIT_FLAGS = [
    "--no-optional-locks",
    "-c", "core.longpaths=true",
    "-c", "gc.auto=0",
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=" + os.devnull,
]

MODE_BLOB = frozenset({"100644", "100755"})
MODE_SYMLINK = "120000"
MODE_GITLINK = "160000"

_LS_TREE_RE = re.compile(r"^(\d{6}) (\w+) ([0-9a-f]{40,64})\s+(-|\d+)\t(.*)$")


class GitMirrorError(RuntimeError):
    pass


def _env() -> dict:
    env = dict(os.environ)
    env.update(
        {
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "GIT_PAGER": "cat",
            "LC_ALL": "C",
        }
    )
    return env


def run(mirror: str, args: list[str], timeout: int = 300) -> str:
    proc = subprocess.run(
        ["git", *GIT_FLAGS, "-C", mirror, *args],
        capture_output=True,
        env=_env(),
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise GitMirrorError(
            f"git {' '.join(args[:2])} 失败于 {mirror}: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return proc.stdout.decode("utf-8", "replace")


def resolve_commit(mirror: str, ref: str = "HEAD") -> str:
    return run(mirror, ["rev-parse", "--verify", f"{ref}^{{commit}}"]).strip()


def commit_meta(mirror: str, commit: str) -> dict:
    out = run(mirror, ["show", "-s", "--format=%H%x09%cI%x09%aI%x09%T", commit]).strip()
    parts = out.split("\t")
    while len(parts) < 4:
        parts.append("")
    return {"commit": parts[0], "committed_at": parts[1], "authored_at": parts[2], "tree": parts[3]}


def ls_tree(mirror: str, commit: str) -> list[dict]:
    """列出提交下全部条目，保留模式以便识别符号链接与子模块。"""
    out = run(mirror, ["ls-tree", "-r", "-l", "-z", commit], timeout=900)
    entries: list[dict] = []
    for record in out.split("\0"):
        if not record:
            continue
        match = _LS_TREE_RE.match(record)
        if not match:
            continue
        mode, otype, oid, size, path = match.groups()
        entries.append(
            {
                "mode": mode,
                "type": otype,
                "oid": oid,
                "size": int(size) if size.isdigit() else None,
                "path": path,
            }
        )
    return entries


class BlobReader:
    """使用单个 ``git cat-file --batch`` 进程逐个读取 blob，避免反复启动进程。"""

    __slots__ = ("_proc",)

    def __init__(self, mirror: str) -> None:
        self._proc = subprocess.Popen(
            ["git", *GIT_FLAGS, "-C", mirror, "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_env(),
            bufsize=0,
        )

    def read(self, oid: str) -> bytes:
        assert self._proc.stdin and self._proc.stdout
        self._proc.stdin.write((oid + "\n").encode("ascii"))
        self._proc.stdin.flush()
        header = self._proc.stdout.readline().decode("utf-8", "replace").strip()
        if header.endswith("missing") or " " not in header:
            raise GitMirrorError(f"对象缺失或不可读: {oid} ({header})")
        _, _, size_text = header.rsplit(" ", 2)
        size = int(size_text)
        buf = bytearray()
        while len(buf) < size:
            chunk = self._proc.stdout.read(size - len(buf))
            if not chunk:
                raise GitMirrorError(f"读取 blob 中断: {oid}")
            buf.extend(chunk)
        self._proc.stdout.read(1)  # 结尾换行
        return bytes(buf)

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.wait(timeout=30)
            except Exception:  # noqa: BLE001
                self._proc.kill()

    def __enter__(self) -> "BlobReader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
