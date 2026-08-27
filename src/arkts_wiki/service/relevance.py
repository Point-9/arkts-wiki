"""相关性判定（SEA-009 / SEA-016）。

把「这条候选算不算相关」从检索服务里独立出来，因为它是一条**有版本、有证据**
的策略，而不是散落在装配代码里的一个比较运算。

判定分两层，缺一不可：

1. **覆盖率**：查询的判定单元有多大比例出现在候选的索引文本里。
2. **区分度**：查询里最稀有的那个判定单元是否出现在候选里。

只有第 1 层是不够的，这一点有实测证据。P4 的关键词通道用 trigram，中文双字词
（「页面」「跳转」）根本召不回来，语料外查询因此「碰巧」拿到了 0 结果，
correct_no_result_rate=1.0 看着很好，其实只是 SEA-005 缺陷的副产物。P5 修好中文
切分后，真实情况暴露出来：

- ``React Native 桥接 原生模块 注册``：react 在语料中只有 4 篇文档，
  但「桥接/原生/模块/注册」各有几百到上万篇，覆盖率 4/6=0.67 越过 0.6，
  于是一个本该无解的问题拿到了 5 条 ArkTS 文档。
- ``Jetpack Compose 迁移 自动 转换工具``：jetpack 文档频率为 0，
  其余五个通用词全部命中，覆盖率 5/6=0.83。

纯 IDF 加权也救不回来：把上面两例按 ``log((N+1)/(df+1))`` 加权后仍有 0.66 与 0.68，
依然越过 0.6。真正起决定作用的事实是**查询中最具区分度的词在语料里没有支撑**，
所以把它提升为一条独立的必要条件，而不是继续调那个 0.6。

这条规则没有可调常数：不是「df 低于多少」，而是「df 最低的那个单元必须命中」。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from ..analysis import TextAnalyzer
from ..index.backends.base import TermStatistics

__all__ = [
    "RELEVANCE_RULE_COVERAGE",
    "RELEVANCE_RULE_DISCRIMINATIVE",
    "RelevanceJudge",
    "Verdict",
]

RELEVANCE_RULE_COVERAGE = "min_term_coverage"
RELEVANCE_RULE_DISCRIMINATIVE = "discriminative_unit_present"


@dataclass(frozen=True, slots=True)
class Verdict:
    coverage: float
    discriminative_ok: bool
    reason: str

    @property
    def eligible(self) -> bool:
        return self.discriminative_ok


class RelevanceJudge:
    """一次查询构建一次，供该查询的全部候选复用。

    统计只取一次：文档频率与候选无关，逐候选去查会把一次 O(1) 的词表查找
    变成成百上千次。
    """

    def __init__(
        self,
        query: str,
        *,
        analyzer: TextAnalyzer,
        min_coverage: float,
        statistics: TermStatistics | None = None,
        require_discriminative_unit: bool = True,
    ) -> None:
        self._analyzer = analyzer
        self._min_coverage = min_coverage
        self._units = analyzer.units(query)
        self._statistics = statistics
        self._required = self._pick_discriminative(
            self._units, statistics, require_discriminative_unit
        )

    @property
    def units(self) -> tuple[str, ...]:
        return self._units

    @property
    def discriminative_unit(self) -> str | None:
        """本次查询中最具区分度的判定单元；无统计数据时为 ``None``。"""
        return self._required

    @property
    def required_terms(self) -> tuple[str, ...]:
        """可下推到召回的必要词项。"""
        return () if self._required is None else (self._required,)

    @property
    def rules(self) -> tuple[str, ...]:
        rules = [RELEVANCE_RULE_COVERAGE]
        if self._required is not None:
            rules.append(RELEVANCE_RULE_DISCRIMINATIVE)
        return tuple(rules)

    def judge(self, text: str) -> Verdict:
        if not self._units:
            # 查询本身不含可判定词项时，不应把召回结果一律判为低相关。
            return Verdict(1.0, True, "no_query_units")
        analyzed = self._analyzer.analyze(text)
        # 查询侧用规范单元，文档侧就必须同时提供原词项与规范单元，
        # 否则 ``text_input`` 与 ``TextInput`` 会因命名风格而对不上（ref-010）。
        return self.judge_terms(set(analyzed.terms) | set(analyzed.units))

    def judge_symbol(self, text: str) -> Verdict:
        """符号只适用区分度规则，不适用覆盖率。

        覆盖率问的是「这篇文档回应了查询的多少」，对一个光秃的标识符无意义：
        查询「如何使用 Column 布局」对符号 ``Column`` 的覆盖率只有 1/4，
        套用阈值会把正确的符号全部剔掉。而区分度规则问的是「候选里有没有
        查询中最特异的那个词」，对符号同样成立。
        """
        if self._required is None:
            return Verdict(1.0, True, "symbol_match")
        analyzed = self._analyzer.analyze(text)
        available = set(analyzed.terms) | set(analyzed.units)
        if self._required in available:
            return Verdict(1.0, True, "symbol_match")
        return Verdict(
            0.0,
            False,
            f"symbol_match;missing_discriminative_unit={self._required}",
        )

    def judge_terms(self, document_terms: Iterable[str]) -> Verdict:
        if not self._units:
            return Verdict(1.0, True, "no_query_units")
        available = set(document_terms)
        matched = sum(1 for unit in self._units if unit in available)
        coverage = matched / len(self._units)
        if coverage < self._min_coverage:
            return Verdict(coverage, False, f"term_coverage={coverage:.2f}")
        if self._required is not None and self._required not in available:
            return Verdict(
                coverage,
                False,
                f"term_coverage={coverage:.2f};missing_discriminative_unit={self._required}",
            )
        return Verdict(coverage, True, f"term_coverage={coverage:.2f}")

    # ------------------------------------------------------------------

    @staticmethod
    def _pick_discriminative(
        units: Sequence[str],
        statistics: TermStatistics | None,
        enabled: bool,
    ) -> str | None:
        """取文档频率最低的判定单元。

        后端不提供统计时返回 ``None``：宁可放宽，也不能凭猜测的区分度拒结果。
        """
        if not enabled or statistics is None or not units:
            return None
        return min(units, key=lambda unit: (statistics.frequency(unit), unit))

    def inverse_document_frequency(self, unit: str) -> float | None:
        """供诊断与排序特征使用；无统计数据时为 ``None``。"""
        if self._statistics is None:
            return None
        total = self._statistics.total_documents
        return math.log((total + 1) / (self._statistics.frequency(unit) + 1))

    def frequencies(self) -> Mapping[str, int] | None:
        if self._statistics is None:
            return None
        return {unit: self._statistics.frequency(unit) for unit in self._units}
