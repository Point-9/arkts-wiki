"""安全闸与只读保证（ARCHITECTURE.md §4.8 / §4.9）。

覆盖需求：NFR-SEC-003（路径穿越、符号链接逃逸、伪造扩展名、压缩炸弹、超大文件）、
NFR-SEC-005（敏感数据检测）、NFR-SEC-009（可配置限额）、MIG-002（证据区只读）。

设计要点：本模块只做判定与断言，不做业务决策；调用方负责把判定结果转成
失败记录或跳过决策，从而保证失败可追溯（DAT-010）。
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from dataclasses import dataclass
from typing import Iterable

__all__ = [
    "SAFETY_VERSION",
    "SafetyVerdict",
    "PathSafety",
    "SecretScanner",
    "ReadOnlyGuard",
    "rmtree_force",
]

SAFETY_VERSION = "safety-1.0.0"

_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True, slots=True)
class SafetyVerdict:
    ok: bool
    rule: str | None = None
    reason: str | None = None

    @staticmethod
    def allow() -> "SafetyVerdict":
        return SafetyVerdict(True)

    @staticmethod
    def deny(rule: str, reason: str) -> "SafetyVerdict":
        return SafetyVerdict(False, rule, reason)


class PathSafety:
    """相对路径与写目标的安全判定。"""

    @staticmethod
    def check_relpath(relpath: str) -> SafetyVerdict:
        if not relpath or relpath.strip() != relpath:
            return SafetyVerdict.deny("path", "空路径或首尾空白")
        if relpath.startswith(("/", "\\")):
            return SafetyVerdict.deny("path", "绝对路径")
        if _DRIVE_PREFIX.match(relpath):
            return SafetyVerdict.deny("path", "包含驱动器前缀")
        for part in relpath.split("/"):
            if part in ("", ".", ".."):
                return SafetyVerdict.deny("path_traversal", "包含 . 或 .. 段")
            if "\\" in part or "\0" in part:
                return SafetyVerdict.deny("path", "包含非法分隔符或空字节")
            if part.rstrip(" .") != part:
                return SafetyVerdict.deny("path", "以空格或点结尾")
            if part.split(".")[0].upper() in _WINDOWS_RESERVED:
                return SafetyVerdict.deny("path", f"Windows 保留名: {part}")
        return SafetyVerdict.allow()

    @staticmethod
    def assert_within(target: str, root: str) -> str:
        """断言写目标位于允许的写区之内，返回规范化绝对路径。"""
        absolute = os.path.abspath(target)
        base = os.path.abspath(root)
        try:
            common = os.path.commonpath([absolute, base])
        except ValueError as exc:  # 跨盘符
            raise PermissionError(f"写目标与写区不在同一卷: {target}") from exc
        if common != base:
            raise PermissionError(f"拒绝写入写区之外的路径: {absolute}")
        return absolute

    @staticmethod
    def is_reparse_point(entry: os.DirEntry) -> bool:
        """符号链接与 Windows junction 一律不跟随（NFR-SEC-003）。"""
        try:
            if entry.is_symlink():
                return True
            if os.name == "nt":
                attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return True
        return False

    @staticmethod
    def check_size(size: int | None, limit: int) -> SafetyVerdict:
        if size is None:
            return SafetyVerdict.allow()
        if size > limit:
            return SafetyVerdict.deny("size_limit", f"超过单文件上限 {limit}: {size}")
        return SafetyVerdict.allow()


class SecretScanner:
    """敏感信息检测（NFR-SEC-005）。

    只做检测与定位，不自动修改内容；调用方决定阻止持久化还是脱敏。
    模式集版本化，新增模式必须提升 SAFETY_VERSION 并重跑受影响范围。
    """

    PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")),
        ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
        ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
        ("generic_bearer", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{20,}=*")),
        ("password_assignment", re.compile(r"(?i)\b(?:password|passwd|pwd)\s*[:=]\s*['\"][^'\"]{6,}['\"]")),
        ("api_key_assignment", re.compile(r"(?i)\b(?:api[_-]?key|secret|token)\s*[:=]\s*['\"][A-Za-z0-9\-._]{16,}['\"]")),
    )

    @classmethod
    def scan(cls, text: str, *, max_hits: int = 20) -> list[dict]:
        hits: list[dict] = []
        for name, pattern in cls.PATTERNS:
            for match in pattern.finditer(text):
                hits.append(
                    {
                        "rule": name,
                        "offset": match.start(),
                        "line": text.count("\n", 0, match.start()) + 1,
                        "preview": _mask(match.group(0)),
                    }
                )
                if len(hits) >= max_hits:
                    return hits
        return hits

    @classmethod
    def redact(cls, text: str) -> tuple[str, int]:
        count = 0
        result = text
        for _, pattern in cls.PATTERNS:
            result, replaced = pattern.subn("[REDACTED]", result)
            count += replaced
        return result, count


def _mask(value: str) -> str:
    if len(value) <= 12:
        return value[:2] + "***"
    return f"{value[:6]}***{value[-4:]}"


class ReadOnlyGuard:
    """只读区保护：任何写操作的目标都不得落在被保护的根之内（MIG-002）。"""

    __slots__ = ("_roots",)

    def __init__(self, roots: Iterable[str]) -> None:
        self._roots = [os.path.abspath(root) for root in roots]

    def assert_not_inside(self, target: str) -> None:
        absolute = os.path.abspath(target)
        for root in self._roots:
            try:
                if os.path.commonpath([absolute, root]) == root:
                    raise PermissionError(f"拒绝写入只读证据区: {absolute}（受保护根 {root}）")
            except ValueError:
                continue

    @property
    def roots(self) -> list[str]:
        return list(self._roots)


def rmtree_force(path: str) -> None:
    """强制删除目录。

    Git 对象文件在 Windows 上带只读属性，``shutil.rmtree(ignore_errors=True)``
    会静默失败并留下残目录，导致后续「目录已存在但不是仓库」的隐性故障。
    """
    if not os.path.isdir(path):
        return

    def _onexc(func, target, exc):  # noqa: ANN001
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onexc=_onexc)
    if os.path.isdir(path):
        raise OSError(f"无法删除目录，可能被占用: {path}")
