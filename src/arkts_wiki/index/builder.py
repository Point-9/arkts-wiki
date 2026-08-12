"""L4 索引构建与发布（SEA-004 / SEA-017 / §3.4 / §9.2）。

产出与 ``index_release_id`` 绑定的发布资产：

```
work/releases/<release_id>/
  facets.db          派生检索字段（平台、来源类型、发布时间…）的只读 sidecar
  capabilities.json  冻结的 search-capabilities-1.0.0 声明
  manifest.json      知识摘要、规则版本、发布闸门结论
```

**为什么派生而不是回写 P2**：SEA-004 允许「从现有 P2 知识事实派生过滤字段并重建
派生检索索引」，同时禁止为此迁移 P2 核心模型。派生结果随发布一起冻结、可整体重建，
而回写知识表会让「事实」与「按当前规则算出来的值」混为一谈。

**为什么覆盖率在构建期算**：能力声明是「当前发布可兑现能力的事实」。
若在服务启动时实时计算，同一个 release 在两台机器上就可能对外承诺不同的能力。
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..analysis import ANALYZER_PROFILE_VERSION, TextAnalyzer, default_analyzer
from ..errors import ConfigurationError
from ..identity import hash_parts
from ..logging_setup import StageLogger
from ..service.capabilities import (
    CAPABILITIES_VERSION,
    CORE_FILTER_FIELDS,
    FilterCapability,
    SearchCapabilities,
)
from .backends.base import RECALL_KEYWORD, RECALL_SYMBOL, RECALL_VECTOR
from .embeddings import Embedder, VectorCache
from .facets import (
    APPLICABILITY_MODES,
    CHUNK_TERMS_TABLE,
    FACET_SCHEMA_VERSION,
    FACETS_DDL,
    FACETS_TABLE,
    SYMBOL_TERMS_TABLE,
    TERMS_DDL,
    encode_platforms,
    vector_asset_paths,
)
from .platforms import PLATFORM_UNKNOWN, PlatformApplicabilityResolver

__all__ = [
    "INDEX_BUILDER_VERSION",
    "BuildResult",
    "IndexBuilder",
    "ReleaseRegistry",
    "release_dir",
]

INDEX_BUILDER_VERSION = "index-builder-2.2.0"

_UNRESOLVED_VERSION_STATUSES = ("explicit_unparsed", "unknown")

# §9.2 的条件必填矩阵。键是 source_kind，值是该来源类型必须解析到的字段。
_REQUIRED_BY_SOURCE_KIND: Mapping[str, tuple[str, ...]] = {
    "git": ("upstream_url", "source_commit", "source_commit_committed_at", "fetched_at"),
    "file_external": ("upstream_url", "fetched_at"),
    "manual_external": ("upstream_url", "manual_revision", "edited_at"),
    "manual_internal": ("manual_revision", "edited_at"),
    "ai_draft": (),
}

_ISSUE_SAMPLE_LIMIT = 5


def release_dir(work_root: str, release_id: str) -> str:
    return os.path.join(work_root, "releases", release_id)


@dataclass(slots=True)
class BuildResult:
    release_id: str
    directory: str
    knowledge_digest: str
    capabilities: SearchCapabilities
    counts: dict[str, int] = field(default_factory=dict)
    blocking_issues: list[dict[str, Any]] = field(default_factory=list)
    analyzer_profile: dict[str, Any] = field(default_factory=dict)
    embedding_profile: dict[str, Any] | None = None

    @property
    def validation_passed(self) -> bool:
        return not self.blocking_issues

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "directory": self.directory,
            "knowledge_digest": self.knowledge_digest,
            "counts": dict(self.counts),
            "analyzer_profile": dict(self.analyzer_profile),
            "embedding_profile": self.embedding_profile,
            "validation_passed": self.validation_passed,
            "blocking_issues": list(self.blocking_issues),
        }


@dataclass(slots=True)
class _Row:
    """构建期的统一行视图：chunk 与 symbol 共用同一套派生与统计逻辑。"""

    result_kind: str
    primary_id: str
    repo_path: str | None
    file_path: str | None
    corpus_dialect: str | None
    has_document: bool
    language: str | None
    doc_type: str | None
    authority_level: str | None
    lifecycle_state: str | None
    arkts_language_version: str | None
    version_status: str | None
    api_level_min: int | None
    api_level_max: int | None
    published_at: str | None
    upstream_url: str | None
    upstream_url_status: str | None
    source_commit: str | None
    source_commit_committed_at: str | None
    fetched_at: str | None
    edited_at: str | None
    manual_revision: str | None = None
    is_crossplatform: bool = False
    syscap: str | None = None
    index_text: str = ""


class IndexBuilder:
    """从知识库派生检索资产并冻结能力声明。"""

    @property
    def index_builder_version(self) -> str:
        """Stable build-identity input consumed by managed publication flows."""
        return INDEX_BUILDER_VERSION

    @property
    def search_contract_version(self) -> str:
        """Search response contract frozen into this builder's release identity."""
        return _search_contract_version()

    def __init__(
        self,
        capabilities_config: Mapping[str, Any],
        sources_config: Mapping[str, Any],
        *,
        rules_fingerprint: str = "",
        retrieval_profile_version: str = "",
        analyzer: TextAnalyzer | None = None,
        embedder: Embedder | None = None,
    ) -> None:
        self._config = capabilities_config
        self._resolver = PlatformApplicabilityResolver(
            capabilities_config["platform_applicability"]
        )
        self._filters = tuple(capabilities_config["filters"])
        self._rules_fingerprint = rules_fingerprint
        self._retrieval_profile_version = retrieval_profile_version
        self._sources = _source_index(sources_config)
        self._analyzer = analyzer or default_analyzer()
        self._embedder = embedder
        self._log = StageLogger("index.builder")

        declared = {str(item["field"]) for item in self._filters}
        missing = [name for name in CORE_FILTER_FIELDS if name not in declared]
        if missing:
            raise ConfigurationError(
                f"能力登记表缺少 SEA-004 核心过滤维度 {missing}；"
                "缺项会让发布悄悄少承诺一项 M1 必备能力"
            )
        bad_modes = [
            str(item["applicable_when"])
            for item in self._filters
            if item.get("applicable_when") not in APPLICABILITY_MODES
        ]
        if bad_modes:
            raise ConfigurationError(
                f"未知的适用性判定模式 {bad_modes}；可选 {list(APPLICABILITY_MODES)}"
            )

    # ------------------------------------------------------------------

    def build(
        self,
        db_path: str,
        work_root: str,
        *,
        release_id: str | None = None,
        vector_cache_root: str | None = None,
    ) -> BuildResult:
        if not os.path.exists(db_path):
            raise ConfigurationError(f"知识库不存在: {db_path}")

        from ..knowledge.store import SqliteKnowledgeStore

        with SqliteKnowledgeStore(db_path, create=False) as store:
            knowledge_digest = store.knowledge_digest()

        resolved_id = release_id or self._derive_release_id(knowledge_digest)
        directory = release_dir(work_root, resolved_id)
        os.makedirs(directory, exist_ok=True)
        facets_path = os.path.join(directory, "facets.db")
        if os.path.exists(facets_path):
            os.remove(facets_path)

        counts: Counter[str] = Counter()
        covered: Counter[str] = Counter()
        applicable: Counter[str] = Counter()
        issues: Counter[str] = Counter()
        samples: dict[str, list[str]] = {}
        vector_ids: list[str] = []
        vector_texts: list[str] = []

        connection = sqlite3.connect(_read_only_uri(os.path.abspath(db_path)), uri=True)
        facets = sqlite3.connect(facets_path)
        try:
            facets.executescript(FACETS_DDL)
            facets.executescript(TERMS_DDL)
            for row in self._iter_rows(connection):
                counts[row.result_kind] += 1
                source = self._sources.get(row.repo_path or "")
                source_id = source["id"] if source else None
                source_kind = source["kind"] if source else None
                if source is None:
                    self._record_issue(
                        issues, samples, "source_not_registered", row.primary_id
                    )
                decision = self._resolver.resolve(
                    repo_path=row.repo_path,
                    file_path=row.file_path,
                    corpus_dialect=row.corpus_dialect,
                    is_crossplatform=row.is_crossplatform,
                    syscap=row.syscap,
                )
                facets.execute(
                    f"INSERT OR REPLACE INTO {FACETS_TABLE}"
                    " (result_kind, primary_id, platforms, platform_basis,"
                    "  platform_rule_version, api_level_min, api_level_max, sdk_version,"
                    "  published_at, source_id, source_kind, manual_revision)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        row.result_kind,
                        row.primary_id,
                        encode_platforms(decision.platforms),
                        decision.basis,
                        self._resolver.rule_version,
                        row.api_level_min,
                        row.api_level_max,
                        # SDK 版本在 P2 事实里没有对应字段，此处保持 NULL。
                        # 填一个推测值会让 sdk_version 过滤看起来可用而实际是编造。
                        None,
                        row.published_at,
                        source_id,
                        source_kind,
                        row.manual_revision,
                        ),
                )
                # SEA-015：索引期与查询期共用同一分析器，此处产出的 token 流
                # 正是查询期 build_fts_query 要匹配的东西。
                analyzed = self._analyzer.analyze(row.index_text)
                table = (
                    CHUNK_TERMS_TABLE if row.result_kind == "chunk" else SYMBOL_TERMS_TABLE
                )
                column = "chunk_id" if row.result_kind == "chunk" else "symbol_id"
                facets.execute(
                    f"INSERT INTO {table} ({column}, tokens) VALUES (?,?)",
                    (row.primary_id, analyzed.index_text()),
                )
                if self._embedder is not None and row.result_kind == "chunk":
                    vector_ids.append(row.primary_id)
                    vector_texts.append(row.index_text)
                self._accumulate(row, decision, source_kind, covered, applicable)
                self._check_release_gate(row, source_kind, issues, samples)
            facets.commit()
        finally:
            facets.close()
            connection.close()

        embedding_profile, vector_stats = self._build_vectors(
            directory, vector_cache_root or work_root, vector_ids, vector_texts
        )
        counts.update(vector_stats)
        capabilities = self._freeze_capabilities(
            resolved_id, covered, applicable, vectors=embedding_profile is not None
        )
        result = BuildResult(
            release_id=resolved_id,
            directory=directory,
            knowledge_digest=knowledge_digest,
            capabilities=capabilities,
            counts=dict(counts),
            analyzer_profile=dict(self._analyzer.profile),
            embedding_profile=embedding_profile,
            blocking_issues=[
                {
                    "code": code,
                    "count": total,
                    "samples": samples.get(code, []),
                    "requirement": _ISSUE_REQUIREMENTS[code],
                }
                for code, total in sorted(issues.items())
            ],
        )
        self._write_assets(result, db_path)
        self._log.info(
            "index_release_built",
            release_id=resolved_id,
            validation_passed=result.validation_passed,
            **result.counts,
        )
        return result

    # ------------------------------------------------------------------
    # 行读取
    # ------------------------------------------------------------------

    def _iter_rows(self, connection: sqlite3.Connection) -> Iterator[_Row]:
        chunk_sql = """
            SELECT c.chunk_id, c.language, c.authority_level, c.corpus_dialect,
                   c.embed_text, c.text,
                   d.repo_path, d.file_path, d.corpus_dialect AS doc_dialect,
                   d.api_levels, d.arkts_language_version, d.version_status,
                   d.doc_type, d.lifecycle_state, d.source_commit,
                   d.source_commit_committed_at, d.upstream_url, d.upstream_url_status,
                   d.fetched_at, d.edited_at,
                   json_extract(m.revision_history_json, '$.current.manual_revision')
                       AS manual_revision
            FROM chunks c JOIN documents d ON c.document_id = d.document_id
            LEFT JOIN manual_documents m ON m.document_id = d.document_id
        """
        for row in _dict_rows(connection, chunk_sql):
            low, high = _api_level_range(row["api_levels"])
            yield _Row(
                result_kind="chunk",
                primary_id=row["chunk_id"],
                repo_path=row["repo_path"],
                file_path=row["file_path"],
                corpus_dialect=row["corpus_dialect"] or row["doc_dialect"],
                has_document=True,
                language=row["language"],
                doc_type=row["doc_type"],
                authority_level=row["authority_level"],
                lifecycle_state=row["lifecycle_state"],
                arkts_language_version=row["arkts_language_version"],
                version_status=row["version_status"],
                api_level_min=low,
                api_level_max=high,
                published_at=row["source_commit_committed_at"],
                upstream_url=row["upstream_url"],
                upstream_url_status=row["upstream_url_status"],
                source_commit=row["source_commit"],
                source_commit_committed_at=row["source_commit_committed_at"],
                fetched_at=row["fetched_at"],
                edited_at=row["edited_at"],
                manual_revision=row["manual_revision"],
                # embed_text 含标题与标题路径，是 SEA-016 认定的“与索引一致的字段”。
                index_text=row["embed_text"] or row["text"] or "",
            )

        symbol_sql = """
            SELECT s.symbol_id, s.repo_path, s.file_path, s.corpus_dialect,
                   s.api_level, s.arkts_language_version, s.version_status,
                   s.authority_level, s.is_crossplatform, s.syscap,
                   s.name, s.qualified_name, s.signature, s.description,
                   COALESCE(s.upstream_url, d.upstream_url, ss.remote)
                       AS resolved_upstream_url,
                   CASE
                     WHEN COALESCE(s.upstream_url, d.upstream_url, ss.remote) IS NOT NULL
                       THEN 'resolved'
                     ELSE COALESCE(d.upstream_url_status, 'missing')
                   END AS resolved_upstream_url_status,
                   d.document_id, d.doc_type, d.lifecycle_state,
                   COALESCE(d.source_commit, ss.source_commit) AS resolved_source_commit,
                   COALESCE(d.source_commit_committed_at, ss.source_commit_committed_at)
                       AS resolved_source_commit_committed_at,
                   COALESCE(d.fetched_at, ss.fetched_at, ss.created_at)
                       AS resolved_fetched_at,
                   d.edited_at
            FROM symbols s
            LEFT JOIN documents d
                   ON d.repo_path = s.repo_path AND d.file_path = s.file_path
            LEFT JOIN source_snapshots ss ON ss.snapshot_id = s.snapshot_id
        """
        for row in _dict_rows(connection, symbol_sql):
            level = row["api_level"]
            # 大多数声明符号不对应 documents 行；snapshot 是它们的固定 commit、
            # commit 时间和抓取时间的事实来源。只看文档侧会把整批符号误报缺失。
            yield _Row(
                result_kind="symbol",
                primary_id=row["symbol_id"],
                repo_path=row["repo_path"],
                file_path=row["file_path"],
                corpus_dialect=row["corpus_dialect"],
                has_document=row["document_id"] is not None,
                # 符号记录没有自然语言属性，按版本化适用性规则视为 not_applicable。
                language=None,
                doc_type=row["doc_type"],
                authority_level=row["authority_level"],
                lifecycle_state=row["lifecycle_state"],
                arkts_language_version=row["arkts_language_version"],
                version_status=row["version_status"],
                api_level_min=level,
                api_level_max=level,
                published_at=row["resolved_source_commit_committed_at"],
                upstream_url=row["resolved_upstream_url"],
                upstream_url_status=row["resolved_upstream_url_status"],
                source_commit=row["resolved_source_commit"],
                source_commit_committed_at=row[
                    "resolved_source_commit_committed_at"
                ],
                fetched_at=row["resolved_fetched_at"],
                edited_at=row["edited_at"],
                is_crossplatform=bool(row["is_crossplatform"]),
                syscap=row["syscap"],
                index_text=" ".join(
                    part
                    for part in (
                        row["name"],
                        row["qualified_name"],
                        row["signature"],
                        row["description"],
                    )
                    if part
                ),
            )

    def _build_vectors(
        self, directory: str, work_root: str, ids: Sequence[str], texts: Sequence[str]
    ) -> tuple[dict[str, Any] | None, dict[str, int]]:
        """生成语义通道向量资产。

        向量只覆盖切片：符号记录是名字与签名，没有可供语义匹配的自然语言语义，
        把它们强行嵌入只会让向量通道返回一堆名字相似而语义无关的符号。
        这一范围限制会写进发布清单，不得隐瞄。

        向量过内容寻址缓存（:class:`VectorCache`）：重建时只嵌入真正变化的切片。
        实测同一文本在不同批次与位置上的输出逐位相同，因此命中缓存与重算等价，
        发布资产不因是否命中缓存而改变。
        """
        if self._embedder is None:
            return None, {}
        import numpy as np

        vectors_path, ids_path = vector_asset_paths(directory)
        cache = VectorCache(work_root, self._embedder)
        matrix, stats = cache.resolve(texts, log=self._log)
        self._log.info("embedding_cache", fingerprint=cache.fingerprint, **stats)
        np.save(vectors_path, matrix)
        _write_json(ids_path, {"ids": list(ids)})
        profile = dict(self._embedder.profile())
        profile["covered_result_kinds"] = ["chunk"]
        profile["vector_count"] = len(ids)
        # 缓存命中率是**本次构建的统计**，不属于向量的冻结档案。
        # 写进档案会让同一发布号的清单每次构建都不一样，而清单应当描述资产本身。
        return profile, {
            "vectors_reused": stats["reused"],
            "vectors_embedded": stats["embedded"],
        }

    # ------------------------------------------------------------------
    # 覆盖率（SEA-004）
    # ------------------------------------------------------------------

    def _accumulate(
        self,
        row: _Row,
        decision: Any,
        source_kind: str | None,
        covered: Counter[str],
        applicable: Counter[str],
    ) -> None:
        for spec in self._filters:
            name = str(spec["field"])
            if not _is_applicable(str(spec["applicable_when"]), row, source_kind):
                continue
            applicable[name] += 1
            if _is_covered(name, row, decision):
                covered[name] += 1

    def _freeze_capabilities(
        self,
        release_id: str,
        covered: Counter[str],
        applicable: Counter[str],
        *,
        vectors: bool,
    ) -> SearchCapabilities:
        filters: list[FilterCapability] = []
        for spec in self._filters:
            name = str(spec["field"])
            threshold = spec.get("coverage_threshold")
            total = applicable[name]
            hit = covered[name]
            coverage = round(hit / total, 4) if total else None
            if threshold is None:
                # 核心过滤器不使用覆盖率闸门：覆盖统计仅作质量诊断（SEA-004）。
                enabled = True
            else:
                enabled = bool(total and coverage is not None and coverage >= threshold)
            filters.append(
                FilterCapability(
                    field=name,
                    operators=tuple(spec["operators"]),
                    unknown_policy=str(spec["unknown_policy"]),
                    applicability_rule_version=str(spec["applicability_rule_version"]),
                    covered_count=hit,
                    applicable_count=total,
                    measured_coverage=coverage,
                    coverage_threshold=None if threshold is None else float(threshold),
                    enabled=enabled,
                )
            )
        channels = [RECALL_KEYWORD, RECALL_SYMBOL]
        if vectors:
            channels.append(RECALL_VECTOR)
        return SearchCapabilities(
            contract_version=CAPABILITIES_VERSION,
            index_release_id=release_id,
            supported_channels=tuple(channels),
            filters=tuple(filters),
            max_limit=int(self._config["max_limit"]),
            rerank_enabled=bool(self._config["rerank_enabled"]),
        )

    # ------------------------------------------------------------------
    # 发布闸门（§9.2）
    # ------------------------------------------------------------------

    def _check_release_gate(
        self,
        row: _Row,
        source_kind: str | None,
        issues: Counter[str],
        samples: dict[str, list[str]],
    ) -> None:
        if source_kind is None:
            return
        required = _REQUIRED_BY_SOURCE_KIND.get(source_kind, ())
        for name in required:
            if getattr(row, name, None) is None:
                self._record_issue(issues, samples, f"missing_{name}", row.primary_id)
        if "upstream_url" in required and row.upstream_url_status != "resolved":
            self._record_issue(
                issues, samples, "upstream_url_unresolved", row.primary_id
            )

    @staticmethod
    def _record_issue(
        issues: Counter[str], samples: dict[str, list[str]], code: str, item_id: str
    ) -> None:
        issues[code] += 1
        bucket = samples.setdefault(code, [])
        if len(bucket) < _ISSUE_SAMPLE_LIMIT:
            bucket.append(item_id)

    # ------------------------------------------------------------------

    def _derive_release_id(self, knowledge_digest: str) -> str:
        """由输入确定性导出：同一知识库 + 同一规则重复构建得到同一个发布号。

        分析器与词典版本必须参与：SEA-015 规定分词器变更要触发派生索引重建，
        若发布号不变，新旧索引会写到同一个目录而无从区分。
        """
        return "rel-" + hash_parts(
            "index_release",
            knowledge_digest,
            self._rules_fingerprint,
            FACET_SCHEMA_VERSION,
            self._resolver.rule_version,
            ANALYZER_PROFILE_VERSION,
            self._analyzer.dictionary.version,
            str(self._embedder.model_id if self._embedder else "no-vectors"),
            json.dumps(
                self._embedder.profile() if self._embedder else {}, sort_keys=True
            ),
            _search_contract_version(),
            INDEX_BUILDER_VERSION,
            length=16,
        )

    def _write_assets(self, result: BuildResult, db_path: str) -> None:
        _write_json(
            os.path.join(result.directory, "capabilities.json"),
            result.capabilities.to_dict(),
        )
        _write_json(
            os.path.join(result.directory, "manifest.json"),
            {
                "release_id": result.release_id,
                "index_builder_version": INDEX_BUILDER_VERSION,
                "search_contract_version": _search_contract_version(),
                "facet_schema_version": FACET_SCHEMA_VERSION,
                "platform_rule_version": self._resolver.rule_version,
                "analyzer_profile": result.analyzer_profile,
                "embedding_profile": result.embedding_profile,
                "capabilities_profile_version": str(
                    self._config["search_capabilities_profile_version"]
                ),
                "retrieval_profile_version": self._retrieval_profile_version,
                "rules_fingerprint": self._rules_fingerprint,
                "knowledge_digest": result.knowledge_digest,
                "knowledge_db": os.path.abspath(db_path),
                "counts": result.counts,
                "validation_passed": result.validation_passed,
                "blocking_issues": result.blocking_issues,
                "built_at": _utcnow(),
            },
        )


