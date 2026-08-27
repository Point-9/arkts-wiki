"""发布级派生检索资产（SEA-004 / SEA-015）。

附录 F 要求的若干过滤维度在 P2 知识事实里没有对应列（平台、来源类型、发布时间），
SEA-015 要求的词法分析在 P2 摄取期也没有做过。两者只能**从现有 P2 事实派生并重建
派生检索索引**，不得迁移 P2 核心模型、不得重新摄取语料。
因此派生结果落在与 ``index_release_id`` 绑定的发布资产里：

```
work/releases/<release_id>/
  facets.db      过滤 facet + 分析后词项倒排（chunk_terms_fts / symbol_terms_fts）
  vectors.npy    语义通道向量（float32，行序与 vector_ids.json 一致）
  vector_ids.json
```

sidecar 里有什么，就只声明什么：没有分析索引就没有真正的词法检索，
没有向量文件就没有语义通道。:meth:`SearchBackend.capabilities` 必须据此如实缩减。
"""

from __future__ import annotations

import os
from typing import Iterable

__all__ = [
    "FACET_SCHEMA_VERSION",
    "FACETS_TABLE",
    "FACETS_DDL",
    "FACET_COLUMNS",
    "CHUNK_TERMS_TABLE",
    "SYMBOL_TERMS_TABLE",
    "TERMS_DDL",
    "PLATFORM_SEPARATOR",
    "VECTORS_FILE",
    "VECTOR_IDS_FILE",
    "encode_platforms",
    "decode_platforms",
    "vector_asset_paths",
    "has_vector_assets",
    "APPLICABILITY_MODES",
]

FACET_SCHEMA_VERSION = "search-facets-2.0.0"

FACETS_TABLE = "search_facets"
CHUNK_TERMS_TABLE = "chunk_terms_fts"
SYMBOL_TERMS_TABLE = "symbol_terms_fts"

VECTORS_FILE = "vectors.npy"
VECTOR_IDS_FILE = "vector_ids.json"

# 多值平台用分隔符包裹存储而非 JSON 数组：json_each 依赖 SQLite 的 JSON1 扩展，
# 而检索路径不应对可选编译特性下注。包裹分隔符使 LIKE '%|harmonyos|%' 不会
# 把 harmonyos_next 之类的前缀误判为命中。
PLATFORM_SEPARATOR = "|"

# 分析器已经把 `@ohos.arkui.uicontext`、`5.0.5(17)`、`text_input` 作为整体 token 产出，
# FTS5 若再用默认的 unicode61 切一遍就会把它们重新打碎——SEA-015 要求整体保留的
# 那批 token 会在最后一步功亏一篑。因此把这些字符登记为 token 字符。
_TOKEN_CHARS = "@._$()-"
_TOKENIZE = f"unicode61 remove_diacritics 0 tokenchars '{_TOKEN_CHARS}'"

FACET_COLUMNS = (
    "result_kind",
    "primary_id",
    "platforms",
    "platform_basis",
    "platform_rule_version",
    "api_level_min",
    "api_level_max",
    "sdk_version",
    "published_at",
    "source_id",
    "source_kind",
    "manual_revision",
)

FACETS_DDL = f"""
CREATE TABLE IF NOT EXISTS {FACETS_TABLE}(
  result_kind           TEXT NOT NULL,
  primary_id            TEXT NOT NULL,
  platforms             TEXT NOT NULL,
  platform_basis        TEXT,
  platform_rule_version TEXT,
  api_level_min         INTEGER,
  api_level_max         INTEGER,
  sdk_version           TEXT,
  published_at          TEXT,
  source_id             TEXT,
  source_kind           TEXT,
  manual_revision       TEXT,
  PRIMARY KEY(result_kind, primary_id)
);
"""

TERMS_DDL = f"""
CREATE VIRTUAL TABLE IF NOT EXISTS {CHUNK_TERMS_TABLE} USING fts5(
  chunk_id UNINDEXED, tokens, tokenize="{_TOKENIZE}");
CREATE VIRTUAL TABLE IF NOT EXISTS {SYMBOL_TERMS_TABLE} USING fts5(
  symbol_id UNINDEXED, tokens, tokenize="{_TOKENIZE}");
"""

# 覆盖率分母的适用性判定模式（config/search_capabilities.json 的 applicable_when）。
APPLICABILITY_MODES = ("all", "chunk_only", "has_document", "git_only")


def encode_platforms(platforms: Iterable[str]) -> str:
    values = [item for item in dict.fromkeys(platforms) if item]
    if not values:
        return ""
    return PLATFORM_SEPARATOR + PLATFORM_SEPARATOR.join(values) + PLATFORM_SEPARATOR


def decode_platforms(encoded: str | None) -> tuple[str, ...]:
    if not encoded:
        return ()
    return tuple(item for item in encoded.split(PLATFORM_SEPARATOR) if item)


def vector_asset_paths(directory: str) -> tuple[str, str]:
    return os.path.join(directory, VECTORS_FILE), os.path.join(directory, VECTOR_IDS_FILE)


def has_vector_assets(directory: str) -> bool:
    return all(os.path.exists(path) for path in vector_asset_paths(directory))
