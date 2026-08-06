"""ArkTS/TypeScript 解析器（DAT-005、DAT-007、DAT-017、DAT-018）。

两个解析器共用一个常驻 Node 服务：

* :class:`DeclarationParser` —— 声明文件精确解析，是 API 签名的事实源（DAT-017）。
  逐文件可缓存，因此复用 ``FileParser`` 的缓存与失败隔离骨架。
* :class:`ArkTsSourceParser` —— 工程代码容错解析。它必须先看完整个快照才能知道
  哪些名字是本工程自己定义的组件，因此覆写批接口，缓存由自身管理：
  缓存的是**单文件解析事实**（符号与引用），跨文件推导出的关系不进缓存。
"""

from __future__ import annotations

import os
from collections import Counter
from typing import Sequence

from ...identity import relation_id
from ...logging_setup import StageLogger
from ...metrics import metrics
from ..cache import CacheKey, ParseCache
from ..contracts import ParseContext, ParseResult, SnapshotFile
from ..node_service import NodeParserService
from .json5_config import file_key
from .. import FileParser, Parser

__all__ = ["DeclarationParser", "ArkTsSourceParser", "SDK_MODULE_PREFIXES"]

# OpenHarmony SDK 模块说明符前缀；其余一律按工程内部模块处理
SDK_MODULE_PREFIXES = ("@ohos.", "@kit.", "@system.", "@arkts.", "@hms.")

DEFAULT_SERVICE_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "tools", "arkts-parser")
)


def _snapshot_context(ctx: ParseContext) -> dict:
    snapshot = ctx.snapshot
    return {
        "snapshot_id": snapshot.snapshot_id,
        "repo_path": snapshot.repo_path,
        "commit": snapshot.commit,
        "authority_level": snapshot.authority_level,
        "corpus_dialect": snapshot.corpus_dialect,
    }


class _NodeBacked:
    """共享 Node 服务的解析器混入。"""

    def __init__(self, service: NodeParserService | None = None) -> None:
        self._service = service or NodeParserService(DEFAULT_SERVICE_DIR)

    @property
    def service(self) -> NodeParserService:
        return self._service

    def _service_profile(self, kind: str) -> str:
        """把服务端版本纳入缓存键。

        TypeScript 版本或语法中和规则一变，解析结果就可能变；不纳入缓存键会让
        旧结果被错误复用，且这种错误极难察觉。
        """
        info = self._service.handshake
        parser_info = (info.get("parsers") or {}).get(kind, {})
        return "|".join(
            [
                str(info.get("protocol")),
                str(info.get("typescript_version")),
                str(parser_info.get("version")),
                str(parser_info.get("neutralization")),
            ]
        )


class DeclarationParser(_NodeBacked, FileParser):
    """`.d.ts` / `.d.ets` / `*.static.d.ets` 精确解析。"""

    parser_id = "declaration"
    parser_version = "1.0.0"
    accepts_roles = frozenset({"declaration"})

    def __init__(self, service: NodeParserService | None = None, cache: ParseCache | None = None) -> None:
        _NodeBacked.__init__(self, service)
        FileParser.__init__(self, cache=cache)

    def profile_key(self, ctx: ParseContext) -> str:
        return self._service_profile("declaration")

    def parse_file(self, ctx: ParseContext, file: SnapshotFile, abs_path: str) -> dict[str, list[dict]]:
        response = self._service.parse("declaration", ctx.stage_dir, file.path, _snapshot_context(ctx))
        return {"symbols": response["records"].get("symbols", [])}


