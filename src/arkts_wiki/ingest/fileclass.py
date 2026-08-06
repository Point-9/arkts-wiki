"""文件类别判定的唯一事实源（NFR-QLT-003）。

基线盘点与入库判定共用本表，保证两处口径一致；一处用扩展名、另一处用别的规则，
统计与实际入库范围就会对不上，而这种偏差很难被发现。

修改本表必须同时提升 :data:`CLASSIFICATION_VERSION`，并重跑基线与受影响范围。

顺序敏感：``.static.d.ets`` 必须先于 ``.d.ets``，``.d.ets`` 必须先于 ``.ets``，
``.d.ts`` 必须先于 ``.ts``。
"""

from __future__ import annotations

__all__ = [
    "ARKTS_LANGUAGE_VERSION_BY_CATEGORY",
    "CATEGORY_SUFFIXES",
    "CLASSIFICATION_VERSION",
    "DECLARATION_CATEGORIES",
    "classify",
]

CLASSIFICATION_VERSION = "1.0.0"

CATEGORY_SUFFIXES: list[tuple[str, tuple[str, ...]]] = [
    ("static_d_ets", (".static.d.ets",)),
    ("d_ets", (".d.ets",)),
    ("d_ts", (".d.ts",)),
    ("ets", (".ets",)),
    ("ts", (".ts",)),
    ("tsx", (".tsx",)),
    ("md", (".md", ".markdown")),
    ("json5", (".json5",)),
    ("json", (".json",)),
    ("pdf", (".pdf",)),
    ("html", (".html", ".htm")),
    ("js", (".js", ".mjs", ".cjs", ".jsx")),
    ("native", (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".gn", ".gni")),
    ("py", (".py",)),
    ("hml_css", (".hml", ".css")),
    ("image", (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp")),
    ("media", (".mp4", ".mp3", ".wav", ".avi", ".mov", ".webm")),
    ("font", (".ttf", ".otf", ".woff", ".woff2")),
    ("archive", (".zip", ".tar", ".gz", ".7z", ".rar", ".bundle", ".har", ".hap", ".hsp")),
    ("yaml", (".yaml", ".yml")),
    ("txt", (".txt",)),
]

DECLARATION_CATEGORIES = frozenset({"d_ts", "d_ets", "static_d_ets"})

# 声明文件形态到 ArkTS 语言版本的映射（DAT-016）。
# 注意这只是**默认值**：声明内 `@since ... static` 的运行时形态优先（DAT-016b）。
ARKTS_LANGUAGE_VERSION_BY_CATEGORY = {
    "static_d_ets": "1.2",
    "d_ets": "1.1",
    "d_ts": "1.1",
    "ets": "1.1",
    "ts": "1.1",
}


def classify(name: str) -> str:
    lower = name.lower()
    for category, suffixes in CATEGORY_SUFFIXES:
        for suffix in suffixes:
            if lower.endswith(suffix):
                return category
    return "other"
