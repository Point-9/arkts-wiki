"""解析器基类与注册表（ARCHITECTURE.md §6 L2）。

设计取舍：解析接口按**批**而非按单文件定义。原因有三：
  * TypeScript 解析需要复用常驻子进程，逐文件调用会退化为进程往返；
  * PDF 与工程配置需要跨文件聚合（如模块归属、章节归属）；
  * 批接口天然承载失败隔离与报告汇总，避免调用方重复实现。

单文件可缓存的解析器通过 ``FileParser`` 得到缓存与失败隔离的默认实现，
无需各自重复这套骨架。
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from typing import ClassVar, Iterable, Sequence

from ..errors import ContractViolation
from ..logging_setup import StageLogger
from ..metrics import metrics
from .cache import CacheKey, ParseCache
from .contracts import ParseContext, ParseResult, SnapshotFile

__all__ = ["Parser", "FileParser", "ParserRegistry"]


class Parser(ABC):
    """解析器接口。

    实现必须满足：同一 ``ParseContext`` 与同一批文件重复调用产生相同结果
    （DAT-011），且单文件失败不得中断整批处理（DAT-010）。
    """

    parser_id: ClassVar[str]
    parser_version: ClassVar[str]
    accepts_roles: ClassVar[frozenset[str]] = frozenset()
    accepts_categories: ClassVar[frozenset[str]] = frozenset()

    def accepts(self, file: SnapshotFile) -> bool:
        if not file.included:
            return False
        if self.accepts_categories and file.category not in self.accepts_categories:
            return False
        if self.accepts_roles and (file.ingest_role or "") not in self.accepts_roles:
            return False
        return True

    def profile_key(self, ctx: ParseContext) -> str:
        """影响解析结果的配置指纹，参与缓存键。默认无配置依赖。"""
        return "none"

    @abstractmethod
    def parse(self, ctx: ParseContext, files: Sequence[SnapshotFile]) -> ParseResult:
        """解析一批文件并返回结果。"""

    def _new_result(self) -> ParseResult:
        return ParseResult(parser_id=self.parser_id, parser_version=self.parser_version)


class FileParser(Parser):
    """逐文件解析且结果只依赖单文件内容的解析器基类。

    子类只需实现 :meth:`parse_file`；缓存命中、失败隔离、指标记录由基类统一处理，
    保证所有解析器在这些横切行为上完全一致。
    """

    def __init__(self, cache: ParseCache | None = None) -> None:
        self._cache = cache
        self._log = StageLogger("ingest.parser", parser_id=self.parser_id)

    @abstractmethod
    def parse_file(self, ctx: ParseContext, file: SnapshotFile, abs_path: str) -> dict[str, list[dict]]:
        """解析单个文件，返回按类别分组的记录。

        可用类别为 ``ParseResult.SECTIONS`` 加 ``deferred``。``deferred`` 用于
        可识别但本轮无法入库的输入（例如无可提取文本的扫描件），
        它既不是解析失败也不得静默丢弃，必须进入人工处理清单（DAT-004）。

        抛出异常即视为该文件解析失败，由基类记录到 ``failures`` 并继续处理其余文件。
        """

    def parse(self, ctx: ParseContext, files: Sequence[SnapshotFile]) -> ParseResult:
        result = self._new_result()
        profile = self.profile_key(ctx)
        cache_hits = 0

        for file in files:
            if not self.accepts(file):
                continue
            key = (
                CacheKey.for_file(
                    self.parser_id,
                    self.parser_version,
                    profile,
                    blob_oid=file.blob_oid,
                    repo_path=ctx.snapshot.repo_path,
                    file_path=file.path,
                    content_key=ctx.snapshot.content_key,
                )
                if (self._cache is not None and file.blob_oid)
                else None
            )
            if key is not None:
                cached = self._cache.get(key)
                if cached is not None:
                    _absorb(result, cached)
                    cache_hits += 1
                    continue

            abs_path = os.path.join(ctx.stage_dir, file.path.replace("/", os.sep))
            try:
                sections = self.parse_file(ctx, file, abs_path)
            except Exception as exc:  # noqa: BLE001 - 单文件失败必须隔离（DAT-010）
                result.failures.append(
                    {
                        "stage": f"parse:{self.parser_id}",
                        "item_id": file.path,
                        "reason": f"{type(exc).__name__}: {exc}",
                        "retryable": True,
                    }
                )
                metrics.increment("ingest.parse_failures", parser=self.parser_id)
                continue

            _absorb(result, sections)
            if key is not None:
                self._cache.put(key, sections)

        result.report.update(
            {
                "parser_id": self.parser_id,
                "parser_version": self.parser_version,
                "profile_key": profile,
                "cache_hits": cache_hits,
                "counts": result.counts(),
            }
        )
        metrics.increment("ingest.cache_hits", cache_hits, parser=self.parser_id)
        return result


def _absorb(result: ParseResult, sections: dict[str, list[dict]]) -> None:
    for section, records in sections.items():
        if section == "deferred":
            result.deferred.extend(records)
            continue
        if section not in ParseResult.SECTIONS:
            raise ContractViolation(f"解析器返回了未知记录类别: {section}")
        result.records(section).extend(records)


class ParserRegistry:
    """按文件的类别与角色把文件路由到解析器。

    一个文件最多由一个解析器处理。若多个解析器同时接受同一文件，视为配置错误
    而非按顺序取首个——静默取首个会让路由结果依赖注册顺序，难以排查。
    """

    __slots__ = ("_parsers",)

    def __init__(self, parsers: Iterable[Parser] = ()) -> None:
        self._parsers: list[Parser] = []
        for parser in parsers:
            self.register(parser)

    def register(self, parser: Parser) -> None:
        if any(existing.parser_id == parser.parser_id for existing in self._parsers):
            raise ContractViolation(f"解析器标识重复: {parser.parser_id}")
        self._parsers.append(parser)

    def __len__(self) -> int:
        return len(self._parsers)

    def __iter__(self):
        return iter(self._parsers)

    def resolve(self, file: SnapshotFile) -> Parser | None:
        matches = [parser for parser in self._parsers if parser.accepts(file)]
        if not matches:
            return None
        if len(matches) > 1:
            raise ContractViolation(
                f"文件 {file.path} 同时被多个解析器接受: {[p.parser_id for p in matches]}"
            )
        return matches[0]

    def route(self, files: Sequence[SnapshotFile]) -> dict[str, list[SnapshotFile]]:
        """把文件分配到各解析器，返回 parser_id 到文件列表的映射。"""
        routed: dict[str, list[SnapshotFile]] = {}
        for file in files:
            parser = self.resolve(file)
            if parser is None:
                continue
            routed.setdefault(parser.parser_id, []).append(file)
        return routed

    def unrouted(self, files: Sequence[SnapshotFile]) -> list[SnapshotFile]:
        """列出已判定入库但无解析器接受的文件。

        这类文件必须被显式看见：它们要么需要新解析器，要么摄取规则有误，
        不应静默消失（DAT-010）。
        """
        return [file for file in files if file.included and self.resolve(file) is None]

    def parse_all(self, ctx: ParseContext, files: Sequence[SnapshotFile]) -> ParseResult:
        merged = ParseResult(parser_id="registry", parser_version="")
        reports: dict[str, dict] = {}
        routed = self.route(files)
        for parser in self._parsers:
            batch = routed.get(parser.parser_id)
            if not batch:
                continue
            result = parser.parse(ctx, batch)
            merged.extend(result)
            reports[parser.parser_id] = result.report

        skipped = self.unrouted(files)
        merged.report = {
            "parsers": reports,
            "unrouted_files": [file.path for file in skipped[:50]],
            "unrouted_count": len(skipped),
            "counts": merged.counts(),
        }
        return merged