class ArkTsSourceParser(_NodeBacked, Parser):
    """`.ets` / `.ts` 工程代码容错解析与工程引用关系构建。"""

    parser_id = "arkts_source"
    parser_version = "1.0.0"
    accepts_roles = frozenset({"source"})

    def __init__(self, service: NodeParserService | None = None, cache: ParseCache | None = None) -> None:
        _NodeBacked.__init__(self, service)
        self._cache = cache
        self._log = StageLogger("ingest.parser", parser_id=self.parser_id)

    def profile_key(self, ctx: ParseContext) -> str:
        return self._service_profile("source")

    def parse(self, ctx: ParseContext, files: Sequence[SnapshotFile]) -> ParseResult:
        result = self._new_result()
        profile = self.profile_key(ctx)
        context = _snapshot_context(ctx)
        cache_hits = 0
        usages: list[dict] = []
        by_mode: Counter[str] = Counter()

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
            sections = self._cache.get(key) if key is not None else None
            if sections is not None:
                cache_hits += 1
            else:
                try:
                    response = self._service.parse("source", ctx.stage_dir, file.path, context)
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
                sections = {
                    "symbols": response["records"].get("symbols", []),
                    "usages": response["records"].get("usages", []),
                }
                if key is not None:
                    self._cache.put(key, sections)

            result.symbols.extend(sections.get("symbols", []))
            for usage in sections.get("usages", []):
                usages.append(usage)
                by_mode[usage.get("extraction_mode", "unknown")] += 1

        result.relations.extend(self._build_relations(ctx, result.symbols, usages, result.report))
        result.report.update(
            {
                "parser_id": self.parser_id,
                "parser_version": self.parser_version,
                "profile_key": profile,
                "cache_hits": cache_hits,
                "by_extraction_mode": dict(by_mode),
                "counts": result.counts(),
            }
        )
        metrics.increment("ingest.cache_hits", cache_hits, parser=self.parser_id)
        return result

    def _build_relations(
        self,
        ctx: ParseContext,
        symbols: Sequence[dict],
        usages: Sequence[dict],
        report: dict,
    ) -> list[dict]:
        snapshot = ctx.snapshot
        local_components = {sym["name"] for sym in symbols if sym.get("kind") == "component"}
        relations: list[dict] = []
        candidates: Counter[str] = Counter()

        def add(kind: str, source: str, target: str, confidence: float, evidence: str, **extra) -> None:
            relations.append(
                {
                    "schema_version": 1,
                    "relation_id": relation_id(kind, source, target),
                    "kind": kind,
                    "source": source,
                    "target": target,
                    "confidence": confidence,
                    "evidence": evidence,
                    "repo_path": snapshot.repo_path,
                    "snapshot_id": snapshot.snapshot_id,
                    **extra,
                }
            )

        for usage in usages:
            file_ref = file_key(snapshot.repo_path, usage["file_path"])
            for imported in usage.get("imports", []) or []:
                specifier = imported["module"]
                if specifier.startswith(SDK_MODULE_PREFIXES):
                    add(
                        "file_imports_sdk_module",
                        file_ref,
                        f"sdk_module:{specifier}",
                        1.0,
                        f"显式 import，第 {imported['line']} 行",
                        imported_names=imported["names"],
                    )
                else:
                    add(
                        "file_imports_local",
                        file_ref,
                        f"local_module:{specifier}",
                        1.0,
                        f"显式 import，第 {imported['line']} 行",
                    )
            for component, count in (usage.get("component_usage") or {}).items():
                if component in local_components:
                    add(
                        "file_uses_local_component",
                        file_ref,
                        f"symbol:{component}",
                        1.0,
                        f"同工程内定义，出现 {count} 次",
                    )
                else:
                    # 是否为 SDK 符号需跨快照才能判定，留给 L3 对账（ARCHITECTURE §3.2.3）
                    add(
                        "file_uses_symbol_candidate",
                        file_ref,
                        f"symbol:{component}",
                        0.0,
                        f"调用点名称，出现 {count} 次；未做类型解析，待与符号索引对账",
                        occurrences=count,
                        resolution="pending",
                    )
                    candidates[component] += count

        report["local_components"] = len(local_components)
        report["pending_symbol_candidates"] = len(candidates)
        return relations
