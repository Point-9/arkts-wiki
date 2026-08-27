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
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from ..errors import ConfigurationError
from ..knowledge.store import KnowledgeStore

__all__ = [
    "DOC_TYPE_ORDER",
    "DOC_TYPE_TITLES",
    "LIBRARY_SERVICE_VERSION",
    "OVERVIEW_GROUPING",
    "RESOLUTION_STATUSES",
    "UNCATEGORIZED",
    "CategoryPage",
    "DocumentLinkResolution",
    "DocumentLinksResolution",
    "DocumentView",
    "LibraryService",
    "OverviewCategory",
    "OverviewView",
    "SymbolView",
    "UrlResolution",
]

LIBRARY_SERVICE_VERSION = "library-1.1.0"

# 总览只有两层：大类别 → 具体文档。大类别复用 ``doc_type``，不另立分类法——
# 它已经是 SEA-004 的核心过滤维度，另建一套会与 ``search_facets.doc_type``
# 各自演化，最终"总览里的类别"和"检索里的过滤器"指的不是同一件事。
OVERVIEW_GROUPING = "doc_type"

# 顺序取自 ``schemas/document.schema.json`` 的 enum 声明顺序，由
# ``tests/unit/test_overview.py`` 守住一致性：类别顺序若随计数变化，
# 同一个类别在两次访问间会跳位置。
DOC_TYPE_ORDER = (
    "tutorial",
    "howto",
    "reference",
    "explanation",
    "sample",
    "troubleshooting",
    "migration",
    "release_note",
    "candidate",
    "ai_draft",
)

# 默认中文名。``category`` 才是机器键，前端可自行覆盖显示名。
DOC_TYPE_TITLES: Mapping[str, str] = {
    "tutorial": "入门教程",
    "howto": "开发指南",
    "reference": "API 参考",
    "explanation": "概念说明",
    "sample": "示例工程",
    "troubleshooting": "常见问题",
    "migration": "迁移指南",
    "release_note": "版本说明",
    "candidate": "候选资料",
    "ai_draft": "AI 草稿",
}

DEFAULT_OVERVIEW_LANGUAGE = "zh-CN"
MAX_CATEGORY_PAGE = 200

# ``doc_type`` 在当前语料里覆盖率是 100%，但它在 schema 里并非不可空。
# 真出现空值时归入一个显式类别，而不是默默丢掉那批文档。
UNCATEGORIZED = "uncategorized"

_DOC_TYPE_EXPR = f"coalesce(nullif(doc_type, ''), '{UNCATEGORIZED}') AS doc_type"


def _category_title(category: str) -> str:
    if category == UNCATEGORIZED:
        return "未分类"
    return DOC_TYPE_TITLES.get(category, category)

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
class OverviewCategory:
    category: str
    title: str
    document_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "title": self.title,
            "document_count": self.document_count,
        }


@dataclass(frozen=True, slots=True)
class OverviewView:
    """总览第一层。``document_count`` 是折叠后的条数，与列表页翻页口径一致。"""

    grouping: str
    language: str
    categories: tuple[OverviewCategory, ...]
    document_count: int
    record_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "grouping": self.grouping,
            "language": self.language,
            "categories": [item.to_dict() for item in self.categories],
            "document_count": self.document_count,
            # 折叠前的原始条数一并给出：两个数字差 4,000 条时，
            # 不解释来源会让人以为总览漏了文档。
            "record_count": self.record_count,
            "collapsed_translations": self.record_count - self.document_count,
        }


