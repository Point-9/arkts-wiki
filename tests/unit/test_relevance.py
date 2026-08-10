"""相关性判定（SEA-009 / SEA-016）。

这些用例锁的是**规则**，不是某次评测的分数。每条断言都对应一个实测发现，
发现本身记在 config/retrieval.json 的 `relevance_threshold` 与 ARCHITECTURE §8.3。
"""

from __future__ import annotations

import pytest

from arkts_wiki.analysis import TextAnalyzer, term_coverage
from arkts_wiki.index.backends.base import TermStatistics
from arkts_wiki.service.relevance import (
    RELEVANCE_RULE_COVERAGE,
    RELEVANCE_RULE_DISCRIMINATIVE,
    RelevanceJudge,
)


@pytest.fixture(scope="module")
def analyzer() -> TextAnalyzer:
    return TextAnalyzer()


def judge(query, analyzer, frequencies=None, total=164631, min_coverage=0.6):
    statistics = (
        TermStatistics(total_documents=total, document_frequency=frequencies)
        if frequencies is not None
        else None
    )
    return RelevanceJudge(
        query, analyzer=analyzer, min_coverage=min_coverage, statistics=statistics
    )


class TestJudgingUnits:
    """判定单元与召回词项是两组不同的东西。"""

    def test_identifier_subwords_are_recalled_but_do_not_judge(self, analyzer):
        analyzed = analyzer.analyze("UIViewController")
        assert {"ui", "view", "controller"} <= set(analyzed.terms)
        assert analyzed.units == ("uiviewcontroller",)

    def test_naming_style_does_not_split_a_unit(self, analyzer):
        """``text_input`` 与 ``TextInput`` 指的是同一个东西（旧缺陷 ref-010）。"""
        assert analyzer.analyze("text_input").units == analyzer.analyze("TextInput").units

    def test_a_subword_that_also_stands_alone_still_counts(self, analyzer):
        units = analyzer.analyze("UIViewController view").units
        assert "view" in units

    def test_chinese_words_are_units(self, analyzer):
        assert set(analyzer.analyze("页面 跳转").units) == {"页面", "跳转"}


class TestCoverage:
    def test_subword_matches_do_not_manufacture_coverage(self, analyzer):
        """ref-020：ArkUI 文档里全是 ui/view/controller，但没有 UIViewController。"""
        document = "UI 组件 View 布局 Controller 控制器"
        assert term_coverage("UIViewController", document, analyzer) == 0.0

    def test_underscore_query_matches_camel_document(self, analyzer):
        assert term_coverage("text_input", "TextInput 单行文本输入框", analyzer) == 1.0

    def test_containment_not_substring(self, analyzer):
        """查询词「表」不该命中「表单」。"""
        assert term_coverage("表", "表单校验", analyzer) == 0.0

    def test_query_without_units_is_not_penalised(self, analyzer):
        assert term_coverage("！！", "任意内容", analyzer) == 1.0


class TestDiscriminativeUnit:
    """覆盖率救不了语料外查询，区分度可以。"""

    FREQUENCIES = {
        "react": 4,
        "native": 16046,
        "桥接": 733,
        "原生": 288,
        "模块": 11030,
        "注册": 4844,
    }

    def test_rarest_unit_is_required(self, analyzer):
        engine = judge("React Native 桥接 原生模块 注册", analyzer, self.FREQUENCIES)
        assert engine.discriminative_unit == "react"
        assert engine.required_terms == ("react",)
        assert RELEVANCE_RULE_DISCRIMINATIVE in engine.rules

    def test_common_words_alone_cannot_establish_relevance(self, analyzer):
        engine = judge("React Native 桥接 原生模块 注册", analyzer, self.FREQUENCIES)
        verdict = engine.judge("原生 模块 注册 与 桥接 的 说明")
        assert verdict.coverage >= 0.6, "覆盖率本身是够的——这正是它救不了场的原因"
        assert not verdict.eligible
        assert "missing_discriminative_unit=react" in verdict.reason

    def test_candidate_containing_the_rare_unit_passes(self, analyzer):
        engine = judge("React Native 桥接 原生模块 注册", analyzer, self.FREQUENCIES)
        assert engine.judge("React Native 原生 模块 桥接 注册").eligible

    def test_absent_unit_has_frequency_zero_and_wins(self, analyzer):
        engine = judge("Jetpack Compose 迁移", analyzer, {"compose": 263, "迁移": 1216})
        assert engine.discriminative_unit == "jetpack"

    def test_rule_is_skipped_when_backend_has_no_statistics(self, analyzer):
        """没有统计就不能凭猜测的区分度拒结果。"""
        engine = judge("React Native 桥接 原生模块 注册", analyzer)
        assert engine.discriminative_unit is None
        assert engine.required_terms == ()
        assert engine.rules == (RELEVANCE_RULE_COVERAGE,)
        assert engine.judge("原生 模块 注册 与 桥接 的 说明").eligible


class TestSymbolJudging:
    def test_symbols_are_not_subject_to_coverage(self, analyzer):
        """查询「如何使用 Column 布局」对符号 ``Column`` 的覆盖率只有 1/4。"""
        engine = judge(
            "如何使用 Column 布局",
            analyzer,
            {"如何": 900, "使用": 900, "column": 12, "布局": 400},
        )
        assert engine.discriminative_unit == "column"
        assert engine.judge_symbol("Column 容器组件").eligible
        assert not engine.judge("Column 容器组件").eligible

    def test_symbols_still_need_the_discriminative_unit(self, analyzer):
        """ref-020：符号通道的分析词项回退靠子词匹配，必须挡住。"""
        engine = judge("UIViewController", analyzer, {})
        assert not engine.judge_symbol("View 视图基类").eligible
        assert engine.judge_symbol("UIViewController").eligible

    def test_underscore_query_matches_camel_symbol(self, analyzer):
        engine = judge("text_input", analyzer, {"textinput": 30})
        assert engine.judge_symbol("TextInput 单行文本输入框").eligible
