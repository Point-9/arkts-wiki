"""版本化重排器（SEA-010 / AC-SEA-05）。

**为什么不是学习到的模型**：M1 目前只有 `provisional_machine` 的二值标注，
按 SRS §11 不得用于 P0 判定。在这样的标注上拟合权重，等于把过拟合固化进配置，
而且没有任何办法发现它过拟合了。因此本重排器是**确定性的特征打分器**：
每个特征的取值域与权重都由规则给定并随发布冻结，可以逐条解释每一次换位。

**权重是次序编码，不是标定系数**：权重按 2 的幂次分层（16/8/4/2/1），
使高优先特征的满级差异严格压过全部低优先特征之和。
换 cross-encoder 时只需替换 :class:`Reranker` 实现并提升 profile 版本。

**权威等级仍是硬约束而非特征之一**：最终顺序先按 SEA-010 的权威分档，
档内才用 ``rerank_score`` 排序。把权威做成可被其它特征抵消的加权项，
意味着某次权重调整就能让候选资料压过官方资料——SEA-010 不允许这种可能性存在。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..errors import ConfigurationError
from .contracts import SearchHit

__all__ = [
    "RERANK_PROFILE_VERSION",
    "FeatureReranker",
    "RerankProfile",
    "DEFAULT_FEATURE_WEIGHTS",
]

RERANK_PROFILE_VERSION = "rerank-feature-1.0.0"

# 次序编码：16 > 8+4+2+1，因此上位特征的满级差异不可能被下位特征之和抵消。
DEFAULT_FEATURE_WEIGHTS: Mapping[str, int] = {
    "exact_anchor": 16,
    "authority": 8,
    "version_applicability": 4,
    "lifecycle": 2,
    "fusion": 1,
}

_AUTHORITY_LEVELS: Mapping[str, float] = {"A": 1.0, "B": 0.75, "C": 0.5, "D": 0.25}

_LIFECYCLE_LEVELS: Mapping[str, float] = {
    "active": 1.0,
    "current": 1.0,
    "stable": 1.0,
    "experimental": 0.6,
    "candidate": 0.6,
    "deprecated": 0.3,
    "obsolete": 0.15,
    "archived": 0.15,
}

_VERSION_LEVELS: Mapping[str, float] = {
    "explicit": 1.0,
    "source_inferred": 0.7,
    "content_inferred": 0.5,
    "explicit_unparsed": 0.2,
    "unknown": 0.2,
}

# 生命周期未登记时给中位值：给 1.0 会让未登记内容压过明确标注为实验性的内容，
# 给 0.0 又会把当前语料里大量未登记的正式文档一并压到最后。
_LIFECYCLE_DEFAULT = 0.5
_VERSION_DEFAULT = 0.2


@dataclass(frozen=True, slots=True)
class RerankProfile:
    version: str
    weights: Mapping[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rerank_profile_version": self.version,
            "model": "deterministic_feature_scorer",
            "weights": dict(self.weights),
            "weight_semantics": (
                "次序编码而非标定系数：按 2 的幂次分层，使高优先特征的满级差异"
                "严格压过全部低优先特征之和。调整权重必须提升 profile 版本并重跑评测集"
            ),
            "normalization": "各特征归一到 [0,1]，加权和再除以权重总和，rerank_score ∈ [0,1]，越大越优",
            "hard_constraints": [
                "SEA-010：先按来源权威等级分档，档内才用 rerank_score 排序"
            ],
            "feature_levels": {
                "authority": dict(_AUTHORITY_LEVELS),
                "lifecycle": dict(_LIFECYCLE_LEVELS),
                "version_applicability": dict(_VERSION_LEVELS),
            },
        }


class FeatureReranker:
    """确定性特征重排器。"""

    def __init__(
        self,
        *,
        weights: Mapping[str, int] | None = None,
        version: str = RERANK_PROFILE_VERSION,
    ) -> None:
        self._weights = dict(weights or DEFAULT_FEATURE_WEIGHTS)
        unknown = sorted(set(self._weights) - set(DEFAULT_FEATURE_WEIGHTS))
        if unknown:
            raise ConfigurationError(
                f"未知重排特征 {unknown}；可用特征 {sorted(DEFAULT_FEATURE_WEIGHTS)}"
            )
        missing = sorted(set(DEFAULT_FEATURE_WEIGHTS) - set(self._weights))
        if missing:
            raise ConfigurationError(
                f"重排档案缺少特征 {missing}；缺项会让该维度静默失效，"
                "必须显式置 0 而不是省略"
            )
        self._total = sum(self._weights.values()) or 1
        self.profile = RerankProfile(version=version, weights=dict(self._weights))

    def score(
        self, hit: SearchHit, *, fusion_score: float, anchors: Sequence[str]
    ) -> float:
        features = {
            "exact_anchor": _anchor_feature(hit, anchors),
            "authority": _AUTHORITY_LEVELS.get(hit.authority_level or "", 0.0),
            "version_applicability": _VERSION_LEVELS.get(
                hit.version_status or "", _VERSION_DEFAULT
            ),
            "lifecycle": _LIFECYCLE_LEVELS.get(
                hit.lifecycle_state or "", _LIFECYCLE_DEFAULT
            ),
            "fusion": fusion_score,
        }
        weighted = sum(self._weights[name] * value for name, value in features.items())
        return round(weighted / self._total, 6)


def _anchor_feature(hit: SearchHit, anchors: Sequence[str]) -> float:
    """精确锚点匹配（REF-002：精确符号/标题匹配应高于纯语义相似结果）。"""
    if not anchors:
        return 0.0
    folded = {anchor.casefold() for anchor in anchors if anchor}
    for value in (hit.symbol_name, hit.title, hit.section_path):
        if value and value.casefold() in folded:
            return 1.0
    return 0.0