@dataclass(frozen=True, slots=True)
class CategoryPage:
    """总览第二层。严格到此为止：类别之下直接是文档，没有第三层。"""

    category: str
    title: str
    language: str
    total: int
    limit: int
    offset: int
    documents: tuple[Mapping[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "title": self.title,
            "language": self.language,
            "total": self.total,
            "limit": self.limit,
            "offset": self.offset,
            "documents": [dict(item) for item in self.documents],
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


@dataclass(frozen=True, slots=True)
class DocumentLinkResolution:
    """One source-document link after exact, path-based resolution."""

    source_href: str
    kind: str
    status: str
    resolved_href: str | None = None
    target_document_id: str | None = None
    fragment: str | None = None
    fallback_href: str | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_href": self.source_href,
            "kind": self.kind,
            "status": self.status,
            "resolved_href": self.resolved_href,
            "target_document_id": self.target_document_id,
            "fragment": self.fragment,
            "fallback_href": self.fallback_href,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class DocumentLinksResolution:
    document_id: str
    links: tuple[DocumentLinkResolution, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "links": [item.to_dict() for item in self.links],
        }


@dataclass(frozen=True, slots=True)
class _LinkCandidate:
    source_href: str
    kind: str
    repo_path: str
    file_path: str
    fragment: str | None
    fallback_href: str | None
    external_href: str | None = None


@dataclass(frozen=True, slots=True)
class _TrustedUpstream:
    scheme: str
    netloc: str
    file_prefix: str

    def href(
        self,
        file_path: str,
        *,
        query: str = "",
        fragment: str | None = None,
    ) -> str:
        encoded_path = quote(file_path, safe="/-._~:@")
        encoded_fragment = _encode_fragment(fragment)
        return urlunsplit(
            (
                self.scheme,
                self.netloc,
                f"{self.file_prefix}{encoded_path}",
                query,
                encoded_fragment,
            )
        )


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

_CATEGORY_COLUMNS = (
    "document_id, title, language, translation_key, lifecycle_state,"
    " authority_level, corpus_dialect, version_status, api_levels, chunk_count,"
    " repo_path, file_path, snapshot_url, upstream_url, upstream_url_status,"
    " source_commit_committed_at, indexed_at"
)

# \u4e00\u7bc7\u6587\u6863\u7684\u4e2d\u82f1\u6587\u7248\u672c\u662f\u540c\u4e00\u7bc7\uff0c\u4e0d\u662f\u4e24\u7bc7\u3002\u4e0d\u6298\u53e0\u7684\u8bdd\u603b\u89c8\u91cc\u6bcf\u7bc7\u90fd\u51fa\u73b0\u4e24\u6b21\uff08
# \u5b9e\u6d4b 10,619 \u6761\u91cc\u6709 3,996 \u7ec4\u4e92\u4e3a\u7ffb\u8bd1\uff09\uff0c\u5217\u8868\u76f4\u63a5\u5931\u53bb\u6d4f\u89c8\u4ef7\u503c\u3002
_GROUP_KEY = "coalesce(nullif(translation_key, ''), document_id)"


def _group_key(row: Mapping[str, Any]) -> str:
    return row.get("translation_key") or row["document_id"]


def _ranked_documents(columns: str) -> str:
    """\u6bcf\u4e2a\u7ffb\u8bd1\u7ec4\u9009\u4e00\u4e2a\u4ee3\u8868\u7684\u5b50\u67e5\u8be2\u3002

    \u8ba1\u6570\u4e0e\u5217\u8868**\u5fc5\u987b\u7528\u540c\u4e00\u4efd**\u6392\u540d\uff1a\u4e24\u5904\u5404\u5199\u4e00\u904d\u6298\u53e0\u903b\u8f91\uff0c\u4e00\u65e6\u5206\u6b67\u5c31\u4f1a
    \u51fa\u73b0\"\u5934\u90e8\u5199\u7740 3,809 \u7bc7\uff0c\u7ffb\u5230\u6700\u540e\u4e00\u9875\u53d1\u73b0\u53ea\u6709 3,790 \u7bc7\"\u8fd9\u79cd\u81ea\u76f8\u77db\u76fe\u3002

    \u4ee3\u8868\u7684\u9009\u53d6\u5b8c\u5168\u786e\u5b9a\uff1a\u5148\u53d6\u8bf7\u6c42\u8bed\u8a00\uff0c\u540c\u8bed\u8a00\u5185\u6309\u8bed\u8a00\u540d\u3001\u518d\u6309 ``document_id``\u3002
    ``is_primary`` \u770b\u4e0a\u53bb\u50cf\u662f\u7528\u6765\u9009\u4ee3\u8868\u7684\uff0c\u5b9e\u6d4b\u5374\u6709 3,985 \u7ec4\u7ec4\u5185\u591a\u4e2a\u4e3a 1\uff0c
    \u62ff\u5b83\u6392\u5e8f\u5f97\u5230\u7684\u662f\u4e0d\u786e\u5b9a\u987a\u5e8f\uff0c\u7ffb\u9875\u4f1a\u91cd\u590d\u6216\u6f0f\u9879\u3002
    """
    return (
        f"SELECT {columns},"
        f" row_number() OVER (PARTITION BY {_GROUP_KEY}"
        " ORDER BY (language = ?) DESC, language, document_id) AS rank"
        " FROM documents"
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

    def resolve_links(
        self, document_id: str, hrefs: Sequence[str]
    ) -> DocumentLinksResolution:
        """Resolve many links from one document without semantic guessing.

        Relative links are joined using POSIX repository paths and matched only by
        the exact ``(repo_path, file_path)`` pair.  Candidate documents are loaded
        in bounded batches so a large table-of-contents page does not produce one
        database query per link.
        """

        source_rows = self._rows(
            "SELECT document_id, repo_path, file_path, upstream_url,"
            " upstream_url_status FROM documents WHERE document_id = ?",
            (document_id,),
        )
        if not source_rows:
            raise ConfigurationError(f"文档不存在: {document_id}")
        source = source_rows[0]
        remotes = self._registered_remotes()
        upstream = _trusted_upstream(source, remotes)

        classified: list[DocumentLinkResolution | _LinkCandidate] = []
        targets: set[tuple[str, str]] = set()
        for href in hrefs:
            item = _classify_document_link(source, href, remotes, upstream)
            classified.append(item)
            if isinstance(item, _LinkCandidate):
                targets.add((item.repo_path, item.file_path))

        matches = self._documents_by_paths(targets)
        links: list[DocumentLinkResolution] = []
        for item in classified:
            if isinstance(item, DocumentLinkResolution):
                links.append(item)
                continue

            documents = matches.get((item.repo_path, item.file_path), ())
            if len(documents) == 1:
                target_document_id = documents[0]
                resolved_href = _internal_document_href(
                    target_document_id, item.fragment
                )
                links.append(
                    DocumentLinkResolution(
                        source_href=item.source_href,
                        kind=item.kind,
                        status="resolved",
                        resolved_href=resolved_href,
                        target_document_id=target_document_id,
                        fragment=item.fragment,
                        fallback_href=item.fallback_href,
                        message="目标文档已通过仓库路径精确解析。",
                    )
                )
                continue

            if item.external_href is not None:
                message = (
                    "外部链接对应多个内部文档，保留为外部链接。"
                    if len(documents) > 1
                    else "外部链接没有唯一的内部文档映射。"
                )
                links.append(
                    DocumentLinkResolution(
                        source_href=item.source_href,
                        kind=item.kind,
                        status="external",
                        resolved_href=item.external_href,
                        fragment=item.fragment,
                        fallback_href=item.external_href,
                        message=message,
                    )
                )
                continue

            if len(documents) > 1:
                links.append(
                    DocumentLinkResolution(
                        source_href=item.source_href,
                        kind=item.kind,
                        status="ambiguous",
                        fragment=item.fragment,
                        fallback_href=item.fallback_href,
                        message="同一仓库路径对应多个内部文档，拒绝猜测目标。",
                    )
                )
            else:
                links.append(
                    DocumentLinkResolution(
                        source_href=item.source_href,
                        kind=item.kind,
                        status="target_missing",
                        fragment=item.fragment,
                        fallback_href=item.fallback_href,
                        message="目标路径不在当前知识快照中。",
                    )
                )

        return DocumentLinksResolution(document_id=document_id, links=tuple(links))

    def _documents_by_paths(
        self, targets: set[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[str, ...]]:
        found: dict[tuple[str, str], list[str]] = {}
        ordered = sorted(targets)
        # Two bind parameters per target; 200 stays below SQLite's conservative
        # 999-variable limit and keeps the SQL expression reasonably small.
        for start in range(0, len(ordered), 200):
            batch = ordered[start : start + 200]
            clauses = " OR ".join("(repo_path = ? AND file_path = ?)" for _ in batch)
            params = tuple(value for pair in batch for value in pair)
            rows = self._rows(
                "SELECT document_id, repo_path, file_path FROM documents WHERE "
                f"{clauses} ORDER BY repo_path, file_path, document_id",
                params,
            )
            for row in rows:
                key = (row["repo_path"], row["file_path"])
                found.setdefault(key, []).append(row["document_id"])
        return {key: tuple(values) for key, values in found.items()}

    def _registered_remotes(self) -> tuple[tuple[str, str], ...]:
        rows = self._rows(
            "SELECT repo_path, remote FROM repositories WHERE remote IS NOT NULL AND remote <> ''"
        )
        return tuple((row["repo_path"], row["remote"]) for row in rows)

    # ------------------------------------------------------------------
    # 总览（两层：大类别 → 具体文档）
    # ------------------------------------------------------------------

    def overview(self, *, language: str = DEFAULT_OVERVIEW_LANGUAGE) -> OverviewView:
        rows = self._rows(
            "SELECT doc_type, count(*) AS document_count FROM ("
            f"{_ranked_documents(_DOC_TYPE_EXPR)}"
            ") WHERE rank = 1 GROUP BY doc_type",
            (language,),
        )
        counts = {row["doc_type"]: row["document_count"] for row in rows}
        known = [
            OverviewCategory(name, _category_title(name), counts.pop(name))
            for name in DOC_TYPE_ORDER
            if counts.get(name)
        ]
        # 语料里出现了 Schema 未声明的取值时如实列出，而不是悄悄丢掉一批文档。
        extra = [
            OverviewCategory(name, _category_title(name), count)
            for name, count in sorted(counts.items())
            if count
        ]
        categories = tuple(known + extra)
        record_count = self._store.fetch("SELECT count(*) FROM documents")[0][0]
        return OverviewView(
            grouping=OVERVIEW_GROUPING,
            language=language,
            categories=categories,
            document_count=sum(item.document_count for item in categories),
            record_count=record_count,
        )

    def category(
        self,
        category: str,
        *,
        language: str = DEFAULT_OVERVIEW_LANGUAGE,
        limit: int = 50,
        offset: int = 0,
    ) -> CategoryPage:
        if limit < 1 or limit > MAX_CATEGORY_PAGE:
            raise ConfigurationError(f"limit 需在 1..{MAX_CATEGORY_PAGE} 之间，收到 {limit}")
        if offset < 0:
            raise ConfigurationError(f"offset 不得为负，收到 {offset}")
        total = self._store.fetch(
            "SELECT count(*) FROM ("
            f"{_ranked_documents(_DOC_TYPE_EXPR)}"
            ") WHERE rank = 1 AND doc_type = ?",
            (language, category),
        )[0][0]
        if not total:
            raise ConfigurationError(f"类别不存在或没有文档: {category}")
        rows = self._rows(
            "SELECT document_id, title, language, translation_key, doc_type,"
            " lifecycle_state, authority_level, corpus_dialect, version_status,"
            " api_levels, chunk_count, repo_path, file_path, snapshot_url,"
            " upstream_url, upstream_url_status, source_commit_committed_at,"
            " indexed_at FROM ("
            f"{_ranked_documents(f'{_CATEGORY_COLUMNS}, {_DOC_TYPE_EXPR}')}"
            ") WHERE rank = 1 AND doc_type = ?"
            # 排序必须完全确定：标题可能重名，仅按标题排会让翻页时
            # 同一篇文档在两页里各出现一次、另一篇一次都不出现。
            " ORDER BY title, document_id LIMIT ? OFFSET ?",
            (language, category, limit, offset),
        )
        translations = self._translation_index(rows)
        documents = tuple(
            {
                **row,
                "api_levels": _decode_path(row.get("api_levels")),
                "translations": translations.get(_group_key(row), ()),
            }
            for row in rows
        )
        return CategoryPage(
            category=category,
            title=_category_title(category),
            language=language,
            total=total,
            limit=limit,
            offset=offset,
            documents=documents,
        )

    def _translation_index(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> dict[str, tuple[Mapping[str, Any], ...]]:
        """折叠掉的语言版本仍要可达：UI-006 要求最小交互不靠隐藏实现。"""
        keys = sorted({_group_key(row) for row in rows if row.get("translation_key")})
        if not keys:
            return {}
        placeholders = ",".join("?" * len(keys))
        siblings = self._rows(
            "SELECT translation_key, document_id, language, title, lifecycle_state"
            f" FROM documents WHERE translation_key IN ({placeholders})"
            " ORDER BY translation_key, language, document_id",
            tuple(keys),
        )
        shown = {row["document_id"] for row in rows}
        index: dict[str, tuple[Mapping[str, Any], ...]] = {}
        for row in siblings:
            if row["document_id"] in shown:
                continue
            key = row.pop("translation_key")
            index[key] = index.get(key, ()) + (row,)
        return index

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


def _classify_document_link(
    source: Mapping[str, Any],
    href: str,
    remotes: Sequence[tuple[str, str]],
    upstream: _TrustedUpstream | None,
) -> DocumentLinkResolution | _LinkCandidate:
    source_href = href if isinstance(href, str) else ""
    invalid = _invalid_href_reason(href)
    if invalid:
        return DocumentLinkResolution(
            source_href=source_href,
            kind="invalid",
            status="invalid",
            message=invalid,
        )

    parts = urlsplit(href)
    fragment = unquote(parts.fragment) or None
    if href.startswith("#"):
        fallback = (
            upstream.href(source["file_path"], fragment=fragment) if upstream else None
        )
        return DocumentLinkResolution(
            source_href=href,
            kind="same_page",
            status="same_page",
            resolved_href=f"#{_encode_fragment(fragment)}",
            target_document_id=source["document_id"],
            fragment=fragment,
            fallback_href=fallback,
            message="链接指向当前文档内的锚点。",
        )

    if parts.scheme.lower() in ("http", "https"):
        normalized = _normalize_url(href)
        located = _locate(normalized, remotes) if normalized else None
        if located is None:
            return DocumentLinkResolution(
                source_href=href,
                kind="external",
                status="external",
                resolved_href=href,
                fragment=fragment,
                fallback_href=href,
                message="链接位于已登记知识仓库之外，保留为外部链接。",
            )
        file_path = _clean_repo_file_path(unquote(located[1]))
        if file_path is None:
            return DocumentLinkResolution(
                source_href=href,
                kind="invalid",
                status="invalid",
                fragment=fragment,
                message="外部链接包含越出仓库根目录的路径。",
            )
        return _LinkCandidate(
            source_href=href,
            kind="external",
            repo_path=located[0],
            file_path=file_path,
            fragment=fragment,
            fallback_href=href,
            external_href=href,
        )

    target_path = _relative_repo_file_path(source["file_path"], unquote(parts.path))
    if target_path is None:
        return DocumentLinkResolution(
            source_href=href,
            kind="invalid",
            status="invalid",
            fragment=fragment,
            message="相对链接越出仓库根目录或没有有效目标路径。",
        )
    fallback = (
        upstream.href(target_path, query=parts.query, fragment=fragment)
        if upstream
        else None
    )
    return _LinkCandidate(
        source_href=href,
        kind="relative",
        repo_path=source["repo_path"],
        file_path=target_path,
        fragment=fragment,
        fallback_href=fallback,
    )


def _invalid_href_reason(href: Any) -> str | None:
    if not isinstance(href, str):
        return "链接必须是字符串。"
    if not href or href != href.strip():
        return "链接为空或包含首尾空白。"
    decoded = unquote(href)
    if any(ord(char) < 32 or ord(char) == 127 for char in href + decoded):
        return "链接包含控制字符。"
    if "\\" in href or "\\" in decoded:
        return "链接包含不允许的反斜杠。"
    if href.startswith("//") or decoded.startswith("//"):
        return "协议相对链接不受支持。"
    try:
        parts = urlsplit(href)
        decoded_parts = urlsplit(decoded)
    except ValueError:
        return "链接格式无法解析。"
    scheme = (parts.scheme or decoded_parts.scheme).lower()
    if scheme and scheme not in ("http", "https"):
        return f"不允许的链接协议: {scheme}。"
    if scheme in ("http", "https") and not parts.netloc:
        return "HTTP(S) 链接缺少主机名。"
    if not scheme and (parts.netloc or decoded_parts.netloc):
        return "协议相对链接不受支持。"
    return None


def _relative_repo_file_path(source_file_path: str, link_path: str) -> str | None:
    if not link_path:
        return None
    if link_path.startswith("/"):
        candidate = link_path.lstrip("/")
    else:
        candidate = posixpath.join(posixpath.dirname(source_file_path), link_path)
    return _clean_repo_file_path(candidate)


def _clean_repo_file_path(value: str) -> str | None:
    normalized = posixpath.normpath(value)
    if normalized in ("", ".", ".."):
        return None
    if normalized.startswith(("../", "/")):
        return None
    return normalized


def _internal_document_href(document_id: str, fragment: str | None) -> str:
    href = f"/documents/{quote(document_id, safe='')}"
    return f"{href}#{_encode_fragment(fragment)}" if fragment is not None else href


def _encode_fragment(fragment: str | None) -> str:
    if fragment is None:
        return ""
    return quote(fragment, safe="-._~!$&'()*+,;=:@/?")


def _trusted_upstream(
    source: Mapping[str, Any], remotes: Sequence[tuple[str, str]]
) -> _TrustedUpstream | None:
    url = source.get("upstream_url")
    if source.get("upstream_url_status") != "resolved" or not isinstance(url, str):
        return None
    normalized = _normalize_url(url)
    located = _locate(normalized, remotes) if normalized else None
    if located is None:
        return None
    located_path = _clean_repo_file_path(unquote(located[1]))
    if (located[0], located_path) != (source.get("repo_path"), source.get("file_path")):
        return None

    target = urlsplit(url)
    for repo_path, remote in remotes:
        if repo_path != source.get("repo_path"):
            continue
        base = urlsplit(_normalize_url(remote) or remote)
        if base.netloc.lower() != target.netloc.lower():
            continue
        repo_prefix = base.path.rstrip("/").removesuffix(".git")
        if not target.path.startswith(repo_prefix):
            continue
        rest = target.path[len(repo_prefix) :]
        match = _BLOB_RE.match(rest)
        if match is None:
            continue
        file_prefix = target.path[: len(repo_prefix) + match.start("path")]
        return _TrustedUpstream(target.scheme, target.netloc, file_prefix)
    return None