class ReleaseRegistry:
    """`index_releases` 的登记与指针切换（§3.4：激活是原子指针切换）。"""

    def __init__(self, store: Any) -> None:
        self._store = store

    def record(self, result: BuildResult) -> None:
        self._store.upsert(
            "index_releases",
            [
                {
                    "release_id": result.release_id,
                    "knowledge_digest": result.knowledge_digest,
                    "manifest_path": os.path.join(result.directory, "manifest.json"),
                    "quality_metrics_json": json.dumps(
                        result.to_dict(), ensure_ascii=False
                    ),
                    "validation_passed": int(result.validation_passed),
                    "built_at": _utcnow(),
                }
            ],
        )
        self._store.commit()

    def activate(self, release_id: str) -> None:
        rows = self._store.fetch(
            "SELECT validation_passed FROM index_releases WHERE release_id = ?",
            [release_id],
        )
        if not rows:
            raise ConfigurationError(f"发布不存在: {release_id}")
        if not rows[0][0]:
            raise ConfigurationError(
                f"{release_id} 未通过发布闸门，不得激活。"
                "§9.2 规定外部内容的必填来源链接未解决时不得发布；"
                "请先补录来源链接或按 §3.4 登记缺口后重建"
            )
        current = self.active_release()
        self._deactivate_all()
        self._store.upsert(
            "index_releases",
            [
                {
                    "release_id": release_id,
                    "is_active": 1,
                    "activated_at": _utcnow(),
                    "parent_release_id": current,
                }
            ],
        )
        self._store.commit()

    def rollback(self) -> str:
        current = self.active_release()
        if current is None:
            raise ConfigurationError("当前没有激活的发布，无从回滚")
        rows = self._store.fetch(
            "SELECT parent_release_id FROM index_releases WHERE release_id = ?", [current]
        )
        parent = rows[0][0] if rows else None
        if not parent:
            raise ConfigurationError(f"{current} 没有父发布，无法回滚")
        self._deactivate_all()
        self._store.upsert(
            "index_releases",
            [{"release_id": parent, "is_active": 1, "rolled_back_from": current}],
        )
        self._store.commit()
        return parent

    def _deactivate_all(self) -> None:
        for (release_id,) in self._store.fetch(
            "SELECT release_id FROM index_releases WHERE is_active = 1"
        ):
            self._store.upsert(
                "index_releases", [{"release_id": release_id, "is_active": 0}]
            )

    def active_release(self) -> str | None:
        rows = self._store.fetch(
            "SELECT release_id FROM index_releases WHERE is_active = 1"
        )
        return rows[0][0] if rows else None

    def list_releases(self) -> list[dict[str, Any]]:
        rows = self._store.fetch(
            "SELECT release_id, knowledge_digest, validation_passed, is_active,"
            " built_at, activated_at FROM index_releases ORDER BY built_at"
        )
        columns = [
            "release_id",
            "knowledge_digest",
            "validation_passed",
            "is_active",
            "built_at",
            "activated_at",
        ]
        return [dict(zip(columns, row)) for row in rows]


