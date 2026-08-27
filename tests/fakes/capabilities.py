"""测试用能力声明。

真实声明由 L4 IndexBuilder 在构建期冻结；单测需要精确构造边界情形
（某个维度关闭、某个通道不可用），因此这里提供一个可调的构造器。
"""

from __future__ import annotations

from typing import Sequence

from arkts_wiki.index.backends.base import (
    OP_ANY_OF,
    OP_IN,
    OP_RANGE,
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    UNKNOWN_EXCLUDE_BY_DEFAULT,
)
from arkts_wiki.service.capabilities import (
    CAPABILITIES_VERSION,
    CONDITIONAL_FILTER_FIELDS,
    CORE_FILTER_FIELDS,
    FilterCapability,
    SearchCapabilities,
)

_OPERATORS = {
    "platform": (OP_ANY_OF,),
    "api_level": (OP_RANGE, OP_IN),
    "published_at": (OP_RANGE,),
}


def fake_capabilities(
    *,
    release_id: str = "rel-fake",
    channels: Sequence[str] = (RECALL_KEYWORD, RECALL_SYMBOL),
    enable_conditional: bool = False,
    max_limit: int = 20,
    rerank_enabled: bool = False,
) -> SearchCapabilities:
    filters = [
        FilterCapability(
            field=name,
            operators=_OPERATORS.get(name, (OP_IN,)),
            unknown_policy=UNKNOWN_EXCLUDE_BY_DEFAULT,
            applicability_rule_version=f"{name}-applicability-1.0.0",
            covered_count=10,
            applicable_count=10,
            measured_coverage=1.0,
            coverage_threshold=None,
            enabled=True,
        )
        for name in CORE_FILTER_FIELDS
    ]
    filters.extend(
        FilterCapability(
            field=name,
            operators=_OPERATORS.get(name, (OP_IN,)),
            unknown_policy=UNKNOWN_EXCLUDE_BY_DEFAULT,
            applicability_rule_version=f"{name}-applicability-1.0.0",
            covered_count=10 if enable_conditional else 0,
            applicable_count=10,
            measured_coverage=1.0 if enable_conditional else 0.0,
            coverage_threshold=0.95,
            enabled=enable_conditional,
        )
        for name in CONDITIONAL_FILTER_FIELDS
    )
    filters.append(
        FilterCapability(
            field="license_status",
            operators=(OP_IN,),
            unknown_policy=UNKNOWN_EXCLUDE_BY_DEFAULT,
            applicability_rule_version="license-applicability-1.0.0",
            covered_count=10,
            applicable_count=10,
            measured_coverage=1.0,
            coverage_threshold=None,
            enabled=True,
        )
    )
    return SearchCapabilities(
        contract_version=CAPABILITIES_VERSION,
        index_release_id=release_id,
        supported_channels=tuple(channels),
        filters=tuple(filters),
        max_limit=max_limit,
        rerank_enabled=rerank_enabled,
    )
