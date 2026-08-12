"""把解析产物装配为 :class:`KnowledgeDelta`（L2 → L3）。

装配阶段做三件解析阶段做不到的事，它们都需要**跨快照的全局视图**：

1. **去重**——同一份内容在多个仓库重复出现。只有语言与语料口径都一致才合并；
   中英文正文哈希相同（例如纯代码页）绝不能合并，否则检索会丢掉一个语种（DAT-009 / SCP-011）。
2. **翻译配对**——同 ``translation_key`` 不同语言互为译文。建立关系但**不合并正文**，
   因为两者都是需要被检索到的独立事实（DAT-019）。
3. **符号引用对账**——见 :mod:`.relations`。

装配不改写解析事实：内容哈希、切分边界、定位区间一律原样透传，
只补齐来源继承字段与派生标识。这样 I2 内容指纹才能穿过装配阶段保持不变。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from ..errors import ConfigurationError
from ..identity import chunk_snapshot_url, doc_snapshot_url, hash_parts, symbol_snapshot_url
from ..logging_setup import StageLogger
from .delta import KnowledgeDelta
from .relations import ResolutionReport, SymbolIndex, resolve_symbol_candidates

__all__ = ["DeltaAssembler", "AssemblyReport"]


@dataclass
class AssemblyReport:
    documents: int = 0
    chunks: int = 0
    symbols: int = 0
    relations: int = 0
    metadata_issues: list[dict] = field(default_factory=list)
    resolution: ResolutionReport | None = None

    def to_dict(self) -> dict:
        return {
            "documents": self.documents,
            "chunks": self.chunks,
            "symbols": self.symbols,
            "relations": self.relations,
            "metadata_issues": len(self.metadata_issues),
            "metadata_issues_sample": self.metadata_issues[:20],
            "resolution": self.resolution.to_dict() if self.resolution else None,
        }


# 缺失即无法追溯或无法判定权威性的字段，必须显式上报而非静默接受
_REQUIRED_DOCUMENT_FIELDS = ("title", "language", "doc_type", "authority_level", "raw_hash", "normalized_hash")


class DeltaAssembler:
    """把若干快照的解析产物装配为一个可应用的增量。"""

    def __init__(self, *, upstream_remotes: dict[str, str] | None = None) -> None:
        self._remotes = upstream_remotes or {}
        self._log = StageLogger("knowledge.assembler")

    def assemble(
        self,
        snapshots: Sequence[dict],
        parsed: dict[str, dict[str, list[dict]]],
        *,
        snapshot_files: dict[str, list[dict]] | None = None,
        profiles: dict[str, dict] | None = None,
        graph_relations: Sequence[dict] = (),
        release_base_id: str | None = None,
        symbol_index: SymbolIndex | None = None,
    ) -> tuple[KnowledgeDelta, AssemblyReport]:
        """
        ``snapshots``：快照元数据列表。
        ``parsed``：``snapshot_id`` 到解析产物的映射，键为 documents/chunks/symbols/relations。
        ``graph_relations``：不属于单一快照的关系（如跨工程图谱）。
        """
        delta = KnowledgeDelta(release_base_id=release_base_id)
        report = AssemblyReport()
        documents: list[dict] = []
        seen_repos: set[str] = set()

        if profiles and profiles.get("chunking"):
            delta.records("chunking_profiles").append(self._chunking_profile_row(profiles["chunking"]))

        for snapshot in snapshots:
            records = parsed.get(snapshot["snapshot_id"]) or {}
            files = (snapshot_files or {}).get(snapshot["snapshot_id"], ())
            remote = self._remotes.get(snapshot["repo_path"])
            if snapshot["repo_path"] not in seen_repos:
                delta.records("repositories").append(self._repository_row(snapshot, remote))
                seen_repos.add(snapshot["repo_path"])
            delta.records("source_snapshots").append(self._snapshot_row(snapshot, remote))
            for file in files:
                delta.records("file_revisions").append(self._file_revision_row(snapshot, file))
            for doc in records.get("documents", ()):
                row = self._document_row(doc, snapshot, remote, report)
                documents.append(row)
                delta.records("document_revisions").append(self._document_revision_row(doc, row, snapshot))
            for section in records.get("sections", ()):
                delta.records("sections").append(self._section_row(section, snapshot))
            for chunk in records.get("chunks", ()):
                delta.records("chunks").append(self._chunk_row(chunk, snapshot))
            for symbol in records.get("symbols", ()):
                delta.records("symbols").append(self._symbol_row(symbol, snapshot, remote))
            delta.extend("relations", list(records.get("relations", ())))

        delta.extend("relations", list(graph_relations))

        if symbol_index is not None:
            resolved, resolution = resolve_symbol_candidates(delta.records("relations"), symbol_index)
            delta.upserts["relations"] = resolved
            report.resolution = resolution

        # 去重与译文配对需要全局视野，放在写入后由 knowledge.reconcile 基于全库重算。
        # 在这里按本批次算会让增量批次漏掉未变更的簇成员（见 reconcile 模块说明）。
        delta.extend("documents", documents)
        self._verify_profile_references(delta)

        report.documents = len(documents)
        report.chunks = len(delta.records("chunks"))
        report.symbols = len(delta.records("symbols"))
        report.relations = len(delta.records("relations"))
        delta.report = report.to_dict()

        self._log.info("delta_assembled", **{k: v for k, v in delta.counts().items()})
        return delta, report

    # -- 行构造 ---------------------------------------------------------

    def _verify_profile_references(self, delta: KnowledgeDelta) -> None:
        """切片画像必须能解重引用它的内容。

        文档与切片都带着 ``chunking_profile_version``，并且发布侧的
        ``release_profiles`` 还声明了外键。若这个版本在库里找不到定义，
        发布清单就无法回答“这批内容是按哪套规则切的”。

        只校验**实际被引用的**版本：只装配声明符号时没有切片，
        此时强行要求提供画像只是噪声。
        """
        referenced = {
            row["chunking_profile_version"]
            for row in (*delta.records("documents"), *delta.records("chunks"))
            if row.get("chunking_profile_version")
        }
        if not referenced:
            return
        provided = {row["profile_version"] for row in delta.records("chunking_profiles")}
        missing = sorted(referenced - provided)
        if missing:
            raise ConfigurationError(
                f"切片画像缺失，无法解释内容构建方式: {missing}；"
                f"已提供 {sorted(provided) or '无'}。"
                "请向 assemble() 传入 profiles={'chunking': <config/chunking.json>}"
            )

    def _repository_row(self, snapshot: dict, remote: str | None) -> dict:
        # 不产出 license_status / sync_state：前者由管理员审批（LIC-001），
        # 后者由同步层维护。摄取侧写这两个字段会把已批准的仓库打回待审。
        return {
            "repo_path": snapshot["repo_path"],
            "remote": remote,
            "platform": _platform_of(remote),
            "source_type": snapshot.get("source_kind", "git"),
            "authority_level": snapshot.get("authority_level"),
            "created_at": snapshot.get("created_at"),
        }

    def _chunking_profile_row(self, profile: dict) -> dict:
        return {
            "profile_version": profile["chunking_profile_version"],
            "target_chars": profile.get("target_max_chars"),
            "hard_max_chars": profile.get("hard_max_chars"),
            "min_chars": profile.get("min_chars"),
            "overlap_chars": profile.get("overlap_chars"),
            "atomic_cap_chars": profile.get("atomic_hard_cap_chars"),
            "embed_max_chars": profile.get("embed_text_max_chars"),
            "atomic_rules_json": json.dumps(
                {
                    "atomic_block_kinds": profile.get("atomic_block_kinds") or [],
                    "rules": profile.get("rules") or {},
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            "created_at": profile.get("frozen_at"),
        }

    def _snapshot_row(self, snapshot: dict, remote: str | None) -> dict:
        rules = snapshot.get("rules") or {}
        return {
            "snapshot_id": snapshot["snapshot_id"],
            "source_id": snapshot.get("source_id"),
            "repo_path": snapshot["repo_path"],
            "source_kind": snapshot.get("source_kind", "git"),
            "source_commit": snapshot.get("commit"),
            "content_digest": snapshot.get("content_digest"),
            "source_commit_committed_at": snapshot.get("source_commit_committed_at"),
            "fetched_at": snapshot.get("created_at"),
            "authority_level": snapshot.get("authority_level"),
            "corpus_dialect": snapshot.get("corpus_dialect"),
            "lifecycle_state": snapshot.get("lifecycle_state"),
            "ingest_rules_version": rules.get("ingest_rules_version"),
            "classification_version": rules.get("classification_version"),
            "rules_fingerprint": rules.get("rules_fingerprint"),
            "included_manifest_digest": snapshot.get("included_manifest_digest"),
            "remote": remote,
            "created_at": snapshot.get("created_at"),
        }

    def _document_row(self, doc: dict, snapshot: dict, remote: str | None, report: AssemblyReport) -> dict:
        upstream_url = doc.get("upstream_url") or _upstream_url(remote, snapshot.get("commit"), doc["file_path"])
        upstream_status = doc.get("upstream_url_status") or ("resolved" if upstream_url else "missing")
        record = {
            "document_id": doc["document_id"],
            "revision_id": doc["revision_id"],
            "snapshot_id": snapshot["snapshot_id"],
            "repo_path": snapshot["repo_path"],
            "file_path": doc["file_path"],
            "title": doc.get("title"),
            "language": doc.get("language"),
            "translation_key": doc.get("translation_key"),
            "doc_type": doc.get("doc_type"),
            "source_format": doc.get("source_format", "markdown"),
            "authority_level": doc.get("authority_level") or snapshot.get("authority_level"),
            "corpus_dialect": doc.get("corpus_dialect") or snapshot.get("corpus_dialect"),
            "lifecycle_state": doc.get("lifecycle_state") or snapshot.get("lifecycle_state") or "published",
            "version_status": doc.get("version_status", "unknown"),
            "api_levels": json.dumps(doc.get("api_levels") or [], ensure_ascii=False),
            "arkts_language_version": doc.get("arkts_language_version")
            or snapshot.get("arkts_language_version"),
            "raw_hash": doc.get("raw_hash"),
            "normalized_hash": doc.get("normalized_hash"),
            "bytes": doc.get("bytes"),
            "extent": doc.get("lines") or doc.get("pages"),
            "chunk_count": doc.get("chunks", 0),
            "snapshot_url": doc_snapshot_url(doc["document_id"], doc["revision_id"]),
            "upstream_url": upstream_url,
            "upstream_url_status": upstream_status,
            "source_commit": snapshot.get("commit"),
            "source_commit_committed_at": snapshot.get("source_commit_committed_at"),
            "chunking_profile_version": doc.get("chunking_profile_version"),
        }
        # A normal incremental source may not carry a frozen fetch timestamp.
        # Omitting the column preserves a previously repaired/provenance-complete
        # value during UPDATE; the strict corpus refresh always supplies one.
        if snapshot.get("created_at"):
            record["fetched_at"] = snapshot["created_at"]
        for name in _REQUIRED_DOCUMENT_FIELDS:
            if not record.get(name):
                report.metadata_issues.append({"document_id": record["document_id"], "missing": name})
        if upstream_status not in ("resolved", "pending_admin"):
            report.metadata_issues.append({"document_id": record["document_id"], "missing": "upstream_url"})
        return record

    def _document_revision_row(self, doc: dict, document: dict, snapshot: dict) -> dict:
        return {
            "revision_id": doc["revision_id"],
            "document_id": doc["document_id"],
            "snapshot_id": snapshot["snapshot_id"],
            "blob_oid": doc.get("blob_oid"),
            "raw_hash": document.get("raw_hash"),
            "normalized_hash": document.get("normalized_hash"),
            "source_commit": snapshot.get("commit"),
            "observed_at": snapshot.get("created_at"),
        }

    def _section_row(self, section: dict, snapshot: dict) -> dict:
        """章节由解析器产出，装配层只补齐来源字段。

        不从切片反推：切片丢掉了标题行号与真实层级，而且没有正文的章节
        （只有标题的占位节）根本不会产生切片，反推会让它们凭空消失。
        """
        return {
            "section_id": section["section_id"],
            "document_id": section["document_id"],
            "revision_id": section.get("revision_id"),
            "heading_path": json.dumps(section.get("heading_path") or [], ensure_ascii=False),
            "title": section.get("title"),
            "level": section.get("level"),
            "line_start": section.get("line_start"),
            "line_end": section.get("line_end"),
            "page_start": section.get("page_start"),
            "page_end": section.get("page_end"),
        }

    def _file_revision_row(self, snapshot: dict, file: dict) -> dict:
        return {
            # 自然键是（快照, 路径）。把 decision / blob_oid 编进标识会让规则一改
            # 就新增一行而旧行永不消失，表逐渐变成历次规则试验的沉积层。
            "file_revision_id": hash_parts("file_revision", snapshot["snapshot_id"], file["path"]),
            "snapshot_id": snapshot["snapshot_id"],
            "repo_path": snapshot["repo_path"],
            "file_path": file["path"],
            "category": file.get("category"),
            "ingest_role": file.get("ingest_role"),
            "decision": file.get("decision"),
            "rule": file.get("rule"),
            "reason": file.get("reason"),
            "blob_oid": file.get("blob_oid"),
            "size_bytes": file.get("size"),
            "status": "current",
        }

    def _chunk_row(self, chunk: dict, snapshot: dict) -> dict:
        return {
            "chunk_id": chunk["chunk_id"],
            "document_id": chunk["document_id"],
            "revision_id": chunk["revision_id"],
            "snapshot_id": chunk.get("snapshot_id") or snapshot["snapshot_id"],
            "chunk_index": chunk.get("chunk_index"),
            "heading_path": json.dumps(chunk.get("heading_path") or [], ensure_ascii=False),
            "section_title": chunk.get("section_title"),
            "text": chunk.get("text"),
            "embed_text": chunk.get("embed_text"),
            "content_hash": chunk.get("content_hash"),
            "chars": chunk.get("chars"),
            "line_start": chunk.get("line_start"),
            "line_end": chunk.get("line_end"),
            "page_start": chunk.get("page_start"),
            "page_end": chunk.get("page_end"),
            "printed_page_start": chunk.get("printed_page_start"),
            "printed_page_end": chunk.get("printed_page_end"),
            "locator": chunk.get("locator"),
            "printed_locator": chunk.get("printed_locator"),
            "language": chunk.get("language"),
            "authority_level": chunk.get("authority_level") or snapshot.get("authority_level"),
            "corpus_dialect": chunk.get("corpus_dialect") or snapshot.get("corpus_dialect"),
            "source_format": chunk.get("source_format", "markdown"),
            "chunking_profile_version": chunk.get("chunking_profile_version"),
            "snapshot_url": chunk_snapshot_url(chunk["document_id"], chunk["revision_id"], chunk["chunk_id"]),
        }

    def _symbol_row(self, symbol: dict, snapshot: dict, remote: str | None) -> dict:
        since = symbol.get("since_parsed") or {}
        return {
            "symbol_id": symbol["symbol_id"],
            "snapshot_id": symbol.get("snapshot_id") or snapshot["snapshot_id"],
            "repo_path": symbol.get("repo_path") or snapshot["repo_path"],
            "file_path": symbol.get("file_path"),
            "kind": symbol.get("kind"),
            "name": symbol.get("name"),
            "qualified_name": symbol.get("qualified_name") or symbol.get("name"),
            "parent_qualified_name": symbol.get("parent_qualified_name"),
            "signature": symbol.get("signature"),
            "description": symbol.get("description"),
            "since": symbol.get("since"),
            "since_version_text": since.get("version_text"),
            "since_version_scheme": since.get("version_scheme"),
            "api_level": symbol.get("api_level") or since.get("api_level"),
            "runtime_flavor": symbol.get("runtime_flavor") or since.get("runtime_flavor"),
            "deprecated_since": symbol.get("deprecated_since"),
            "use_instead": symbol.get("use_instead"),
            "syscap": symbol.get("syscap"),
            "is_system_api": _flag(symbol.get("is_system_api")),
            "is_crossplatform": _flag(symbol.get("is_crossplatform")),
            "is_atomicservice": _flag(symbol.get("is_atomicservice")),
            "is_form": _flag(symbol.get("is_form")),
            "arkts_tag": symbol.get("arkts_tag"),
            "arkts_language_version": symbol.get("arkts_language_version"),
            "arkts_language_version_evidence": symbol.get("arkts_language_version_evidence"),
            "version_status": symbol.get("version_status", "unknown"),
            "extraction_mode": symbol.get("extraction_mode"),
            "symbol_confidence": symbol.get("symbol_confidence"),
            "authority_level": symbol.get("authority_level") or snapshot.get("authority_level"),
            "corpus_dialect": symbol.get("corpus_dialect") or snapshot.get("corpus_dialect"),
            "line_start": symbol.get("line_start"),
            "line_end": symbol.get("line_end"),
            "snapshot_url": symbol_snapshot_url(symbol["symbol_id"]),
            "upstream_url": _upstream_url(remote, snapshot.get("commit"), symbol.get("file_path") or ""),
        }

def _flag(value) -> int | None:
    return None if value is None else int(bool(value))


def _upstream_url(remote: str | None, commit: str | None, file_path: str) -> str | None:
    if not remote or not commit or not file_path:
        return None
    base = remote[:-4] if remote.endswith(".git") else remote
    if "gitcode.com" in base or "gitee.com" in base or "github.com" in base:
        return f"{base}/blob/{commit}/{file_path}"


def _platform_of(remote: str | None) -> str | None:
    if not remote:
        return None
    if "github.com" in remote:
        return "github"
    if "gitee.com" in remote:
        return "gitee"
    if "gitcode.com" in remote:
        return "gitcode"
    return "other"
