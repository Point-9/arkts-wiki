"""检索能力声明 `search-capabilities-1.0.0`（SEA-017 / 附录 F）。

能力声明是**当前发布可兑现能力的事实**，不是 UI 配置愿望清单。
因此它由 L4 IndexBuilder 在构建期计算并冻结进
``work/releases/<index_release_id>/capabilities.json``，
SearchService 只负责读取与校验——服务启动时实时计算会让「声明」随进程环境漂移，
同一个 release 在两台机器上就可能对外承诺不同的能力。

SEA-004 的口径在此固化：
七个核心过滤器不使用覆盖率闸门（``coverage_threshold=null`` 且 ``enabled=true``，
覆盖统计只作质量诊断）；SDK 与发布时间是条件能力，
只有 ``applicable_count>0`` 且 ``measured_coverage>=coverage_threshold`` 时才启用，
分母为 0 时 ``measured_coverage=null``、``enabled=false``。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping, Sequence

from ..errors import ConfigurationError

__all__ = [
    "CAPABILITIES_VERSION",
    "CORE_FILTER_FIELDS",
    "CONDITIONAL_FILTER_FIELDS",
    "FilterCapability",
    "SearchCapabilities",
    "load_capabilities",
]

CAPABILITIES_VERSION = "search-capabilities-1.0.0"

# SEA-004：M1 必启用的七个核心过滤维度。
CORE_FILTER_FIELDS = (
    "platform",
    "api_level",
    "arkts_language_version",
    "language",
    "doc_type",
    "authority_level",
    "lifecycle_state",
)

# SEA-004：按 95% 覆盖率门槛启用的条件能力。
CONDITIONAL_FILTER_FIELDS = ("sdk_version", "published_at")


@dataclass(frozen=True, slots=True)
class FilterCapability:
    field: str
    operators: tuple[str, ...]
    unknown_policy: str
    applicability_rule_version: str
    covered_count: int
    applicable_count: int
    measured_coverage: float | None
    coverage_threshold: float | None
    enabled: bool

    def __post_init__(self) -> None:
        if self.applicable_count == 0:
            if self.measured_coverage is not None:
                raise ValueError(
                    f"{self.field}: 分母为 0 时 measured_coverage 必须为 null，"
                    "不得用 0.0 冒充「已测量且为零」"
                )
            if self.enabled and self.coverage_threshold is not None:
                raise ValueError(
                    f"{self.field}: 条件能力在分母为 0 时不得启用（SEA-004）"
                )
        if self.coverage_threshold is not None and self.enabled:
            if self.measured_coverage is None or self.measured_coverage < self.coverage_threshold:
                raise ValueError(
                    f"{self.field}: 未达冻结门槛却标记 enabled=true，"
                    "这会让调用方以为该维度已被严格过滤（SEA-004）"
                )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SearchCapabilities:
    contract_version: str
    index_release_id: str
    supported_channels: tuple[str, ...]
    filters: tuple[FilterCapability, ...]
    max_limit: int
    rerank_enabled: bool

    def __post_init__(self) -> None:
        if self.contract_version != CAPABILITIES_VERSION:
            raise ConfigurationError(
                f"能力声明版本不匹配：期望 {CAPABILITIES_VERSION}，"
                f"实际 {self.contract_version}"
            )
        if not self.supported_channels:
            raise ConfigurationError("能力声明必须至少公开一条可用召回通道")
        missing = [name for name in CORE_FILTER_FIELDS if self.filter_for(name) is None]
        if missing:
            raise ConfigurationError(
                f"能力声明缺少 SEA-004 核心过滤维度 {missing}；"
                "缺项等于对外少承诺一项 M1 必备能力，必须显式登记而非省略"
            )

    def filter_for(self, field: str) -> FilterCapability | None:
        return next((item for item in self.filters if item.field == field), None)

    def enabled_filters(self) -> tuple[FilterCapability, ...]:
        return tuple(item for item in self.filters if item.enabled)

    def supports_channel(self, channel: str) -> bool:
        return channel in self.supported_channels

    def supports_filter(self, field: str, operator: str) -> bool:
        capability = self.filter_for(field)
        return bool(
            capability and capability.enabled and operator in capability.operators
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SearchCapabilities":
        try:
            filters = tuple(
                FilterCapability(
                    field=str(item["field"]),
                    operators=tuple(item["operators"]),
                    unknown_policy=str(item["unknown_policy"]),
                    applicability_rule_version=str(item["applicability_rule_version"]),
                    covered_count=int(item["covered_count"]),
                    applicable_count=int(item["applicable_count"]),
                    measured_coverage=_optional_float(item["measured_coverage"]),
                    coverage_threshold=_optional_float(item["coverage_threshold"]),
                    enabled=bool(item["enabled"]),
                )
                for item in payload["filters"]
            )
            return cls(
                contract_version=str(payload["contract_version"]),
                index_release_id=str(payload["index_release_id"]),
                supported_channels=tuple(payload["supported_channels"]),
                filters=filters,
                max_limit=int(payload["max_limit"]),
                rerank_enabled=bool(payload["rerank_enabled"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigurationError(f"能力声明不完整或格式错误: {exc}") from exc


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


def load_capabilities(path: str) -> SearchCapabilities:
    """读取冻结的能力声明。"""
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except OSError as exc:
        raise ConfigurationError(
            f"缺少冻结的检索能力声明 {path}；"
            "没有它就无法回答「当前发布支持哪些过滤维度」，必须先运行索引构建"
        ) from exc
    return SearchCapabilities.from_dict(payload)


def merge_channels(
    declared: Sequence[str], backend_supported: Iterable[str]
) -> tuple[str, ...]:
    """能力声明与后端实际能力的交集。

    冻结声明可能领先于当前挂载的后端（例如 release 声明了向量通道但本机后端没有）。
    对外承诺必须取**两者都成立**的部分，否则调用方会请求到一个必然失败的通道。
    """
    supported = set(backend_supported)
    return tuple(item for item in declared if item in supported)
