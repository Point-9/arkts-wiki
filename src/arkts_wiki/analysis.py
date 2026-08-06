"""文本分析管线（SEA-015 / SEA-016）。

**为什么放在包根而不是某一层内**：SEA-015 要求「索引期与查询期 MUST 使用同一
版本化文本标准化管线」。若查询期的词项切分写在服务层、索引期的写在摄取层，
两份实现会各自演化，而这类偏差不会报错、只会让检索悄悄变差。
因此与 ``identity.py`` 同等对待：唯一实现，任何层都从这里导入。

**M0 的真实状态**（不要粉饰）：索引侧使用 SQLite FTS5 的 ``trigram`` 分词器，
它按字符三元组切分，**不存在词法分析**。因此本模块目前只覆盖查询期：

* 为 trigram 构造 MATCH 表达式（子串匹配，需按词拆分再 AND 组合）；
* 为 SEA-009 阈值计算词项覆盖率。

SEA-015 要求的中文词典、驼峰拆分、装饰器 ``@`` 前缀保留、包名整体 token 等，
需要真正的分析器链，属于 P5（OpenSearch 自定义分析器）。在此之前
``chunks.analyzer_profile_version`` 保持为空是**准确的**，不应填入伪版本号。
"""

from __future__ import annotations

__all__ = [
    "QUERY_ANALYZER_VERSION",
    "MIN_TERM_LENGTH",
    "analyze_terms",
    "term_coverage",
]

QUERY_ANALYZER_VERSION = "query-analyzer-1.0.0-trigram"

# trigram 分词器的最小可匹配长度。短于此值的词项无法通过 MATCH 命中，
# 保留它们只会让整个 AND 表达式恒为空集。
MIN_TERM_LENGTH = 3


def analyze_terms(text: str) -> list[str]:
    """把查询切分为可用于匹配与覆盖率计算的词项。

    查询构造与阈值计算 **必须** 使用同一份词项，否则会出现
    「用 A 组词召回、用 B 组词判定相关」的错位——这正是 SEA-016 所禁止的字段/口径不一致。
    """
    return [token for token in text.split() if len(token) >= MIN_TERM_LENGTH]


def term_coverage(query: str, text: str) -> float:
    """查询词项在给定文本中出现的比例。

    ``text`` 必须是 **与索引一致的字段**（M0 为 ``embed_text``，含标题与标题路径）。
    SEA-016 记录了改在正文 ``text`` 上计算的后果：标题命中的错误码类文档被全部误剔，
    ``error_code`` 子类 Hit@3 从 1.0 跌至 0.25。调用方不得自行改换字段。

    无可用词项时返回 ``1.0``：查询本身不含可判定词项时，
    不应把召回结果一律判为低相关。
    """
    terms = analyze_terms(query)
    if not terms:
        return 1.0
    lowered = (text or "").lower()
    return sum(1 for term in terms if term.lower() in lowered) / len(terms)
