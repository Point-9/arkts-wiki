"""知识读取服务（L5）：文档阅读、符号详情与来源链接定位。

检索服务回答"哪些内容相关"，本服务回答"这份内容具体是什么"。二者共享同一批
知识事实，但读路径不经过索引——阅读页不该受发布状态影响，否则"搜得到但打不开"。

三条不可退让的规则：

1. **正文由切片重组，不重新读原文件。** ``data/`` 是只读证据区（MIG-002），而且
   更重要的是：阅读页看到的必须**就是**检索命中的那份内容。绕过切片去读原文，
   两者就会随解析器版本悄悄分叉。
2. **拼接用 ``text`` 而不是 ``embed_text``。** 后者带 150 字符重叠（chunk-md-1.2.1），
   用它拼正文会让每个段落边界重复一遍。重叠只为召回存在，不是正文。
3. **来源链接缺失时如实返回状态，不省略字段。** ``upstream_url`` 为空是当前语料的
   真实状态（MAN-006），省略它会让前端以为"这份资料本来就没有外部来源"。
   UI-001 另有要求：外部链接不得称为永久链接。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from ..errors import ConfigurationError
from ..knowledge.store import KnowledgeStore

__all__ = [
    "LIBRARY_SERVICE_VERSION",
    "RESOLUTION_STATUSES",
    "DocumentView",
    "SymbolView",
    "UrlResolution",
    "LibraryService",
]

LIBRARY_SERVICE_VERSION = "library-1.0.0"

# SEA-013 的解析结果。除 ``resolved`` 外一律不返回候选文章——
# "猜一个最像的"正是 SEA-013 明令禁止的错误语义映射。
RESOLUTION_STATUSES = (
    "resolved",
    "not_indexed",
    "unknown_source",
    "remote_not_registered",
    "unparsable",
)

# 代码托管平台的文件 URL 形态：<remote>/blob|raw|tree|src|-/blob/<ref>/<path>
_BLOB_RE = re.compile(r"^/(?:-/)?(?:blob|raw|tree|src)/(?P<ref>[^/]+)/(?P<path>.+)$")


@dataclass(frozen=True, slots=True)
class DocumentView:
    document_id: str
    revision_id: str | None
    title: str | None
    metadata: Mapping[str, Any]
    outline: tuple[Mapping[str, Any], ...]
    body: tuple[Mapping[str, Any], ...]
    translations: tuple[Mapping[str, Any], ...]
    cluster: Mapping[str, Any] | None
    revisions: tuple[Mapping[str, Any], ...]
    related: tuple[Mapping[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "revision_id": self.revision_id,
            "title": self.title,
            "metadata": dict(self.metadata),
            "outline": [dict(item) for item in self.outline],
            "body": [dict(item) for item in self.body],
            "translations": [dict(item) for item in self.translations],
            "dedup_cluster": dict(self.cluster) if self.cluster else None,
            "revisions": [dict(item) for item in self.revisions],
            "related": [dict(item) for item in self.related],
        }


@dataclass(frozen=True, slots=True)
class SymbolView:
    symbol_id: str
    name: str | None
    metadata: Mapping[str, Any]
    versions: tuple[Mapping[str, Any], ...]
    related: tuple[Mapping[str, Any], ...]
    document: Mapping[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol_id": self.symbol_id,
            "name": self.name,
            "metadata": dict(self.metadata),
            "versions": [dict(item) for item in self.versions],
            "related": [dict(item) for item in self.related],
            "document": dict(self.document) if self.document else None,
        }


@dataclass(frozen=True, slots=True)
class UrlResolution:
    status: str
    normalized_url: str
    document: Mapping[str, Any] | None = None
    repo_path: str | None = None
    file_path: str | None = None
    message: str = ""

    def __post_init__(self) -> None:
        if self.status not in RESOLUTION_STATUSES:
            raise ValueError(
                f"未知解析状态 {self.status!r}；可选 {list(RESOLUTION_STATUSES)}"
            )
        if self.status != "resolved" and self.document is not None:
            raise ValueError(
                "未解析成功时不得返回文章：SEA-013 禁止在无法确定映射时给出近似结果"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "normalized_url": self.normalized_url,
            "document": dict(self.document) if self.document else None,
            "repo_path": self.repo_path,
            "file_path": self.file_path,
            "message": self.message,
        }


_DOCUMENT_COLUMNS = (
    "document_id, revision_id, repo_path, file_path, title, language, translation_key,"
    " doc_type, source_format, authority_level, corpus_dialect, lifecycle_state,"
    " review_status, license_status, version_status, api_levels, arkts_language_version,"
    " chunk_count, snapshot_url, upstream_url, upstream_url_status, source_commit,"
    " source_commit_committed_at, fetched_at, indexed_at, edited_at, last_checked_at,"
    " dedup_cluster_id, is_primary, translation_of, chunking_profile_version,"
    " analyzer_profile_version"
)

_SYMBOL_COLUMNS = (
    "symbol_id, repo_path, file_path, kind, name, qualified_name, parent_qualified_name,"
    " signature, description, since, since_version_text, since_version_scheme, api_level,"
    " runtime_flavor, deprecated_since, use_instead, syscap, is_system_api,"
    " is_crossplatform, is_atomicservice, is_form, arkts_tag, arkts_language_version,"
    " arkts_language_version_evidence, version_status, extraction_mode, symbol_confidence,"
    " authority_level, corpus_dialect, line_start, line_end, snapshot_url, upstream_url"
)


class LibraryService:
    """按标识读取知识事实。只读，不改变任何状态。"""

    def __init__(self, store: KnowledgeStore) -> None:
        self._store = store

    # ------------------------------------------------------------------
    # 文档阅读页（UI-001 / UI-003 / SEA-007）
    # ------------------------------------------------------------------

    def document(self, document_id: str, *, include_body: bool = True) -> DocumentView:
        rows = self._rows(
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE document_id = ?",
            (document_id,),
        )
        if not rows:
            raise ConfigurationError(f"文档不存在: {document_id}")
        meta = rows[0]
        return DocumentView(
            document_id=document_id,
            revision_id=meta.get("revision_id"),
            title=meta.get("title"),
            metadata=_document_metadata(meta),
            outline=self._outline(document_id),
            body=self._body(document_id) if include_body else (),
            translations=self._translations(meta),
            cluster=self._cluster(meta.get("dedup_cluster_id"), document_id),
            revisions=self._revisions(document_id),
            related=self._related_documents(document_id),
        )

    def _outline(self, document_id: str) -> tuple[Mapping[str, Any], ...]:
        rows = self._rows(
            "SELECT section_id, heading_path, title, level, line_start, line_end,"
            " page_start, page_end FROM sections WHERE document_id = ?"
            " ORDER BY COALESCE(line_start, page_start, 0), section_id",
            (document_id,),
        )
        return tuple(
            {**row, "heading_path": _decode_path(row.get("heading_path"))} for row in rows
        )

    def _body(self, document_id: str) -> tuple[Mapping[str, Any], ...]:
        rows = self._rows(
            # 取 text 而非 embed_text：后者含重叠，拼成正文会让段落边界重复一遍。
            "SELECT chunk_id, chunk_index, heading_path, section_title, text, chars,"
            " line_start, line_end, page_start, page_end, printed_page_start,"
            " printed_page_end, snapshot_url FROM chunks WHERE document_id = ?"
            " ORDER BY chunk_index",
            (document_id,),
        )
        return tuple(
            {**row, "heading_path": _decode_path(row.get("heading_path"))} for row in rows
        )

    def _translations(self, meta: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
        """翻译版本由结构证据（``translation_key``）建立，不做文本相似度匹配。"""
        key = meta.get("translation_key")
        if not key:
            return ()
        rows = self._rows(
            "SELECT document_id, language, title, snapshot_url, lifecycle_state"
            " FROM documents WHERE translation_key = ? AND document_id <> ?"
            " ORDER BY language",
            (key, meta["document_id"]),
        )
        return tuple(rows)

    def _cluster(
        self, cluster_id: str | None, document_id: str
    ) -> Mapping[str, Any] | None:
        """SEA-008：去重簇折叠后必须可展开查看镜像与历史版本。"""
        if not cluster_id:
            return None
        head = self._rows(
            "SELECT cluster_id, kind, primary_document_id, member_count, decided_at"
            " FROM dedup_clusters WHERE cluster_id = ?",
            (cluster_id,),
        )
        if not head:
            return None
        members = self._rows(
            "SELECT m.document_id, m.is_primary, m.similarity, d.title, d.language,"
            " d.snapshot_url FROM dedup_members m"
            " LEFT JOIN documents d ON d.document_id = m.document_id"
            " WHERE m.cluster_id = ? ORDER BY m.is_primary DESC, m.document_id",
            (cluster_id,),
        )
        return {
            **head[0],
            "members": [dict(item) for item in members],
            "current_is_primary": any(
                item["document_id"] == document_id and item.get("is_primary")
                for item in members
            ),
        }

    def _revisions(self, document_id: str) -> tuple[Mapping[str, Any], ...]:
        rows = self._rows(
            "SELECT revision_id, snapshot_id, blob_oid, source_commit, observed_at,"
            " supersedes FROM document_revisions WHERE document_id = ?"
            " ORDER BY observed_at DESC, revision_id",
            (document_id,),
        )
        return tuple(rows)

    def _related_documents(self, document_id: str) -> tuple[Mapping[str, Any], ...]:
        rows = self._rows(
            "SELECT relation_id, kind, source, target, confidence, resolution, evidence"
            " FROM relations WHERE source = ? OR target = ? ORDER BY kind, relation_id"
            " LIMIT 200",
            (document_id, document_id),
        )
        return tuple(rows)

    # ------------------------------------------------------------------
    # 组件/规范详情页（REF-003 / REF-005）
    # ------------------------------------------------------------------

    def symbol(self, symbol_id: str) -> SymbolView:
        rows = self._rows(
            f"SELECT {_SYMBOL_COLUMNS} FROM symbols WHERE symbol_id = ?", (symbol_id,)
        )
        if not rows:
            raise ConfigurationError(f"符号不存在: {symbol_id}")
        meta = rows[0]
        return SymbolView(
            symbol_id=symbol_id,
            name=meta.get("name"),
            metadata=_symbol_metadata(meta),
            versions=self._symbol_versions(meta),
            related=self._related_symbols(symbol_id, meta),
            document=self._symbol_document(meta),
        )

    def symbols_by_name(self, name: str, *, limit: int = 50) -> tuple[Mapping[str, Any], ...]:
        rows = self._rows(
            "SELECT symbol_id, name, qualified_name, kind, signature, api_level,"
            " arkts_language_version, runtime_flavor, deprecated_since, extraction_mode,"
            " symbol_confidence, authority_level, snapshot_url FROM symbols"
            " WHERE name = ? OR qualified_name = ?"
            " ORDER BY api_level DESC NULLS LAST, symbol_id LIMIT ?",
            (name, name, limit),
        )
        return tuple(rows)

    def _symbol_versions(self, meta: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
        """同名符号按版本分组（REF-005）。

        重载与跨版本声明在库里是**不同的行**（symbol_id 含出现序号后缀），
        因此"这个 API 有哪些版本"必须按名字重新聚合，不能只看当前这一行。
        """
        qualified = meta.get("qualified_name") or meta.get("name")
        if not qualified:
            return ()
        rows = self._rows(
            "SELECT symbol_id, api_level, since_version_text, since_version_scheme,"
            " arkts_language_version, runtime_flavor, deprecated_since, use_instead,"
            " signature, version_status, extraction_mode, symbol_confidence, snapshot_url"
            " FROM symbols WHERE COALESCE(qualified_name, name) = ?"
            " ORDER BY api_level DESC NULLS LAST, symbol_id",
            (qualified,),
        )
        return tuple(
            {**row, "is_current": row["symbol_id"] == meta["symbol_id"]} for row in rows
        )

    def _related_symbols(
        self, symbol_id: str, meta: Mapping[str, Any]
    ) -> tuple[Mapping[str, Any], ...]:
        qualified = meta.get("qualified_name") or meta.get("name") or ""
        rows = self._rows(
            "SELECT relation_id, kind, source, target, confidence, resolution, evidence"
            " FROM relations WHERE source IN (?, ?) OR target IN (?, ?)"
            " ORDER BY kind, relation_id LIMIT 200",
            (symbol_id, qualified, symbol_id, qualified),
        )
        return tuple(rows)

    def _symbol_document(self, meta: Mapping[str, Any]) -> Mapping[str, Any] | None:
        rows = self._rows(
            "SELECT document_id, title, snapshot_url, language FROM documents"
            " WHERE repo_path = ? AND file_path = ?",
            (meta.get("repo_path"), meta.get("file_path")),
        )
        return rows[0] if rows else None

    # ------------------------------------------------------------------
    # SEA-013：粘贴原文档 URL 定位
    # ------------------------------------------------------------------

    def resolve_url(self, url: str) -> UrlResolution:
        """把上游文档 URL 规范化后定位到 Wiki 文章。

        **不做语义兜底**：映射不成立时返回明确状态，绝不退化成关键词检索。
        SEA-013 的原话是"未建立来源映射时明确提示未收录，不得进行错误的语义映射"——
        一个看似合理但错误的定位，比一句"未收录"有害得多。
        """
        normalized = _normalize_url(url)
        if not normalized:
            return UrlResolution(
                status="unparsable",
                normalized_url=url,
                message="无法解析该链接，请提供完整的 http(s) 地址。",
            )

        remotes = self._registered_remotes()
        if not remotes:
            return UrlResolution(
                status="remote_not_registered",
                normalized_url=normalized,
                message=(
                    "尚未登记任何来源仓库的远程地址，无法建立链接映射。"
                    "管理员需先通过 AdminService.register_remote 登记已批准的远程地址。"
                ),
            )

        located = _locate(normalized, remotes)
        if located is None:
            return UrlResolution(
                status="unknown_source",
                normalized_url=normalized,
                message="该链接不属于任何已登记的来源仓库，未收录。",
            )

        repo_path, file_path = located
        rows = self._rows(
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE repo_path = ? AND file_path = ?",
            (repo_path, file_path),
        )
        if not rows:
            return UrlResolution(
                status="not_indexed",
                normalized_url=normalized,
                repo_path=repo_path,
                file_path=file_path,
                message="该链接指向的文件属于已登记来源，但不在当前知识快照中，未收录。",
            )
        return UrlResolution(
            status="resolved",
            normalized_url=normalized,
            document=_document_metadata(rows[0]) | {"document_id": rows[0]["document_id"]},
            repo_path=repo_path,
            file_path=file_path,
        )

    def _registered_remotes(self) -> tuple[tuple[str, str], ...]:
        rows = self._rows(
            "SELECT repo_path, remote FROM repositories WHERE remote IS NOT NULL AND remote <> ''"
        )
        return tuple((row["repo_path"], row["remote"]) for row in rows)

    # ------------------------------------------------------------------

    def _rows(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        columns = _columns(sql)
        rows = self._store.fetch(sql, params)
        if rows and len(rows[0]) != len(columns):
            # 列名解析与实际结果不一致时必须炸掉：按位置错配会静默地把
            # 一个字段的值展示成另一个字段，比查询失败危险得多。
            raise ConfigurationError(
                f"列名解析与查询结果不匹配（解析出 {len(columns)} 列，实际 {len(rows[0])} 列）: {sql}"
            )
        return [dict(zip(columns, row)) for row in rows]


def _columns(sql: str) -> list[str]:
    """从 SELECT 子句解析列名。

    存储接口只暴露 ``fetch``（返回元组），而按位置取值一旦改动列顺序就会静默错位。
    这里在**同一处**从 SQL 本身推出列名，改 SQL 就自动跟着改。
    """
    head = sql.strip()[len("SELECT ") :]
    body = head[: head.upper().index(" FROM ")]
    names = []
    for part in _split_top_level(body):
        alias = part.strip().split()[-1]
        names.append(alias.split(".")[-1])
    return names


def _split_top_level(expression: str) -> list[str]:
    parts, depth, current = [], 0, []
    for char in expression:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def _decode_path(value: Any) -> Any:
    """标题路径在库里是 JSON 数组字符串；原样透出不是可读定位。"""
    if not isinstance(value, str) or not value:
        return value
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return value
    return parsed if isinstance(parsed, list) else value


def _document_metadata(row: Mapping[str, Any]) -> dict[str, Any]:
    """UI-001 需要的展示元数据。

    ``upstream_url`` 与其状态**总是**出现，即使为空：省略它会让前端以为这份资料
    本来就没有外部来源，而真实情况是来源链接尚未补录（MAN-006）。
    """
    return {
        "title": row.get("title"),
        "language": row.get("language"),
        "doc_type": row.get("doc_type"),
        "source_format": row.get("source_format"),
        "authority_level": row.get("authority_level"),
        "corpus_dialect": row.get("corpus_dialect"),
        "lifecycle_state": row.get("lifecycle_state"),
        "review_status": row.get("review_status"),
        "license_status": row.get("license_status"),
        "version_status": row.get("version_status"),
        "api_levels": _decode_path(row.get("api_levels")),
        "arkts_language_version": row.get("arkts_language_version"),
        "chunk_count": row.get("chunk_count"),
        "repo_path": row.get("repo_path"),
        "file_path": row.get("file_path"),
        "snapshot_url": row.get("snapshot_url"),
        "upstream_url": row.get("upstream_url"),
        "upstream_url_status": row.get("upstream_url_status"),
        "source_commit": row.get("source_commit"),
        "timestamps": {
            "source_commit_committed_at": row.get("source_commit_committed_at"),
            "fetched_at": row.get("fetched_at"),
            "indexed_at": row.get("indexed_at"),
            "edited_at": row.get("edited_at"),
            "last_checked_at": row.get("last_checked_at"),
        },
        "is_primary": row.get("is_primary"),
        "translation_of": row.get("translation_of"),
        "profiles": {
            "chunking_profile_version": row.get("chunking_profile_version"),
            "analyzer_profile_version": row.get("analyzer_profile_version"),
        },
    }


def _symbol_metadata(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key != "symbol_id"}


def _normalize_url(url: str) -> str:
    """去掉查询参数与锚点（AC-SEA-10 要求同一文档的这些变体都能命中）。"""
    text = (url or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc.lower()}{path}"


def _locate(
    normalized: str, remotes: Sequence[tuple[str, str]]
) -> tuple[str, str] | None:
    target = urlsplit(normalized)
    for repo_path, remote in remotes:
        base = urlsplit(_normalize_url(remote) or remote)
        if base.netloc.lower() != target.netloc.lower():
            continue
        prefix = base.path.rstrip("/").removesuffix(".git")
        if not target.path.startswith(prefix):
            continue
        rest = target.path[len(prefix) :]
        match = _BLOB_RE.match(rest)
        if match:
            return repo_path, match.group("path")
    return None
