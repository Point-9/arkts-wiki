"""可复用的 git 夹具（ARCHITECTURE.md §12：``make_git_fixture.py`` 的去向）。

构造一个覆盖全部变更类型的两提交仓库，用于验证变更集分类：

* 保持不变、新增、修改、删除
* 纯重命名（同目录、内容不变）
* 重命名并重写（同目录、内容大改）
* **跨目录相似文件**——git 会判为重命名，属于必须降级置信度的误判候选

夹具同时以**浅克隆镜像**形式提供，因为语料仓库全部是浅克隆（ADR-007）：
差异必须在 `depth=1` + 固定 ``refs/wiki/prev`` 的条件下依然可用。
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass

from arkts_wiki.safety import rmtree_force

__all__ = ["GitFixture", "build_git_fixture"]

_GIT_FLAGS = [
    "-c", "user.name=fixture",
    "-c", "user.email=fixture@example.invalid",
    "-c", "commit.gpgsign=false",
    "-c", "core.autocrlf=false",
    "-c", "gc.auto=0",
]

# 足够长的正文，使 git 的相似度检测有意义；太短会让所有文件彼此相似
_BODY = "\n".join(f"这是第 {i} 行用于产生足够相似度的正文内容。" for i in range(1, 41))
_REWRITTEN = "\n".join(f"完全不同的第 {i} 行，重写后与原文没有共同片段。" for i in range(1, 41))
_TEMPLATE = "\n".join(f"模板第 {i} 段，多个页面会共用这段内容。" for i in range(1, 41))


@dataclass(frozen=True, slots=True)
class GitFixture:
    work_tree: str
    mirror: str
    base_commit: str
    head_commit: str


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", *_GIT_FLAGS, "-C", repo, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])} 失败: {proc.stderr.strip()}")
    return proc.stdout


def _write(root: str, rel: str, text: str) -> None:
    path = os.path.join(root, rel.replace("/", os.sep))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def build_git_fixture(root: str) -> GitFixture:
    """构造夹具仓库及其浅克隆镜像。"""
    work_tree = os.path.join(root, "source")
    mirror = os.path.join(root, "mirror.git")
    for path in (work_tree, mirror):
        rmtree_force(path)
    os.makedirs(work_tree, exist_ok=True)
    _git(work_tree, "init", "--quiet", "--initial-branch=main")

    _write(work_tree, "docs/keep.md", f"# 保持不变\n\n{_BODY}\n")
    _write(work_tree, "docs/modify.md", f"# 将被修改\n\n{_BODY}\n")
    _write(work_tree, "docs/rename-pure.md", f"# 将被纯重命名\n\n{_BODY}\n")
    _write(work_tree, "docs/rename-rewrite.md", f"# 将被重命名并重写\n\n{_BODY}\n")
    _write(work_tree, "docs/delete.md", f"# 将被删除\n\n{_BODY}\n")
    _write(work_tree, "docs/legacy-template.md", f"# 旧模板页\n\n{_TEMPLATE}\n")
    _git(work_tree, "add", "-A")
    _git(work_tree, "commit", "--quiet", "-m", "base")
    base_commit = _git(work_tree, "rev-parse", "HEAD").strip()

    _write(work_tree, "docs/added.md", f"# 新增文档\n\n{_REWRITTEN}\n")
    _write(work_tree, "docs/modify.md", f"# 将被修改\n\n{_BODY}\n\n新增的一段说明。\n")
    os.replace(
        os.path.join(work_tree, "docs", "rename-pure.md"),
        os.path.join(work_tree, "docs", "renamed-pure.md"),
    )
    os.remove(os.path.join(work_tree, "docs", "rename-rewrite.md"))
    _write(work_tree, "docs/rewritten.md", f"# 将被重命名并重写\n\n{_REWRITTEN}\n")
    os.remove(os.path.join(work_tree, "docs", "delete.md"))
    # 跨目录、文件名无关但内容雷同：git 会判为重命名，是需要降级的误判候选
    os.remove(os.path.join(work_tree, "docs", "legacy-template.md"))
    _write(work_tree, "notes/unrelated-page.md", f"# 无关新页\n\n{_TEMPLATE}\n")
    _git(work_tree, "add", "-A")
    _git(work_tree, "commit", "--quiet", "-m", "change")
    head_commit = _git(work_tree, "rev-parse", "HEAD").strip()

    # 浅克隆镜像：只有固定 refs/wiki/prev 才能让旧提交对象不被回收（ADR-007）
    _git(root, "clone", "--quiet", "--bare", "--depth=1", work_tree, mirror)
    _git(mirror, "update-ref", "refs/wiki/prev", base_commit)
    _git(mirror, "fetch", "--quiet", "--depth=2", "origin", "+refs/heads/*:refs/heads/*")

    return GitFixture(
        work_tree=work_tree,
        mirror=mirror,
        base_commit=base_commit,
        head_commit=head_commit,
    )
