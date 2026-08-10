"""平台适用性推导（SEA-004 / GAP-001）。

**问题**：SEA-004 要求 M1 必启用平台过滤，但 P2 知识事实里没有目标平台字段，
而 SEA-004 同时禁止「为此重新摄取语料或迁移 P2 核心模型」。

**做法**：在 L4 索引构建期从既有事实派生，并把推导依据一起冻结进发布资产。
派生结果是可重建的索引元数据，不写回 P2 事实表。

三条不可退让的规则：

1. ``repositories.platform`` 记录的是**代码托管平台**（gitcode/gitee/github），
   与目标平台毫无关系。把它当平台用会让过滤器看起来生效而结果完全错误。
2. ``syscap`` 表示设备系统能力要求，不是目标平台。它只记入推导依据。
3. 无证据时判 ``unknown``，绝不默认填一个平台。默认填值会让「平台过滤已启用」
   这句话变成谎言，而谎言在这里是可以通过全部测试的。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..errors import ConfigurationError

__all__ = ["PLATFORM_UNKNOWN", "PlatformDecision", "PlatformApplicabilityResolver"]

PLATFORM_UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class PlatformDecision:
    platforms: tuple[str, ...]
    basis: str

    @property
    def is_known(self) -> bool:
        return self.platforms != (PLATFORM_UNKNOWN,)


class PlatformApplicabilityResolver:
    """把既有事实解析为 ``platforms[]`` 与推导依据。"""

    def __init__(self, config: Mapping[str, Any]) -> None:
        try:
            self.rule_version = str(config["rule_version"])
            self._vocabulary = tuple(config["vocabulary"])
            self._dialect_map = {
                str(key): tuple(value) for key, value in config["dialect_map"].items()
            }
            self._crossplatform = tuple(config["crossplatform_augment"])
            self._repo_rules = tuple(config.get("repo_rules") or ())
        except (KeyError, TypeError, AttributeError) as exc:
            raise ConfigurationError(f"平台适用性规则配置不完整: {exc}") from exc

        unknown_terms = {
            item
            for values in (*self._dialect_map.values(), self._crossplatform)
            for item in values
            if item not in self._vocabulary
        }
        if unknown_terms:
            raise ConfigurationError(
                f"平台规则引用了词表之外的取值 {sorted(unknown_terms)}；"
                "词表是能力声明对外承诺的取值域，不得由规则私自扩展"
            )

    def resolve(
        self,
        *,
        repo_path: str | None,
        file_path: str | None,
        corpus_dialect: str | None,
        is_crossplatform: bool = False,
        syscap: str | None = None,
    ) -> PlatformDecision:
        evidence: list[str] = []
        platforms: list[str] = []

        rule = self._match_repo_rule(repo_path, file_path)
        if rule is not None:
            platforms.extend(rule["platforms"])
            evidence.append(f"repo_rule:{rule.get('id') or rule.get('repo_prefix')}")
        elif corpus_dialect:
            mapped = self._dialect_map.get(corpus_dialect)
            if mapped is None:
                raise ConfigurationError(
                    f"corpus_dialect={corpus_dialect!r} 未在平台规则中登记；"
                    "静默忽略会让这批内容悄悄失去平台过滤能力"
                )
            platforms.extend(mapped)
            evidence.append(f"corpus_dialect:{corpus_dialect}")

        if is_crossplatform:
            platforms.extend(self._crossplatform)
            evidence.append("symbol:@crossplatform")
        if syscap:
            # 只作证据留痕：syscap 约束的是设备能力，不是目标平台。
            evidence.append(f"syscap_recorded:{syscap}")

        deduped = tuple(dict.fromkeys(platforms))
        if not deduped:
            return PlatformDecision(
                (PLATFORM_UNKNOWN,), ";".join(evidence) or "no_evidence"
            )
        return PlatformDecision(deduped, ";".join(evidence))

    def _match_repo_rule(
        self, repo_path: str | None, file_path: str | None
    ) -> Mapping[str, Any] | None:
        if not repo_path:
            return None
        for rule in self._repo_rules:
            prefix = rule.get("repo_prefix")
            if prefix and not repo_path.startswith(prefix):
                continue
            fragment = rule.get("path_contains")
            if fragment and fragment not in (file_path or ""):
                continue
            return rule
        return None

    @property
    def vocabulary(self) -> Sequence[str]:
        return self._vocabulary
