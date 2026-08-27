"""全量摄取编排（L1 → L2 → L3）。

把已经各自验证过的环节串成一条可执行的链路：

    来源配置 → 快照构建 → 解析路由 → 中间产物落盘 → 装配 → 入库

**为什么中间产物要落盘**：解析是整条链路里最贵的一步（声明文件解析、PDF 文本抽取）。
把它的结果固化下来，装配与入库就可以反复重跑而不必重新解析，
出问题时也能直接比对产物定位到是哪一环改变了行为（I2 的验证方式）。

**为什么不在这里做增量**：增量需要变更集与上一次发布的基线，属于 L1 的职责（P3）。
本模块只负责"给定一批来源，从头跑一遍"，增量链路会复用这里的解析与装配。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..config import ConfigBundle
from ..errors import FailureCollector
from ..knowledge.assembler import AssemblyReport, DeltaAssembler
from ..knowledge.reconcile import ReconcileReport, reconcile_store
from ..knowledge.relations import SymbolIndex
from ..knowledge.store import SqliteKnowledgeStore
from ..knowledge.writer import ApplyResult, DeltaWriter
from ..logging_setup import StageLogger
from ..metrics import metrics, timed
from .cache import ParseCache
from .contracts import ParseContext, ParseResult, SnapshotMeta
from .node_service import NodeParserService, NodeServiceError
from .parsers import (
    ArkTsSourceParser,
    DeclarationParser,
    Json5ConfigParser,
    MarkdownParser,
    PdfParser,
)
from .snapshot import SnapshotBuilder
from .sources import FileTreeSource, GitMirrorSource, SourceReader, SourceUnavailable
from .text import json_line
from . import ParserRegistry

__all__ = ["IngestPipeline", "PipelineResult", "PIPELINE_VERSION"]

PIPELINE_VERSION = "pipeline-1.0.0"

# 解析产物的落盘文件名。与旧脚本保持一致，使新旧产物可直接比对。
_SECTION_FILES = {
    "documents": "documents.jsonl",
    "sections": "sections.jsonl",
    "chunks": "chunks.jsonl",
    "symbols": "symbols.jsonl",
    "relations": "relations.jsonl",
    "configs": "configs.jsonl",
}

# MAN-007：人工文档使用独立命名空间，不得被 Git 同名路径覆盖。
#
# 文档身份是 h(repo_path, file_path)，只要没有来源占用该前缀，Git 语料就**不可能**
# 生成与人工文档相同的标识。这条检查把"不会占用"从约定变成结构事实——
# 靠约定的话，某天新增一个 repo_path 恰好落在前缀下，覆盖会静默发生。
_MANUAL_PREFIX = "manual/"


def _reject_manual_namespace(repo_path: str, source_id: object) -> None:
    if repo_path == "manual" or repo_path.startswith(_MANUAL_PREFIX):
        raise ValueError(
            f"来源 {source_id!r} 的 repo_path {repo_path!r} 落在人工文档命名空间内；"
            "MAN-007 要求人工文档不得被 Git 同名路径覆盖"
        )



@dataclass
class PipelineResult:
    snapshots: list[SnapshotMeta] = field(default_factory=list)
    parsed: dict[str, dict[str, list[dict]]] = field(default_factory=dict)
    snapshot_files: dict[str, list[dict]] = field(default_factory=dict)
    reports: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    deferred: list[dict] = field(default_factory=list)
    unrouted: dict[str, list[str]] = field(default_factory=dict)
    assembly: AssemblyReport | None = None
    applied: ApplyResult | None = None
    reconcile: ReconcileReport | None = None
    integrity: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """知识库是否处于可发布状态。"""
        if self.applied is None:
            return not self.failures
        return (
            self.applied.report.total_collisions == 0
            and all(value == 0 for value in self.integrity.values())
        )

    def counts(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for records in self.parsed.values():
            for section, items in records.items():
                totals[section] = totals.get(section, 0) + len(items)
        return totals

    def to_dict(self) -> dict:
        return {
            "pipeline_version": PIPELINE_VERSION,
            "snapshots": [item.snapshot_id for item in self.snapshots],
            "counts": self.counts(),
            "failures": len(self.failures),
            "deferred": len(self.deferred),
            "unrouted": {key: len(value) for key, value in self.unrouted.items() if value},
            "assembly": self.assembly.to_dict() if self.assembly else None,
            "applied": self.applied.to_dict() if self.applied else None,
            "reconcile": self.reconcile.to_dict() if self.reconcile else None,
            "integrity": self.integrity,
            "ok": self.ok,
        }


class IngestPipeline:
    """从来源配置一路跑到知识库。"""

    def __init__(
        self,
        configs: ConfigBundle,
        *,
        mirror_root: str,
        data_root: str,
        work_root: str,
        parser_service_dir: str | None = None,
        node_service: NodeParserService | None = None,
        source_config: Mapping[str, Any] | None = None,
    ) -> None:
        self._configs = configs
        self._mirror_root = os.path.abspath(mirror_root)
        self._data_root = os.path.abspath(data_root)
        self._work_root = os.path.abspath(work_root)
        # 不从 work_root 推导：工作区是可以指到任意位置的临时目录，
        # 而解析服务是随仓库发布的固定资产，两者没有位置关系。
        self._service_dir = os.path.abspath(
            parser_service_dir
            or os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__))
            ))), "tools", "arkts-parser")
        )
        self._service = node_service
        self._source_config = source_config or self._configs.sources.data
        self._log = StageLogger("ingest.pipeline")

    # -- 目录 -----------------------------------------------------------

    @property
    def snapshot_root(self) -> str:
        return os.path.join(self._work_root, "snapshots")

    @property
    def stage_root(self) -> str:
        return os.path.join(self._work_root, "staging")

    @property
    def parsed_root(self) -> str:
        return os.path.join(self._work_root, "parsed")

    @property
    def cache_root(self) -> str:
        return os.path.join(self._work_root, "cache")

    # -- 编排 -----------------------------------------------------------

    def run(
        self,
        source_ids: Sequence[str] | None = None,
        *,
        db_path: str | None = None,
        document_exclusions: dict[str, dict] | None = None,
    ) -> PipelineResult:
        result = PipelineResult()
        registry = self._build_registry()

        with timed("pipeline.run"):
            for source, reader in self._iter_sources(source_ids, result):
                self._process_source(source, reader, registry, result, document_exclusions or {})
            self._assemble_and_store(result, db_path)

        self._log.info("pipeline_finished", **result.to_dict()["counts"])
        return result

    def _build_registry(self) -> ParserRegistry:
        cache = ParseCache(self.cache_root)
        parsers = [
            MarkdownParser(cache),
            PdfParser(cache),
            Json5ConfigParser(),
        ]
        # Node 服务不可用时不应让整条链路失败：Markdown 与 PDF 仍可正常摄取，
        # 缺失的符号会以未路由文件的形式显式列出，而不是悄悄少一批数据。
        service = self._service or NodeParserService(self._service_dir)
        try:
            service.handshake
        except NodeServiceError as exc:
            self._log.warning("node_service_unavailable", reason=str(exc))
        else:
            parsers.extend([DeclarationParser(service, cache), ArkTsSourceParser(service, cache)])
        return ParserRegistry(parsers)

    def _iter_sources(self, source_ids: Sequence[str] | None, result: PipelineResult):
        wanted = set(source_ids) if source_ids else None
        config = self._source_config
        for source in config.get("git_sources", []):
            if wanted and source["id"] not in wanted:
                continue
            mirror = os.path.join(self._mirror_root, source["repo_path"].replace("/", os.sep) + ".git")
            try:
                yield source, GitMirrorSource(mirror, source.get("ref", "HEAD"))
            except SourceUnavailable as exc:
                result.failures.append({"stage": "source", "item_id": source["id"], "reason": str(exc)})
        for source in config.get("file_sources", []):
            if wanted and source["id"] not in wanted:
                continue
            root = os.path.join(self._data_root, source["root_path"].replace("/", os.sep))
            try:
                yield source, FileTreeSource(root)
            except SourceUnavailable as exc:
                result.failures.append({"stage": "source", "item_id": source["id"], "reason": str(exc)})

    def prepare(
        self,
        source: dict,
        reader: SourceReader,
        document_exclusions: dict[str, dict] | None = None,
    ):
        """构造快照与解析上下文。

        全量与增量共用这一步：两者对“快照长什么样”必须完全一致，
        否则增量结果不可能等于全量重建。
        """
        builder = SnapshotBuilder(
            self._configs.ingest_rules.data,
            snapshot_root=self.snapshot_root,
            stage_root=self.stage_root,
            rules_fingerprint=self._configs.rules_fingerprint,
        )
        repo_path = source.get("repo_path") or source["root_path"]
        _reject_manual_namespace(repo_path, source.get("id"))
        snapshot = builder.build(source, reader, (document_exclusions or {}).get(repo_path, {}))
        ctx = ParseContext(
            snapshot=snapshot.meta,
            stage_dir=snapshot.stage_dir or "",
            profiles={"chunking": dict(self._configs.chunking.data)},
            files=snapshot.files,
        )
        return snapshot, ctx

    def run_incremental(
        self,
        source: dict,
        reader: SourceReader,
        changeset,
        db_path: str,
        *,
        document_exclusions: dict[str, dict] | None = None,
    ):
        """把一个变更集应用到已有知识库。"""
        from .incremental import IncrementalIngest

        snapshot, ctx = self.prepare(source, reader, document_exclusions)
        registry = self._build_registry()
        ingest = IncrementalIngest(
            registry,
            DeltaAssembler(upstream_remotes=self._upstream_remotes()),
        )
        return ingest.apply(
            changeset,
            snapshot.meta,
            ctx,
            db_path,
            profiles={"chunking": dict(self._configs.chunking.data)},
            snapshot_files=[item.to_dict() for item in snapshot.files],
        )

    def _process_source(
        self,
        source: dict,
        reader: SourceReader,
        registry: ParserRegistry,
        result: PipelineResult,
        document_exclusions: dict[str, dict],
    ) -> None:
        snapshot, ctx = self.prepare(source, reader, document_exclusions)
        result.snapshots.append(snapshot.meta)
        result.snapshot_files[snapshot.snapshot_id] = [item.to_dict() for item in snapshot.files]
        result.failures.extend(snapshot.failures)

        included = [item for item in snapshot.files if item.included]
        parsed = registry.parse_all(ctx, included)

        unrouted = registry.unrouted(included)
        if unrouted:
            result.unrouted[snapshot.snapshot_id] = [item.path for item in unrouted]

        result.parsed[snapshot.snapshot_id] = {
            section: list(parsed.records(section)) for section in ParseResult.SECTIONS
        }
        result.failures.extend(parsed.failures)
        result.deferred.extend(parsed.deferred)
        result.reports.append({"snapshot_id": snapshot.snapshot_id, **parsed.report})
        self._write_parsed(snapshot.snapshot_id, parsed)

        metrics.increment("pipeline.sources_processed")
        self._log.info(
            "source_processed",
            snapshot_id=snapshot.snapshot_id,
            included=snapshot.counts["included"],
            unrouted=len(unrouted),
            **parsed.counts(),
        )

    def _write_parsed(self, snapshot_id: str, parsed: ParseResult) -> None:
        directory = os.path.join(self.parsed_root, snapshot_id)
        os.makedirs(directory, exist_ok=True)
        for section, filename in _SECTION_FILES.items():
            records = parsed.records(section)
            path = os.path.join(directory, filename)
            if not records:
                # 空产物也要落盘：缺文件与"确实没有内容"是两回事，
                # 留下空文件才能区分"这一环没跑"和"这一环没产出"。
                open(path, "w", encoding="utf-8").close()
                continue
            with open(path, "wb") as handle:
                for record in records:
                    handle.write(json_line(record))
        with open(os.path.join(directory, "parse_report.json"), "w", encoding="utf-8", newline="\n") as handle:
            json.dump(parsed.report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    def _assemble_and_store(self, result: PipelineResult, db_path: str | None) -> None:
        if not result.snapshots:
            return
        symbols = [
            record
            for records in result.parsed.values()
            for record in records.get("symbols", ())
        ]
        assembler = DeltaAssembler(upstream_remotes=self._upstream_remotes())
        delta, report = assembler.assemble(
            [_meta_to_dict(item) for item in result.snapshots],
            result.parsed,
            snapshot_files=result.snapshot_files,
            profiles={"chunking": dict(self._configs.chunking.data)},
            symbol_index=SymbolIndex.from_records(symbols),
        )
        result.assembly = report
        if db_path is None:
            return
        with SqliteKnowledgeStore(db_path) as store:
            result.applied = DeltaWriter(store).apply(delta)
            # 去重与译文配对需要全局视野，写入后基于全库重算；
            # 全量与增量走同一段代码，I3 才能由构造保证
            result.reconcile = reconcile_store(store)
            store.commit()
            # 写完就走等于把错误留给下游：孤儿行与缺失溯源链接在入库时只是
            # 一次查询，到了检索阶段就表现为“搜得到但打不开”，排查代价完全不同。
            result.integrity = store.check_integrity()
        problems = {key: value for key, value in result.integrity.items() if value}
        if problems:
            self._log.warning("integrity_violations", **problems)
        if result.applied.report.total_collisions:
            self._log.warning(
                "id_collisions_detected", count=result.applied.report.total_collisions
            )

    def _upstream_remotes(self) -> dict[str, str]:
        """Return trusted, versioned repository remotes for provenance URLs."""

        return {
            str(source["repo_path"]): str(source["remote"])
            for source in self._source_config.get("git_sources", [])
            if source.get("repo_path") and source.get("remote")
        }

    def write_run_report(self, result: PipelineResult, path: str) -> None:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        collector = FailureCollector("pipeline")
        for item in result.failures:
            collector.add(item.get("item_id", "?"), item.get("reason", ""), retryable=item.get("retryable", True))
        payload = {
            **result.to_dict(),
            "rules_fingerprint": self._configs.rules_fingerprint,
            "config_versions": self._configs.manifest_versions(),
            "failure_summary": collector.summary(),
            "deferred_samples": result.deferred[:20],
        }
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")


def _meta_to_dict(meta: SnapshotMeta) -> dict:
    return {
        "snapshot_id": meta.snapshot_id,
        "source_id": meta.source_id,
        "repo_path": meta.repo_path,
        "source_kind": meta.source_kind,
        "commit": meta.commit,
        "tree": meta.tree,
        "content_digest": meta.content_digest,
        "included_manifest_digest": meta.content_digest,
        "source_commit_committed_at": meta.source_commit_committed_at,
        "authority_level": meta.authority_level,
        "corpus_dialect": meta.corpus_dialect,
        "lifecycle_state": meta.lifecycle_state,
        "arkts_language_version": meta.arkts_language_version,
        "upstream_url": meta.upstream_url,
        "upstream_url_status": meta.upstream_url_status,
        "created_at": meta.created_at,
        "rules": meta.rules,
    }
