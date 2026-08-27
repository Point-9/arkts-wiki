"""文本标准化与分析管线（SEA-015 / SEA-016）。

**为什么放在包根而不是某一层内**：SEA-015 要求「索引期与查询期 MUST 使用同一
版本化文本标准化管线」。若查询期的词项切分写在服务层、索引期的写在索引层，
两份实现会各自演化，而这类偏差不会报错、只会让检索悄悄变差。
因此与 ``identity.py`` 同等对待：唯一实现，任何层都从这里导入。

管线顺序（顺序本身是规范的一部分，不能调换）：

1. **NFKC 归一** —— 统一全半角与兼容字形；
2. **整体 token 保护** —— 装饰器 ``@State``、包名 ``@ohos.arkui.UIContext``、
   十六进制、版本号 ``5.0.5(17)``、错误码等先被整体摘出。放在分词之前是因为
   任何分词器都会把 ``@ohos.arkui.UIContext`` 拆成碎片，而 SEA-015 明确要求它们整体保留；
3. **代码标识符拆分** —— 驼峰与下划线拆分，**同时保留原形**。
   ``TextInput`` 产出 ``textinput`` / ``text`` / ``input``，
   于是查询 ``text_input`` 能命中 ``TextInput``（这正是 M0 已知缺陷 ref-010）；
4. **中文分词** —— jieba 固定版本 + 版本化自定义词典，关闭 HMM；
5. **大小写归一** —— 全部 casefold。

**相对 M0 trigram 的实质变化**：M0 用 FTS5 的 ``trigram`` 分词器，
它无法匹配长度不足 3 的串，而汉语常用词大量为两字——实测评测集 82 个词项被丢弃 28 个（34%）。
本模块产出真实词项后，该丢弃规则连同为补偿它而存在的「多短语 AND 组合」一起取消。
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable, Sequence

from .errors import ConfigurationError

__all__ = [
    "ANALYZER_PROFILE_VERSION",
    "AnalyzedText",
    "TermDictionary",
    "TextAnalyzer",
    "default_analyzer",
    "analyze_terms",
    "term_coverage",
]

ANALYZER_PROFILE_VERSION = "analyzer-1.0.0-zh"

# 整体保留的 token（SEA-015）。合并为一个带命名组的正则并单次 finditer 扫描：
# 逐个模式反复 search 会对每个 token 重新前向扫描一遍剩余文本，
# 在 1800 字符的切片上退化为平方复杂度——实测 16 万切片跑不完。
# 分支顺序即优先级：同一位置由前面的分支先匹配。
_PROTECTED_KINDS = ("qualified", "hex", "version", "error_code", "identifier")
_PROTECTED = re.compile(
    # 装饰器与包名：`@` 前缀不得被丢弃，`@ohos.arkui.UIContext` 必须整体保留
    r"(?P<qualified>@[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)"
    r"|(?P<hex>0[xX][0-9a-fA-F]+)"
    # 版本号：`5.0.5(17)` 括号内是 API Level，属同一事实，不能拆开
    r"|(?P<version>\d+(?:\.\d+){1,3}(?:\(\d+\))?)"
    # 错误码：连续 5 位以上数字。4 位及以下与普通数量无法区分，不做特殊处理
    r"|(?P<error_code>\d{5,})"
    r"|(?P<identifier>[A-Za-z_$][A-Za-z0-9_$]*)"
)

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
# 数字必须跟着它前面的字母段走：`ComponentV2` 的 `V2`、`ArkTS1` 的 `TS1` 是一个概念，
# 拆成 `v` + `2` 之后两个碎片都会因为过短被丢掉，等于这段信息凭空消失。
_CAMEL = re.compile(r"[A-Z]+\d*(?![a-z])|[A-Z][a-z]+\d*|[a-z]+\d*|\d+")
_MEANINGLESS = re.compile(r"^[\W_]+$", re.UNICODE)

# 单字符 token 只在中日韩范围内保留：英文单字符（a、i、x）几乎不携带检索信息，
# 而中文单字（表、栈、帧）是有效检索词。
_MIN_LATIN_TOKEN = 2


@dataclass(frozen=True, slots=True)
class AnalyzedText:
    """一次分析的产物。

    ``tokens`` 是写入倒排索引的完整流（保留重复，BM25 需要词频）；
    ``terms`` 是去重后的**召回**词项，含标识符拆分出的子词；
    ``units`` 是去重后的**判定**单元，不含子词。
    三者由同一次分析产出，因此不可能出现「用 A 组词召回、用 B 组词判定」的错位。

    ``terms`` 与 ``units`` 分开是必须的：子词对**召回**有用（``text_input`` 要能找到
    ``TextInput``），但它不能充当**相关性证据**。实测用例 ref-020：
    iOS 类名 ``UIViewController`` 在本语料中并不存在，但拆出的 ui/view/controller
    在 ArkUI 文档里遍地都是，覆盖率高达 3/4，于是本应「无结果」的查询拿到了 5 条
    看似自信的答案，直接击穿 AC-SEA-09。判定只认完整标识符后，该查询回到 0 结果。
    """

    tokens: tuple[str, ...]
    terms: tuple[str, ...]
    units: tuple[str, ...] = ()

    def index_text(self) -> str:
        return " ".join(self.tokens)

    def __bool__(self) -> bool:
        return bool(self.tokens)


@dataclass(frozen=True, slots=True)
class TermDictionary:
    version: str
    tokenizer_version: str
    hmm: bool
    terms: tuple[str, ...]

    @classmethod
    def load(cls, path: str) -> "TermDictionary":
        try:
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except OSError as exc:
            raise ConfigurationError(f"术语词典不存在: {path}") from exc
        try:
            tokenizer = payload["tokenizer"]
            return cls(
                version=str(payload["dictionary_version"]),
                tokenizer_version=str(tokenizer["version"]),
                hmm=bool(tokenizer["hmm"]),
                terms=tuple(str(item["term"]) for item in payload["terms"]),
            )
        except (KeyError, TypeError) as exc:
            raise ConfigurationError(f"术语词典格式错误: {exc}") from exc

    @classmethod
    def empty(cls) -> "TermDictionary":
        return cls(version="none", tokenizer_version="0.42.1", hmm=False, terms=())


class TextAnalyzer:
    """索引期与查询期共用的分析器。"""

    def __init__(self, dictionary: TermDictionary | None = None) -> None:
        self.dictionary = dictionary or TermDictionary.empty()
        self._tokenizer = _build_tokenizer(self.dictionary)

    @property
    def profile_version(self) -> str:
        return ANALYZER_PROFILE_VERSION

    @property
    def profile(self) -> dict[str, object]:
        """写入发布清单的分析器档案（SEA-015：变更必须可追溯）。"""
        return {
            "analyzer_profile_version": ANALYZER_PROFILE_VERSION,
            "tokenizer": f"jieba-{self.dictionary.tokenizer_version}",
            "hmm": self.dictionary.hmm,
            "dictionary_version": self.dictionary.version,
            "dictionary_terms": len(self.dictionary.terms),
            "normalization": ["NFKC", "casefold"],
            "protected_token_kinds": list(_PROTECTED_KINDS),
        }

    def analyze(self, text: str) -> AnalyzedText:
        if not text:
            return AnalyzedText((), (), ())
        normalized = unicodedata.normalize("NFKC", text)
        tokens: list[str] = []
        derived: set[str] = set()
        standalone: set[str] = set()
        for chunk in self._split_protected(normalized, tokens, derived, standalone):
            for token in self._cut_cjk(chunk):
                tokens.append(token)
                standalone.add(token)
        kept = tuple(token for token in tokens if _is_useful(token))
        terms = tuple(dict.fromkeys(kept))
        # 同一个词可能既是某标识符的子词、又在查询里独立出现过（如「UIViewController view」），
        # 那就仍然算一个判定单元。
        units = tuple(
            dict.fromkeys(
                _canonical_unit(term)
                for term in terms
                if term in standalone or term not in derived
            )
        )
        return AnalyzedText(kept, terms, units)

    def terms(self, text: str) -> tuple[str, ...]:
        return self.analyze(text).terms

    def units(self, text: str) -> tuple[str, ...]:
        return self.analyze(text).units

    # ------------------------------------------------------------------

    def _split_protected(
        self, text: str, sink: list[str], derived: set[str], standalone: set[str]
    ) -> list[str]:
        """一次扫描摘出整体保留的 token，返回剩余文本片段。"""
        remainder: list[str] = []
        position = 0
        for match in _PROTECTED.finditer(text):
            remainder.append(text[position : match.start()])
            whole, pieces = self._expand_protected(match.lastgroup or "", match.group(0))
            sink.extend(whole)
            sink.extend(pieces)
            standalone.update(whole)
            derived.update(pieces)
            position = match.end()
        remainder.append(text[position:])
        return remainder

    @staticmethod
    def _expand_protected(kind: str, value: str) -> tuple[list[str], list[str]]:
        """返回（可作判定依据的整形，仅供召回的子词）。"""
        if kind in {"hex", "version", "error_code"}:
            return [value.casefold()], []
        if kind == "qualified":
            # `@ohos.arkui.UIContext` -> 整体 + 去 @ 整体（判定），各段及其拆分（召回）
            bare = value.lstrip("@")
            whole = list(dict.fromkeys([value.casefold(), bare.casefold()]))
            pieces: list[str] = []
            for segment in bare.split("."):
                segment_whole, segment_pieces = _split_identifier(segment)
                pieces.extend(segment_whole)
                pieces.extend(segment_pieces)
            return whole, [piece for piece in dict.fromkeys(pieces) if piece not in whole]
        return _split_identifier(value)

    def _cut_cjk(self, text: str) -> Iterable[str]:
        if not text.strip():
            return ()
        result: list[str] = []
        position = 0
        for match in _CJK.finditer(text):
            result.extend(_plain_tokens(text[position : match.start()]))
            result.extend(
                token.casefold()
                for token in self._tokenizer.cut(match.group(0), HMM=self.dictionary.hmm)
            )
            position = match.end()
        result.extend(_plain_tokens(text[position:]))
        return result


def _canonical_unit(token: str) -> str:
    """判定单元的规范形：去掉下划线。

    ``text_input`` 与 ``TextInput`` 指的是同一个东西，命名风格不应让它们在相关性
    判定上分家（旧缺陷 ref-010）。驼峰形归一后本来就没有分隔符，只需把下划线抹平。

    只影响 ``units``，**不影响** ``tokens``：倒排索引的内容因此保持不变，
    不需要重建发布。文档侧在判定时重新分析原文，两边用的是同一套规范形。
    """
    return token.replace("_", "") if "_" in token else token


def _split_identifier(value: str) -> tuple[list[str], list[str]]:
    """驼峰与下划线拆分，**保留原形**（SEA-015）。

    返回（整形，子词）。保留原形是硬要求：只留拆分片段会让 ``TextInput`` 与
    ``InputText`` 变得不可区分；只留原形则 ``text_input`` 永远命中不了 ``TextInput``。

    拆分必须在**归一大小写之前**做：先 casefold 会把驼峰边界抹掉，
    ``TextInput`` 就只剩一个整体 token，下划线查询依旧命中不了它。
    """
    if not value:
        return [], []
    whole = value.casefold()
    pieces = [piece for segment in value.split("_") for piece in _CAMEL.findall(segment)]
    if len(pieces) <= 1:
        return [whole], []
    extras = [
        folded
        for folded in dict.fromkeys(piece.casefold() for piece in pieces)
        if folded != whole
    ]
    return [whole], extras


def _plain_tokens(text: str) -> list[str]:
    return [token.casefold() for token in re.split(r"[\W_]+", text) if token]


def _is_useful(token: str) -> bool:
    if not token or _MEANINGLESS.match(token):
        return False
    if len(token) >= _MIN_LATIN_TOKEN:
        return True
    return bool(_CJK.match(token))


def _build_tokenizer(dictionary: TermDictionary):
    import jieba

    jieba.setLogLevel(60)
    # 私有 Tokenizer 实例而非全局 jieba：全局词典是进程级可变状态，
    # 一处 add_word 会静默改变其它调用方的切分结果。
    tokenizer = jieba.Tokenizer()
    tokenizer.initialize()
    for term in dictionary.terms:
        tokenizer.add_word(term)
    return tokenizer


@lru_cache(maxsize=4)
def default_analyzer(config_dir: str = "config") -> TextAnalyzer:
    """按配置目录加载分析器；同一目录只构建一次（词典加载约 0.5 秒）。"""
    path = os.path.join(config_dir, "term_dictionary.json")
    dictionary = TermDictionary.load(path) if os.path.exists(path) else TermDictionary.empty()
    return TextAnalyzer(dictionary)


def analyze_terms(text: str, analyzer: TextAnalyzer | None = None) -> list[str]:
    """把文本切分为可用于匹配与覆盖率计算的词项。

    查询构造与阈值计算 **必须** 使用同一份词项，否则会出现
    「用 A 组词召回、用 B 组词判定相关」的错位——这正是 SEA-016 所禁止的口径不一致。
    """
    return list((analyzer or default_analyzer()).terms(text))


def term_coverage(
    query: str, text: str, analyzer: TextAnalyzer | None = None
) -> float:
    """查询词项在给定文本中出现的比例。

    ``text`` 必须是 **与索引一致的字段**（当前为 ``embed_text``，含标题与标题路径）。
    SEA-016 记录了改在正文 ``text`` 上计算的后果：标题命中的错误码类文档被全部误剔，
    ``error_code`` 子类 Hit@3 从 1.0 跌至 0.25。调用方不得自行改换字段。

    判定在**分析后的判定单元集合**（``units``，不含标识符子词）上做集合包含，
    而不是原文子串匹配：子串匹配会让查询词 ``表`` 命中 ``表单``，把不相关内容判成相关。
    文档侧仍用完整 ``terms``（含子词），否则 ``text_input`` 查询就匹配不上正文里的 ``TextInput``。

    无可用词项时返回 ``1.0``：查询本身不含可判定词项时，
    不应把召回结果一律判为低相关。
    """
    engine = analyzer or default_analyzer()
    query_units = engine.units(query)
    if not query_units:
        return 1.0
    analyzed = engine.analyze(text)
    document_terms = set(analyzed.terms) | set(analyzed.units)
    return sum(1 for unit in query_units if unit in document_terms) / len(query_units)


def coverage_of(query_terms: Sequence[str], document_terms: Iterable[str]) -> float:
    """已分析词项之间的覆盖率，供批量判定复用已算好的结果。"""
    if not query_terms:
        return 1.0
    available = set(document_terms)
    return sum(1 for term in query_terms if term in available) / len(query_terms)