_ISSUE_REQUIREMENTS: Mapping[str, str] = {
    "source_not_registered": "来源必须在 config/m0_sources.json 登记，否则无法判定 source_kind（附录 F）",
    "missing_upstream_url": "§9.2：Git、文件外部与人工外部来源必须记录原始 URL",
    "missing_source_commit": "§9.2：Git 来源必须记录固定 commit",
    "missing_source_commit_committed_at": "§9.2：Git 来源必须记录 commit 时间",
    "missing_fetched_at": "§9.2：Git 与文件外部来源必须记录抓取时间",
    "missing_manual_revision": "§9.2：人工来源必须记录人工修订号",
    "missing_edited_at": "§9.2：人工来源必须记录人工编辑时间",
    "upstream_url_unresolved": "§9.2：外部内容的必填来源链接未解决时不得发布（MAN-006）",
}


def _source_index(sources_config: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """仓库路径 -> 来源标识与来源类型。

    ``file_sources`` 是由摄取管线冻结的非 Git 外部资料（当前为 ArkTS 规范 PDF），
    归为 ``file_external``：要求真实上游 URL 与抓取时间，但不伪造 Git commit，
    也不伪造只适用于人工投稿的 manual revision。

    ``manual_spaces`` 是人工文档的发布目的地（MAN-007）。不登记它们，
    已发布的人工文档会整批被判为 ``source_not_registered`` 而拦住发布。
    """
    index: dict[str, dict[str, str]] = {}
    for source in sources_config.get("git_sources", []):
        index[source["repo_path"]] = {"id": source["id"], "kind": "git"}
    for source in sources_config.get("file_sources", []):
        index[source["root_path"]] = {"id": source["id"], "kind": "file_external"}
    for space in sources_config.get("manual_spaces", []):
        index[space["repo_path"]] = {"id": space["id"], "kind": space["kind"]}
    return index


def _is_applicable(mode: str, row: _Row, source_kind: str | None) -> bool:
    if mode == "all":
        return True
    if mode == "chunk_only":
        return row.result_kind == "chunk"
    if mode == "has_document":
        return row.has_document
    if mode == "git_only":
        return source_kind == "git"
    raise ConfigurationError(f"未知适用性判定模式 {mode!r}")


def _is_covered(name: str, row: _Row, decision: Any) -> bool:
    if name == "platform":
        return decision.platforms != (PLATFORM_UNKNOWN,)
    if name == "api_level":
        return row.api_level_min is not None
    if name == "arkts_language_version":
        return bool(row.arkts_language_version) and (
            row.version_status not in _UNRESOLVED_VERSION_STATUSES
        )
    if name == "language":
        return row.language is not None
    if name == "doc_type":
        return row.doc_type is not None
    if name == "authority_level":
        return row.authority_level is not None
    if name == "lifecycle_state":
        return row.lifecycle_state is not None
    if name == "sdk_version":
        # P2 事实里没有 SDK 版本，覆盖率必然为 0 —— 这正是 SEA-004 要求如实反映的状态。
        return False
    if name == "published_at":
        return row.published_at is not None
    raise ConfigurationError(f"未登记的过滤维度覆盖判据: {name}")


def _api_level_range(raw: Any) -> tuple[int | None, int | None]:
    if raw is None:
        return None, None
    if isinstance(raw, int):
        return raw, raw
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return None, None
    levels = [int(item) for item in _flatten(values) if _is_int(item)]
    if not levels:
        return None, None
    return min(levels), max(levels)


def _flatten(value: Any) -> Iterator[Any]:
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _flatten(item)
    else:
        yield value


def _is_int(value: Any) -> bool:
    try:
        int(value)
    except (TypeError, ValueError):
        return False
    return True


def _dict_rows(connection: sqlite3.Connection, sql: str) -> Iterator[dict[str, Any]]:
    cursor = connection.execute(sql)
    columns = [item[0] for item in cursor.description]
    for row in cursor:
        yield dict(zip(columns, row))


def _read_only_uri(path: str) -> str:
    return f"file:{path.replace('?', '%3f').replace('#', '%23')}?mode=ro"


def _utcnow() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _search_contract_version() -> str:
    """Late import keeps the index package independent during module initialization."""
    from ..service.contracts import CONTRACT_VERSION

    return CONTRACT_VERSION


def _write_json(path: str, payload: Mapping[str, Any]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
