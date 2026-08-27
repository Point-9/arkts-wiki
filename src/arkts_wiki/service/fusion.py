"""跨通道融合（SEA-001）。

关键词的 BM25、符号的匹配档位与向量的余弦相似度分处三个不可比的量纲：
BM25 越小越相关且无上界，余弦落在 [-1, 1]，匹配档位是序数。把它们直接加权求和
需要先标定归一化系数，而当前只有机器构造的临时标注，在其上标定等于把过拟合
固化进配置（与 ARCHITECTURE §8.2 反对加权求和的理由相同）。

因此采用 **Reciprocal Rank Fusion**：只用各通道内的名次，不用分数本身。
它没有需要标定的参数——``k`` 是文献惯例常数 60，用于压低单通道极端名次的影响，
而不是从数据里学出来的权重。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

__all__ = ["FUSION_PROFILE_VERSION", "RRF_K", "FusionProfile", "reciprocal_rank_fusion"]

FUSION_PROFILE_VERSION = "fusion-rrf-1.0.0"

RRF_K = 60


@dataclass(frozen=True, slots=True)
class FusionProfile:
    """写入发布清单的融合档案。"""

    version: str = FUSION_PROFILE_VERSION
    method: str = "reciprocal_rank_fusion"
    k: int = RRF_K

    def to_dict(self) -> dict[str, object]:
        return {
            "fusion_profile_version": self.version,
            "method": self.method,
            "k": self.k,
            "rationale": (
                "只使用通道内名次，不使用原始分数，因此无需在缺乏人工标注的情况下"
                "标定跨通道归一化系数；k=60 为文献惯例常数，不是学习到的权重"
            ),
        }


def reciprocal_rank_fusion(
    ranked_by_channel: Mapping[str, Sequence[str]], *, k: int = RRF_K
) -> dict[str, float]:
    """返回每个主键的 RRF 分数（越大越相关）。

    ``ranked_by_channel`` 的值必须是**该通道内按相关性降序**排好的主键序列。
    传入未排序的集合会让融合退化为「命中通道数」，而那不是 RRF。
    """
    scores: dict[str, float] = {}
    for keys in ranked_by_channel.values():
        for position, key in enumerate(keys):
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + position + 1)
    return scores
