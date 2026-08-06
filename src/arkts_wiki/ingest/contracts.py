"""摄取层内部契约（ARCHITECTURE.md §3.2）。

本模块只定义数据形状，不含任何 IO 与业务逻辑，因此可被 L2 内部各组件
以及测试自由引用而不产生循环依赖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Literal, Sequence
__all__ = [
    "Decision",
    "IngestRole",
    "SnapshotMeta",
    "SnapshotFile",
    "ParseContext",
    "ParseResult",
]

Decision = Literal["included", "excluded", "deferred"]
IngestRole = Literal["document", "declaration", "source", "config"]


@dataclass(frozen=True, slots=True)
class SnapshotMeta:
    """一个固定内容快照的元信息。

    Git 来源以 ``commit`` 标识内容；非 Git 的文件来源以 ``content_digest`` 标识。
    两者不会同时为空，由 SnapshotBuilder 保证。
    """

    snapshot_id: str
    source_id: str
    repo_path: str
    source_kind: Literal["git", "file"] = "git"
    commit: str | None = None
    tree: str | None = None
    content_digest: str | None = None
    source_commit_committed_at: str | None = None
    authority_level: str | None = None
    corpus_dialect: str | None = None
    lifecycle_state: str | None = None
    arkts_language_version: str | None = None
    upstream_url: str | None = None
    upstream_url_status: str | None = None
    created_at: str | None = None
    rules: dict[str, Any] = field(default_factory=dict)

    @property
    def content_key(self) -> str:
        """用于缓存与追溯的内容标识。"""
        key = self.commit or self.content_digest
        if not key:
            raise ValueError(f"快照 {self.snapshot_id} 缺少 commit 与 content_digest")
        return key


@dataclass(frozen=True, slots=True)
class SnapshotFile:
    """快照中的单个条目及其入库判定结果。"""

    path: str
    blob_oid: str | None
    mode: str
    size: int | None
    category: str
    decision: Decision
    rule: str | None = None
    reason: str | None = None
    exclusion_id: str | None = None
    ingest_role: IngestRole | None = None
    arkts_language_version: str | None = None
    config_role: str | None = None

    @property
    def included(self) -> bool:
        return self.decision == "included"

    def to_dict(self) -> dict:
        data = {
            "path": self.path,
            "blob_oid": self.blob_oid,
            "mode": self.mode,
            "size": self.size,
            "category": self.category,
            "decision": self.decision,
            "rule": self.rule,
            "reason": self.reason,
        }
        if self.exclusion_id is not None:
            data["exclusion_id"] = self.exclusion_id
        if self.ingest_role is not None:
            data["ingest_role"] = self.ingest_role
        if self.arkts_language_version is not None:
            data["arkts_language_version"] = self.arkts_language_version
        if self.config_role is not None:
            data["config_role"] = self.config_role
        return data


@dataclass(frozen=True, slots=True)
class ParseContext:
    """解析器可见的全部上下文。

    解析器**不得**访问上下文之外的全局状态，以保证同输入同输出（DAT-011）。

    ``files`` 是本快照全部文件的只读视图。路由模型规定一个文件只交给一个解析器，
    但工程关系（模块↔文件↔配置↔文档）必须跨文件才能建立，
    因此全局视图放在上下文而不是放宽路由（ARCHITECTURE.md §3.2.1）。
    """

    snapshot: SnapshotMeta
    stage_dir: str
    profiles: dict[str, Any] = field(default_factory=dict)
    files: tuple["SnapshotFile", ...] = ()

    def profile(self, name: str) -> Any:
        if name not in self.profiles:
            raise KeyError(f"解析上下文缺少配置 {name}；应由调用方在构造 ParseContext 时提供")
        return self.profiles[name]

    def included_files(self) -> list["SnapshotFile"]:
        return [item for item in self.files if item.included]

    def with_files(self, files: Sequence["SnapshotFile"]) -> "ParseContext":
        return ParseContext(
            snapshot=self.snapshot,
            stage_dir=self.stage_dir,
            profiles=self.profiles,
            files=tuple(files),
        )
        return self.profiles[name]


@dataclass(slots=True)
class ParseResult:
    """单个解析器对一批文件的产出。

    ``failures`` 与 ``report`` 是一等产物而非附属信息：
    失败必须可追溯与可重试（DAT-010），报告承载解析率等验收指标（NFR-QLT-001）。
    """

    parser_id: str
    parser_version: str
    documents: list[dict] = field(default_factory=list)
    sections: list[dict] = field(default_factory=list)
    chunks: list[dict] = field(default_factory=list)
    symbols: list[dict] = field(default_factory=list)
    relations: list[dict] = field(default_factory=list)
    configs: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    deferred: list[dict] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)

    SECTIONS = ("documents", "sections", "chunks", "symbols", "relations", "configs")

    def records(self, section: str) -> list[dict]:
        if section not in self.SECTIONS:
            raise KeyError(f"未知记录类别: {section}")
        return getattr(self, section)

    def iter_sections(self) -> Iterator[tuple[str, list[dict]]]:
        for section in self.SECTIONS:
            yield section, getattr(self, section)

    def counts(self) -> dict[str, int]:
        return {
            **{section: len(records) for section, records in self.iter_sections()},
            "failures": len(self.failures),
            "deferred": len(self.deferred),
        }

    def extend(self, other: "ParseResult") -> "ParseResult":
        for section in self.SECTIONS:
            getattr(self, section).extend(getattr(other, section))
        self.failures.extend(other.failures)
        self.deferred.extend(other.deferred)
        return self

    @classmethod
    def merge(cls, results: Sequence["ParseResult"], *, parser_id: str = "merged") -> "ParseResult":
        merged = cls(parser_id=parser_id, parser_version="")
        for result in results:
            merged.extend(result)
        merged.report = {"merged_from": [r.parser_id for r in results]}
        return merged


def included_files(files: Iterable[SnapshotFile]) -> list[SnapshotFile]:
    return [item for item in files if item.included]
