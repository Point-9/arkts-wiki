"""路径范围判定（对应 SCP-007~010、DAT-002）。

glob 到正则的转换是确定性的，不依赖 ``pathlib`` 或 ``fnmatch`` 的版本差异：
``**`` 可跨路径段，``*`` 与 ``?`` 不跨段。这一约定直接影响哪些文件进入语料，
因此必须可预测且可测试，不能随标准库行为漂移。
"""

from __future__ import annotations

import os
import re
from typing import Iterable, Sequence

from .contracts import Decision, SnapshotFile

__all__ = ["glob_to_regex", "Matcher", "ScopeRules", "classify_entry"]


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = ["^"]
    index = 0
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("/**", index) and index + 3 == length:
            out.append("(?:/.*)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif char == "*":
            out.append("[^/]*")
            index += 1
        elif char == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(char))
            index += 1
    out.append("$")
    return re.compile("".join(out))


class Matcher:
    """一组 glob 的有序匹配器，返回首个命中的模式以便解释判定原因。"""

    __slots__ = ("patterns", "_compiled")

    def __init__(self, patterns: Sequence[str]) -> None:
        self.patterns = list(patterns)
        self._compiled = [(pattern, glob_to_regex(pattern)) for pattern in self.patterns]

    def __bool__(self) -> bool:
        return bool(self._compiled)

    def match(self, path: str) -> str | None:
        for pattern, regex in self._compiled:
            if regex.match(path):
                return pattern
        return None


class ScopeRules:
    """把摄取规则与来源路径范围组合为一次判定所需的全部输入。"""

    __slots__ = (
        "scope",
        "deny",
        "deny_reasons",
        "ingest_categories",
        "config_allowlist",
        "max_file_bytes",
    )

    def __init__(self, ingest_rules: dict, path_scopes: Sequence[str]) -> None:
        self.scope = Matcher(path_scopes)
        self.deny = Matcher(ingest_rules["deny_path_globs"])
        self.deny_reasons: dict[str, str] = ingest_rules.get("deny_path_reasons", {})
        self.ingest_categories: dict[str, str] = ingest_rules["ingest_categories"]
        self.config_allowlist = set(ingest_rules.get("config_filename_allowlist", ()))
        self.max_file_bytes: int = ingest_rules["max_file_bytes"]


# Git 树中的文件模式
MODE_BLOB = frozenset({"100644", "100755"})
MODE_SYMLINK = "120000"
MODE_GITLINK = "160000"


def classify_entry(
    *,
    path: str,
    mode: str,
    size: int | None,
    blob_oid: str | None,
    category: str,
    rules: ScopeRules,
    document_exclusions: dict[str, dict],
    arkts_language_version: str | None,
) -> SnapshotFile:
    """对单个树条目做入库判定。

    判定顺序固定：模式安全 → 拒绝路径 → 已入库排除规则 → 配置路径范围
    → 类别范围 → 体积上限。顺序变化会改变排除原因的归属，进而影响审计口径。
    """

    def build(decision: Decision, rule: str | None, reason: str | None, **extra) -> SnapshotFile:
        return SnapshotFile(
            path=path,
            blob_oid=blob_oid,
            mode=mode,
            size=size,
            category=category,
            decision=decision,
            rule=rule,
            reason=reason,
            **extra,
        )

    if mode == MODE_SYMLINK:
        return build("excluded", "security", "symlink_not_followed")
    if mode == MODE_GITLINK:
        return build("excluded", "security", "submodule_not_recursed")
    if mode not in MODE_BLOB:
        return build("excluded", "security", f"unsupported_mode_{mode}")

    denied = rules.deny.match(path)
    if denied:
        return build("excluded", "deny_path_glob", rules.deny_reasons.get(denied, denied))

    hit = document_exclusions.get(path)
    if hit:
        return build("excluded", hit["rule"], hit.get("reason"), exclusion_id=hit.get("exclusion_id"))

    if rules.scope and not rules.scope.match(path):
        return build("excluded", "path_scope", "out_of_configured_scope")

    if category not in rules.ingest_categories:
        return build("excluded", "category", f"out_of_scope_category:{category}")

    if size is not None and size > rules.max_file_bytes:
        return build("deferred", "size_limit", f"exceeds_max_file_bytes:{size}")

    extra: dict = {"ingest_role": rules.ingest_categories[category]}
    if arkts_language_version is not None:
        extra["arkts_language_version"] = arkts_language_version
    if category == "json5":
        base = os.path.basename(path)
        extra["config_role"] = base if base in rules.config_allowlist else "other"
    return build("included", None, None, **extra)


def summarize(files: Iterable[SnapshotFile]) -> dict:
    counts = {"included": 0, "excluded": 0, "deferred": 0}
    by_category: dict[str, int] = {}
    reasons: dict[str, int] = {}
    included_bytes = 0
    total = 0
    for item in files:
        total += 1
        counts[item.decision] += 1
        if item.included:
            included_bytes += item.size or 0
            by_category[item.category] = by_category.get(item.category, 0) + 1
        else:
            key = f"{item.rule}:{item.reason}"
            reasons[key] = reasons.get(key, 0) + 1
    return {
        **counts,
        "tree_entries": total,
        "included_bytes": included_bytes,
        "included_by_category": dict(sorted(by_category.items())),
        "excluded_reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
    }
