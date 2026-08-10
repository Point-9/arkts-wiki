"""跨层共享的纯值对象（ARCHITECTURE.md §2.2）。

定位与时间戳同时出现在 L4 候选事实与 L5 附录 F 契约里。若各自定义一份，
「后端给出的页码」与「契约里的页码」就会变成两个可以各自演化的概念，
而这类偏差不会报错。按 §2.2 允许的横切值对象放在包根，两层共用同一定义。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["Locator", "Timestamps"]


@dataclass(frozen=True, slots=True)
class Locator:
    """精确定位（SEA-007）。三种定位方式按来源形态择一或并存。"""

    page: int | None = None
    printed_page: int | None = None
    line_start: int | None = None
    line_end: int | None = None
    anchor: str | None = None

    def is_resolvable(self) -> bool:
        return any(
            value is not None
            for value in (self.page, self.printed_page, self.line_start, self.anchor)
        )


@dataclass(frozen=True, slots=True)
class Timestamps:
    """§9.2 的五类时间。不得合并为一个「最后更新时间」。"""

    upstream_modified_at: str | None = None
    fetched_at: str | None = None
    indexed_at: str | None = None
    manual_edited_at: str | None = None
    last_checked_at: str | None = None
