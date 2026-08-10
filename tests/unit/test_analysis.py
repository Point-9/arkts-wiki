"""文本标准化与分析管线（SEA-015 / SEA-016）。

SEA-015 逐条列出了必须做到的事，因此这里也逐条验证：中文分词与自定义词典、
驼峰与下划线拆分且保留原形、装饰器 `@` 前缀不得丢弃、错误码/十六进制/版本号/包名
整体保留、大小写与全半角归一。
"""

from __future__ import annotations

import pytest

from arkts_wiki.analysis import (
    ANALYZER_PROFILE_VERSION,
    TermDictionary,
    TextAnalyzer,
    coverage_of,
    default_analyzer,
    term_coverage,
)


@pytest.fixture(scope="module")
def analyzer() -> TextAnalyzer:
    return default_analyzer("config")


@pytest.fixture(scope="module")
def bare() -> TextAnalyzer:
    return TextAnalyzer(TermDictionary.empty())


class TestNormalization:
    def test_fullwidth_is_folded(self, analyzer):
        assert analyzer.terms("ＴｅｘｔＩｎｐｕｔ") == analyzer.terms("TextInput")

    def test_case_is_folded(self, analyzer):
        assert "textinput" in analyzer.terms("TEXTINPUT")

    def test_punctuation_only_input_yields_nothing(self, analyzer):
        assert analyzer.terms("——！？…… ") == ()


class TestProtectedTokens:
    def test_decorator_prefix_is_kept(self, analyzer):
        """`@` 前缀不得被丢弃：`@State` 与 `State` 是不同的东西。"""
        terms = analyzer.terms("@State")
        assert "@state" in terms and "state" in terms

    def test_package_name_is_kept_whole(self, analyzer):
        terms = analyzer.terms("@ohos.arkui.UIContext")
        assert "@ohos.arkui.uicontext" in terms
        assert "arkui" in terms and "uicontext" in terms

    def test_version_with_api_level_is_one_token(self, analyzer):
        """`5.0.5(17)` 括号内是 API Level，属同一事实，拆开就失去含义。"""
        assert "5.0.5(17)" in analyzer.terms("compatibleSdkVersion 5.0.5(17)")

    def test_hex_and_error_code_survive(self, analyzer):
        terms = analyzer.terms("错误码 10905112 与 0x2A")
        assert "10905112" in terms and "0x2a" in terms

    def test_short_numbers_are_not_treated_as_error_codes(self, analyzer):
        """四位及以下数字与普通数量无法区分，不做特殊处理。"""
        assert "2024" in analyzer.terms("2024 年")


class TestIdentifierSplitting:
    def test_camel_case_keeps_original_and_pieces(self, analyzer):
        assert set(analyzer.terms("LazyForEach")) >= {"lazyforeach", "lazy", "for", "each"}

    def test_underscore_matches_camel(self, analyzer):
        """M0 已知缺陷 ref-010：`text_input` 应能命中 `TextInput`。"""
        query = set(analyzer.terms("text_input"))
        document = set(analyzer.terms("TextInput"))
        assert query & document == {"text", "input"}

    def test_trailing_digits_stay_with_their_segment(self, analyzer):
        """`ComponentV2` 拆成 `v` + `2` 会让两个碎片都因过短被丢掉。"""
        assert "v2" in analyzer.terms("ComponentV2")

    def test_all_caps_is_not_split_arbitrarily(self, analyzer):
        assert analyzer.terms("TEXTINPUT") == ("textinput",)


class TestChineseSegmentation:
    def test_two_character_words_survive(self, analyzer):
        """trigram 时代长度不足 3 的词项被直接丢弃，这正是 SEA-005 的缺陷来源。"""
        assert set(analyzer.terms("页面跳转")) >= {"页面", "跳转"}

    def test_custom_dictionary_keeps_domain_terms(self, analyzer, bare):
        """自定义词典必须真的改变切分，否则它只是一份没人用的清单。"""
        assert "状态管理" in analyzer.terms("状态管理")
        assert "状态管理" not in bare.terms("状态管理")

    def test_dictionary_terms_are_evidence_backed(self, analyzer):
        assert analyzer.dictionary.version == "arkts-terms-1.0.0"
        assert len(analyzer.dictionary.terms) >= 70


class TestDeterminism:
    def test_same_text_always_yields_the_same_tokens(self, analyzer):
        text = "列表懒加载 LazyForEach 在 @ohos.arkui.UIContext 上的性能优化"
        assert analyzer.analyze(text).tokens == analyzer.analyze(text).tokens

    def test_hmm_is_disabled(self, analyzer):
        """HMM 新词发现会让切分随上下文变化，索引期与查询期可能得到不同结果。"""
        assert analyzer.dictionary.hmm is False

    def test_profile_records_everything_that_affects_tokens(self, analyzer):
        profile = analyzer.profile
        assert profile["analyzer_profile_version"] == ANALYZER_PROFILE_VERSION
        assert profile["tokenizer"] == "jieba-0.42.1"
        assert profile["dictionary_version"] == "arkts-terms-1.0.0"
        assert profile["normalization"] == ["NFKC", "casefold"]


class TestCoverage:
    def test_containment_not_substring(self, analyzer):
        """子串匹配会让「表」命中「表单」，把不相关内容判成相关。"""
        assert term_coverage("表", "表单提交", analyzer) == 0.0
        assert term_coverage("表单", "表单提交", analyzer) == 1.0

    def test_partial_coverage(self, analyzer):
        assert term_coverage("页面 跳转", "页面说明", analyzer) == 0.5

    def test_query_without_terms_is_not_penalised(self, analyzer):
        assert term_coverage("——", "任意文本", analyzer) == 1.0

    def test_coverage_of_accepts_precomputed_terms(self):
        assert coverage_of(("a", "b"), {"a"}) == 0.5
        assert coverage_of((), {"a"}) == 1.0
