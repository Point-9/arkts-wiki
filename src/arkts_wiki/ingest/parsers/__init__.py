"""解析器实现集合。

每个解析器负责一类输入形态，共同满足 SCP-001~004 的语料范围要求：
    markdown  -> 文档正文
    pdf       -> 规范类文档（按章节与页码）
    typescript-> ArkTS/TypeScript 声明与工程代码
    json5     -> 工程配置上下文（DAT-006：不单独成为正文页面）
"""

from .json5_config import Json5ConfigParser
from .markdown import MarkdownParser
from .pdf import PdfParser
from .typescript import ArkTsSourceParser, DeclarationParser

__all__ = [
    "ArkTsSourceParser",
    "DeclarationParser",
    "Json5ConfigParser",
    "MarkdownParser",
    "PdfParser",
]
