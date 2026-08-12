"""人工文档上传与发布（MAN-001、MAN-004~MAN-009、MAN-011）。

**解析与切片复用 Git 语料那一条路径**（``MarkdownParser`` + `config/chunking.json`），
不另写一套。人工文档一旦用不同的切片规则，它在检索里的行为就和其余语料不一样：
同样长度的正文被切成不同粒度，相关性阈值、去重折叠、定位全都随之偏移，而这种偏移
只有在用户抱怨"这篇搜不到"时才会被发现。

发布前的顺序是 MAN-004 规定的，不是实现偏好：

    格式校验 → 安全检查 → 解析 → 查重 → 元数据校验 → 预览 → 审核

顺序有实际含义。查重必须在解析**之后**——重复判定依据规范化正文的哈希，
而规范化是解析的产物；放在解析前就只能比字节，同一份内容换个换行符就判不出重复。
元数据校验放在查重**之后**，是为了让"这份内容已经存在"这种更根本的问题先暴露出来，
而不是让上传者先去补齐一堆元数据、最后才被告知重复。

草稿内容不进 ``documents``/``chunks``：那两张表就是检索的事实源，未审核内容一旦
写进去就已经可被搜到，MAN-004 的审核环节也就形同虚设。草稿正文按修订存放在
``work/manual/`` 下，元数据与历史记在 ``manual_documents``。
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

from ..errors import ConfigurationError
from ..identity import doc_snapshot_url, document_id, hash_parts, revision_id
from ..ingest.contracts import ParseContext, SnapshotFile, SnapshotMeta
from ..ingest.parsers.markdown import MarkdownParser
from ..ingest.text import sha256_bytes
from ..knowledge.store import KnowledgeStore

__all__ = [
    "MANUAL_SERVICE_VERSION",
    "MANUAL_NAMESPACE",
    "MANUAL_STATES",
    "MANUAL_SOURCE_KINDS",
    "REQUIRED_METADATA",
    "PIPELINE_STAGES",
    "ManualDocumentRejected",
    "ManualDraft",
    "ManualDocumentService",
]

MANUAL_SERVICE_VERSION = "manual-1.0.0"

# MAN-007：人工文档的独立命名空间。Git 来源不得使用该前缀，
# 由 IngestPipeline.prepare 结构性拒绝，而不是靠约定。
MANUAL_NAMESPACE = "manual"

MANUAL_SOURCE_KINDS = ("manual_internal", "manual_external")

# MAN-008 的状态集合。``rejected`` 是"退回"，与 ``draft`` 区分开：
# 前者带审核意见，重新提交时审核者需要看到上一次为什么被退。
MANUAL_STATES = (
    "draft",
    "in_review",
    "published",
    "rejected",
    "withdrawn",
    "deprecated",
    "archived",
)

# 检索可见的状态。撤回/废弃/归档后正文与切片退出检索，但历史与审计保留（AC-MAN-05）。
_SEARCHABLE_STATES = frozenset({"published"})

# MAN-005 必填元数据
REQUIRED_METADATA = (
    "title",
    "author",
    "platforms",
    "api_levels",
    "language",
    "doc_type",
    "authorization",
    "edited_at",
)

PIPELINE_STAGES = ("format", "safety", "parse", "dedup", "metadata", "preview", "review")

# 允许发布的授权状态。``pending`` 默认隔离（LIC-002），因此不可发布。
_PUBLISHABLE_AUTHORIZATION = frozenset({"approved"})
_AUTHORIZATION_STATES = frozenset({"pending", "approved", "denied"})
_LANGUAGES = frozenset({"zh-CN", "en", "unknown"})
_DOC_TYPES = frozenset(
    {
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
    }
)
_PLATFORMS = frozenset({"harmonyos", "openharmony", "arkui_x", "unknown"})
_ARKTS_VERSIONS = frozenset({"1.1", "1.2", "both", "unknown"})

_DEFAULT_MANUAL_SPACES: Mapping[str, Mapping[str, str]] = {
    "internal": {
        "repo_path": "manual/internal",
        "kind": "manual_internal",
        "authority_level": "B",
        "corpus_dialect": "openharmony",
    },
    "external": {
        "repo_path": "manual/external",
        "kind": "manual_external",
        "authority_level": "B",
        "corpus_dialect": "openharmony",
    },
}

_MAX_BYTES = 1 * 1024 * 1024  # MAN-003 的可配置上限；M1 Markdown 取 1 MiB
_PATH_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._/-]*\.md$")
_UNSAFE_MARKUP = (
    re.compile(r"<\s*(?:script|iframe|object|embed)\b", re.IGNORECASE),
    re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE),
    re.compile(r"(?:javascript|vbscript)\s*:", re.IGNORECASE),
    re.compile(r"<\s*meta\b[^>]*http-equiv\s*=\s*['\"]?refresh", re.IGNORECASE),
)
_HIGH_CONFIDENCE_SECRETS = (
    re.compile(
        r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----",
        re.IGNORECASE,
    ),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[oprsu]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\b(?:sk|ak)-[A-Za-z0-9_-]{24,}\b"),
)


class ManualDocumentRejected(ConfigurationError):
    """MAN-011：拒绝必须说明是哪一环、为什么。

    只说"上传失败"等于把排查成本转嫁给上传者。``stage`` 与 ``code`` 是机器可判定的，
    ``message`` 给人看，``context`` 携带定位所需的事实（例如已存在的主文档）。
    """

    def __init__(
        self, stage: str, code: str, message: str, **context: Any
    ) -> None:
        if stage not in PIPELINE_STAGES:
            raise ValueError(f"未知阶段 {stage!r}；MAN-004 限定为 {list(PIPELINE_STAGES)}")
        super().__init__(f"[{stage}/{code}] {message}")
        self.stage = stage
        self.code = code
        self.reason = message
        self.context = context

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "code": self.code,
            "message": self.reason,
            "context": dict(self.context),
        }


@dataclass(frozen=True, slots=True)
class ManualDraft:
    manual_document_id: str
    document_id: str
    revision_id: str
    state: str
    repo_path: str
    file_path: str
    metadata: Mapping[str, Any]
    preview: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "manual_document_id": self.manual_document_id,
            "document_id": self.document_id,
            "revision_id": self.revision_id,
            "state": self.state,
            "repo_path": self.repo_path,
            "file_path": self.file_path,
            "metadata": dict(self.metadata),
            "preview": dict(self.preview),
        }


class ManualDocumentService:
    """人工文档的唯一写入方。"""

    def __init__(
        self,
        store: KnowledgeStore,
        chunking_profile: Mapping[str, Any],
        *,
        work_root: str = "work",
        admin: Any | None = None,
        spaces_config: Mapping[str, Any] | None = None,
        publication: Any | None = None,
        active_release: Callable[[], str | None] | None = None,
        active_duplicate_lookup: (
            Callable[[str, str], Mapping[str, Any] | None] | None
        ) = None,
        rules_fingerprint: str = "",
    ) -> None:
        self._store = store
        self._chunking = dict(chunking_profile)
        self._root = os.path.join(work_root, "manual")
        if admin is None:
            # 审计是人工写路径的不变式，不应因为调用方漏传辅助服务而静默关闭。
            from .admin import AdminService

            admin = AdminService(store)
        self._admin = admin
        self._parser = MarkdownParser()
        self._spaces = _space_index(spaces_config)
        self._publication = publication
        self._active_release = active_release
        self._active_duplicate_lookup = active_duplicate_lookup
        self._rules_fingerprint = rules_fingerprint

    def configure_publication(
        self,
        publication: Any,
        *,
        active_release: Callable[[], str | None],
        active_duplicate_lookup: (
            Callable[[str, str], Mapping[str, Any] | None] | None
        ) = None,
        rules_fingerprint: str,
    ) -> None:
        """在构造发布协调器后完成双向装配，避免模块间循环构造。"""
        self._publication = publication
        self._active_release = active_release
        self._active_duplicate_lookup = active_duplicate_lookup
        self._rules_fingerprint = rules_fingerprint

    # ------------------------------------------------------------------
    # MAN-004 发布前流水线
    # ------------------------------------------------------------------

    def upload(
        self,
        *,
        space: str,
        path: str,
        content: bytes,
        metadata: Mapping[str, Any],
        uploaded_by: str,
        original_filename: str | None = None,
    ) -> ManualDraft:
        """单文件上传或直接文本编辑（MAN-001）。两者只是 ``content`` 的来源不同。"""
        text = self._check_format(content, path)
        self._check_safety(space, path, text)

        owned_metadata = self._metadata_for_space(space, metadata)
        repo_path = self._repo_path(space)
        doc_id = document_id(repo_path, path)
        manual_id = hash_parts("manualdoc", doc_id, length=24)
        self._assert_no_inflight_publication(manual_id)
        content_hash = sha256_bytes(content)
        rev_id = revision_id(doc_id, content_hash)

        parsed = self._parse(repo_path, path, content, doc_id, rev_id, owned_metadata)
        self._check_duplicate(parsed["document"]["normalized_hash"], doc_id)
        checked = self._check_metadata(owned_metadata)

        self._write_revision(doc_id, content_hash, content)
        with self._store.transaction():
            # Re-check under the same SQLite write transaction used by publish/reject;
            # this closes the race between the early validation and draft mutation.
            self._assert_no_inflight_publication(manual_id)
            manual_id = self._upsert_draft(
                doc_id=doc_id,
                revision=rev_id,
                content_hash=content_hash,
                repo_path=repo_path,
                file_path=path,
                metadata=checked,
                uploaded_by=uploaded_by,
                original_filename=original_filename or os.path.basename(path),
                normalized_hash=parsed["document"].get("normalized_hash"),
            )
        return ManualDraft(
            manual_document_id=manual_id,
            document_id=doc_id,
            revision_id=rev_id,
            state="draft",
            repo_path=repo_path,
            file_path=path,
            metadata=checked,
            preview=_preview_of(parsed),
        )

    def upload_batch(
        self, items: Sequence[Mapping[str, Any]], *, uploaded_by: str
    ) -> dict[str, Any]:
        """批量上传（MAN-001）。

        **逐条独立判定**：一条失败不影响其余。整批回滚会让上传者为了一个错别字
        重传全部文件，而这些文件之间本来就没有事务关系。
        """
        accepted, rejected = [], []
        for item in items:
            try:
                accepted.append(self.upload(uploaded_by=uploaded_by, **item).to_dict())
            except ManualDocumentRejected as exc:
                rejected.append({"path": item.get("path"), **exc.to_dict()})
        return {"accepted": accepted, "rejected": rejected}

    # -- 阶段 1：格式校验 -----------------------------------------------

    def _check_format(self, content: bytes, path: str) -> str:
        if not content:
            raise ManualDocumentRejected("format", "empty_content", "上传内容为空")
        if len(content) > _MAX_BYTES:
            raise ManualDocumentRejected(
                "format",
                "too_large",
                f"内容 {len(content)} 字节超过上限 {_MAX_BYTES} 字节",
            )
        try:
            # 严格解码而不是 errors='replace'：静默替换会把损坏文件发布成
            # 满是 U+FFFD 的正文，而 MAN-011 要求格式损坏时明确拒绝。
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ManualDocumentRejected(
                "format", "not_utf8", f"内容不是合法 UTF-8：{exc}"
            ) from exc
        if not _PATH_RE.match(path):
            raise ManualDocumentRejected(
                "format", "bad_path", f"路径 {path!r} 不合法：必须是相对路径且以 .md 结尾"
            )
        if not text.strip():
            raise ManualDocumentRejected("format", "blank_content", "正文只有空白字符")
        return text

    # -- 阶段 2：安全检查 -----------------------------------------------

    def _check_safety(self, space: str, path: str, text: str) -> None:
        if not space or "/" in space or space.startswith("."):
            raise ManualDocumentRejected(
                "safety", "bad_space", f"命名空间 {space!r} 不合法"
            )
        if space not in self._spaces:
            raise ManualDocumentRejected(
                "safety",
                "unknown_space",
                f"命名空间 {space!r} 未在 manual_spaces.json 登记",
                allowed_spaces=sorted(self._spaces),
            )
        normalized = os.path.normpath(path).replace(os.sep, "/")
        if normalized != path or normalized.startswith(("/", "../")) or ".." in normalized.split("/"):
            raise ManualDocumentRejected(
                "safety", "path_traversal", f"路径 {path!r} 含有目录穿越"
            )
        # 控制字符会破坏后续的行号定位与索引；它们在合法 Markdown 里没有用途。
        illegal = [
            char
            for char in text
            if unicodedata.category(char) == "Cc" and char not in "\t\n\r"
        ]
        if illegal:
            raise ManualDocumentRejected(
                "safety",
                "control_characters",
                f"正文含 {len(illegal)} 个控制字符，可能破坏定位与索引",
            )
        if any(pattern.search(text) for pattern in _UNSAFE_MARKUP):
            raise ManualDocumentRejected(
                "safety",
                "unsafe_markup",
                "正文含可执行 HTML/脚本载荷；人工 Markdown 不允许携带活动内容",
            )
        if any(pattern.search(text) for pattern in _HIGH_CONFIDENCE_SECRETS):
            # 不把匹配片段带入异常、日志或响应，避免安全检查本身泄露凭据。
            raise ManualDocumentRejected(
                "safety",
                "suspected_secret",
                "正文疑似包含真实私钥或访问令牌，请先删除或脱敏",
            )

    # -- 阶段 3：解析 ---------------------------------------------------

    def _parse(
        self,
        repo_path: str,
        path: str,
        content: bytes,
        doc_id: str,
        rev_id: str,
        metadata: Mapping[str, Any],
    ) -> dict[str, Any]:
        staging = os.path.join(self._root, doc_id, "staging")
        os.makedirs(staging, exist_ok=True)
        abs_path = os.path.join(staging, os.path.basename(path))
        with open(abs_path, "wb") as handle:
            handle.write(content)

        snapshot = SnapshotMeta(
            snapshot_id=hash_parts("manualsnap", repo_path, doc_id, length=24),
            source_id=repo_path,
            repo_path=repo_path,
            source_kind="file",
            content_digest=sha256_bytes(content),
            authority_level=str(metadata.get("authority_level") or "B"),
            corpus_dialect=metadata.get("corpus_dialect"),
            lifecycle_state="draft",
        )
        file = SnapshotFile(
            path=path,
            blob_oid=sha256_bytes(content),
            mode="100644",
            size=len(content),
            category="md",
            decision="included",
            ingest_role="document",
        )
        ctx = ParseContext(
            snapshot=snapshot,
            stage_dir=staging,
            profiles={"chunking": self._chunking},
            files=(file,),
        )
        try:
            parsed = self._parser.parse_file(ctx, file, abs_path)
        except Exception as exc:  # noqa: BLE001 - 解析失败必须转成明确拒绝
            raise ManualDocumentRejected(
                "parse", "parse_failed", f"解析失败：{exc}"
            ) from exc

        if not parsed.get("chunks"):
            # AC-MAN-07：解析失败不得发布为空文档。只有标题的存根同理——
            # 它进了检索也只会占位。
            raise ManualDocumentRejected(
                "parse", "no_indexable_content", "解析后没有可索引正文"
            )
        # 解析器按批返回（``documents`` 是列表）；人工上传一次只有一份。
        return {
            "document": parsed["documents"][0],
            "sections": parsed["sections"],
            "chunks": parsed["chunks"],
        }

    # -- 阶段 4：查重（MAN-009） -----------------------------------------

    def _check_duplicate(self, normalized_hash: str, doc_id: str) -> None:
        rows = self._store.fetch(
            "SELECT document_id, title, snapshot_url FROM documents"
            " WHERE normalized_hash = ? AND document_id <> ?"
            " AND lifecycle_state IS NOT 'tombstoned' LIMIT 1",
            (normalized_hash, doc_id),
        )
        if rows:
            raise ManualDocumentRejected(
                "dedup",
                "exact_duplicate",
                f"内容与现有文档《{rows[0][1]}》完全相同，不得重复发布",
                existing_document_id=rows[0][0],
                existing_title=rows[0][1],
                existing_snapshot_url=rows[0][2],
            )
        if self._active_duplicate_lookup is not None:
            active = self._active_duplicate_lookup(normalized_hash, doc_id)
            if active is not None:
                raise ManualDocumentRejected(
                    "dedup",
                    "exact_duplicate",
                    f"内容与活动发布中的现有文档《{active.get('title')}》完全相同，"
                    "不得重复发布",
                    existing_document_id=active.get("document_id"),
                    existing_title=active.get("title"),
                    existing_snapshot_url=active.get("snapshot_url"),
                )
        pending = self._store.fetch(
            "SELECT manual_document_id,document_id,revision_history_json "
            "FROM manual_documents WHERE document_id<>? AND "
            "json_extract(revision_history_json,'$.current.normalized_hash')=? LIMIT 1",
            (doc_id, normalized_hash),
        )
        if pending:
            history = _decode_history(pending[0][2])
            raise ManualDocumentRejected(
                "dedup",
                "duplicate_pending_manual_revision",
                "内容与另一条人工 revision 完全相同，不能并发重复投稿",
                existing_manual_document_id=pending[0][0],
                existing_document_id=pending[0][1],
                existing_state=history["current"].get("state"),
            )

    # -- 阶段 5：元数据校验（MAN-005 / MAN-006） --------------------------

    def _check_metadata(self, metadata: Mapping[str, Any]) -> dict[str, Any]:
        checked = dict(metadata)

        missing = [
            name
            for name in REQUIRED_METADATA
            if checked.get(name) in (None, "", [], ())
        ]
        if missing:
            raise ManualDocumentRejected(
                "metadata",
                "missing_required",
                f"缺少必填元数据：{'、'.join(missing)}（MAN-005）",
                missing=missing,
            )

        source_kind = str(checked["source_kind"])
        if source_kind not in MANUAL_SOURCE_KINDS:
            raise ManualDocumentRejected(
                "metadata",
                "bad_source_kind",
                f"来源类型 {source_kind!r} 不合法；可选 {list(MANUAL_SOURCE_KINDS)}",
            )
        for field in ("title", "author"):
            value = checked.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > 500:
                raise ManualDocumentRejected(
                    "metadata", "bad_text_field", f"{field} 必须是 1~500 字符文本", field=field
                )
            checked[field] = value.strip()
        if checked.get("language") not in _LANGUAGES:
            raise ManualDocumentRejected(
                "metadata",
                "bad_language",
                f"language 可选 {sorted(_LANGUAGES)}",
            )
        if checked.get("doc_type") not in _DOC_TYPES:
            raise ManualDocumentRejected(
                "metadata",
                "bad_doc_type",
                f"doc_type 可选 {sorted(_DOC_TYPES)}",
            )
        platforms = checked.get("platforms")
        if (
            not isinstance(platforms, (list, tuple))
            or not platforms
            or any(item not in _PLATFORMS for item in platforms)
        ):
            raise ManualDocumentRejected(
                "metadata",
                "bad_platforms",
                f"platforms 必须是非空列表，值可选 {sorted(_PLATFORMS)}",
            )
        checked["platforms"] = list(dict.fromkeys(platforms))
        levels = checked.get("api_levels")
        if (
            not isinstance(levels, (list, tuple))
            or not levels
            or any(isinstance(item, bool) or not isinstance(item, int) or item < 1 for item in levels)
        ):
            raise ManualDocumentRejected(
                "metadata", "bad_api_levels", "api_levels 必须是非空正整数列表"
            )
        checked["api_levels"] = sorted(set(levels))
        arkts_version = checked.get("arkts_language_version")
        if arkts_version is not None and arkts_version not in _ARKTS_VERSIONS:
            raise ManualDocumentRejected(
                "metadata",
                "bad_arkts_language_version",
                f"arkts_language_version 可选 {sorted(_ARKTS_VERSIONS)}",
            )
        try:
            edited = datetime.fromisoformat(str(checked["edited_at"]).replace("Z", "+00:00"))
            if edited.tzinfo is None:
                raise ValueError("timezone required")
        except ValueError as exc:
            raise ManualDocumentRejected(
                "metadata", "bad_edited_at", "edited_at 必须是带时区的 ISO-8601 时间"
            ) from exc
        # MAN-006：外部资料必须记录原始 URL；内部原创记录作者与内部永久链接。
        if source_kind == "manual_external" and not checked.get("upstream_url"):
            raise ManualDocumentRejected(
                "metadata",
                "missing_upstream_url",
                "外部资料必须记录原始 URL（MAN-006）",
            )
        if checked.get("upstream_url"):
            url = urlsplit(str(checked["upstream_url"]))
            if (
                url.scheme not in {"http", "https"}
                or not url.netloc
                or url.username is not None
                or url.password is not None
            ):
                raise ManualDocumentRejected(
                    "metadata",
                    "bad_upstream_url",
                    "upstream_url 必须是无内嵌凭据的 http/https URL",
                )
        if checked.get("authorization") not in _AUTHORIZATION_STATES:
            raise ManualDocumentRejected(
                "metadata",
                "bad_authorization",
                f"授权状态 {checked.get('authorization')!r} 不合法；"
                f"可选 {sorted(_AUTHORIZATION_STATES)}",
            )
        # 在 managed 发布路径中，上传者的声明不是服务端授权事实；即便旧客户端
        # 传 approved，也先按 pending 隔离，最终决定只能由 reviewer/admin 提交。
        if self._publication is not None and checked.get("authorization") == "approved":
            checked["submitted_authorization"] = "approved"
            checked["authorization"] = "pending"
        return checked

    def _metadata_for_space(
        self, space: str, metadata: Mapping[str, Any]
    ) -> dict[str, Any]:
        spec = self._spaces.get(space)
        if spec is None:
            raise ManualDocumentRejected(
                "safety",
                "unknown_space",
                f"命名空间 {space!r} 未在 manual_spaces.json 登记",
                allowed_spaces=sorted(self._spaces),
            )
        checked = dict(metadata)
        owned = {
            "source_kind": spec["kind"],
            "authority_level": spec["authority_level"],
            "corpus_dialect": spec.get("corpus_dialect"),
        }
        for field, expected in owned.items():
            supplied = checked.get(field)
            if supplied not in (None, "", expected):
                raise ManualDocumentRejected(
                    "metadata",
                    "server_owned_field_mismatch",
                    f"{field} 由命名空间 {space!r} 决定，不接受客户端覆盖",
                    field=field,
                    expected=expected,
                )
            checked[field] = expected
        return checked

    # ------------------------------------------------------------------
    # MAN-008 状态流转
    # ------------------------------------------------------------------

    def submit_for_review(self, manual_document_id: str, *, actor: str) -> str:
        return self._transition(manual_document_id, "in_review", actor=actor)

    def reject(self, manual_document_id: str, *, actor: str, note: str) -> str:
        if not note:
            raise ConfigurationError("退回必须写明原因，否则提交者无从修改")
        return self._transition(manual_document_id, "rejected", actor=actor, note=note)

    def publish(
        self,
        manual_document_id: str,
        *,
        actor: str,
        note: str = "",
        authorization_decision: str | None = None,
        authorization_basis: str | None = None,
    ) -> Any:
        """审核通过并发布。

        **只有这一步**把正文写进 ``documents``/``sections``/``chunks``。
        AC-MAN-08 要求绕过预览或审核直接调用发布 API 时服务端拒绝，
        因此这里强制要求当前状态是 ``in_review``——草稿不能一步登天。
        """
        record = self._load(manual_document_id)
        if record["state"] != "in_review":
            raise ManualDocumentRejected(
                "review",
                "not_in_review",
                f"当前状态为 {record['state']}，必须先提交审核才能发布（MAN-004）",
            )
        content = self._read_revision(record["document_id"], record["content_hash"])
        parsed = self._parse(
            record["repo_path"],
            record["file_path"],
            content,
            record["document_id"],
            record["revision_id"],
            record["metadata"],
        )
        self._check_duplicate(parsed["document"]["normalized_hash"], record["document_id"])
        if self._publication is not None:
            if authorization_decision != "approved" or not (authorization_basis or "").strip():
                raise ManualDocumentRejected(
                    "review",
                    "authorization_not_approved",
                    "发布必须由审核者提交 approved 决定及非空批准依据",
                )
            parent = self._active_release() if self._active_release is not None else None
            if not parent:
                raise ManualDocumentRejected(
                    "review",
                    "no_active_release",
                    "当前没有活动 release，不能创建有确定父版本的发布任务",
                )
            return self._publication.request_publish(
                manual_document_id,
                requested_by=actor,
                parent_release_id=parent,
                rules_fingerprint=self._rules_fingerprint,
                authorization_decision=authorization_decision,
                authorization_basis=authorization_basis or "",
            )
        if record["metadata"].get("authorization") not in _PUBLISHABLE_AUTHORIZATION:
            raise ManualDocumentRejected(
                "review",
                "authorization_not_approved",
                "授权尚未批准，不得发布（LIC-002）",
            )
        with self._store.transaction():
            self._persist(record, parsed)
            return self._transition(manual_document_id, "published", actor=actor, note=note)

    def withdraw(self, manual_document_id: str, *, actor: str, note: str = "") -> Any:
        if self._publication is not None:
            return self._request_lifecycle(
                manual_document_id, action="withdraw", actor=actor, note=note
            )
        return self._retire(manual_document_id, "withdrawn", actor, note)

    def deprecate(self, manual_document_id: str, *, actor: str, note: str = "") -> Any:
        if self._publication is not None:
            return self._request_lifecycle(
                manual_document_id, action="deprecate", actor=actor, note=note
            )
        return self._retire(manual_document_id, "deprecated", actor, note)

    def archive(self, manual_document_id: str, *, actor: str, note: str = "") -> Any:
        if self._publication is not None:
            return self._request_lifecycle(
                manual_document_id, action="archive", actor=actor, note=note
            )
        return self._retire(manual_document_id, "archived", actor, note)

    def restore(self, manual_document_id: str, *, actor: str, note: str = "") -> Any:
        """恢复到已发布。正文与切片重新进入检索。"""
        record = self._load(manual_document_id)
        if record["state"] not in ("withdrawn", "deprecated", "archived"):
            raise ManualDocumentRejected(
                "review", "not_retired", f"状态 {record['state']} 无需恢复"
            )
        if self._publication is not None:
            return self._request_lifecycle(
                manual_document_id, action="restore", actor=actor, note=note
            )
        content = self._read_revision(record["document_id"], record["content_hash"])
        parsed = self._parse(
            record["repo_path"],
            record["file_path"],
            content,
            record["document_id"],
            record["revision_id"],
            record["metadata"],
        )
        with self._store.transaction():
            self._persist(record, parsed)
            return self._transition(
                manual_document_id, "published", actor=actor, note=note
            )

    def _request_lifecycle(
        self,
        manual_document_id: str,
        *,
        action: str,
        actor: str,
        note: str,
    ) -> Any:
        record = self._load(manual_document_id)
        target_state = {
            "withdraw": "withdrawn",
            "deprecate": "deprecated",
            "archive": "archived",
            "restore": "published",
        }[action]
        valid_source = (
            record["state"] == "published"
            if action != "restore"
            else record["state"] in ("withdrawn", "deprecated", "archived")
        )
        if not valid_source:
            raise ManualDocumentRejected(
                "review",
                "invalid_manual_transition",
                f"不允许从 {record['state']!r} 转到 {target_state!r}",
                before=record["state"],
                requested=target_state,
            )
        parent = self._active_release() if self._active_release is not None else None
        if not parent:
            raise ManualDocumentRejected(
                "review",
                "no_active_release",
                "当前没有活动 release，不能创建生命周期发布任务",
            )
        return self._publication.request_lifecycle(
            manual_document_id,
            action=action,
            requested_by=actor,
            parent_release_id=parent,
            rules_fingerprint=self._rules_fingerprint,
            note=note,
        )

    def _retire(self, manual_document_id: str, state: str, actor: str, note: str) -> str:
        """退出检索但保留历史与审计（AC-MAN-05）。

        删的是**切片**而不是文档行：文档行保留，旧链接才仍可解析并显示当前状态。
        走 ``remove_file_artifacts`` 而不是自己删表：切片同时存在于 FTS5 非外部内容表中，
        只删主表会让它们继续出现在检索结果里。
        """
        record = self._load(manual_document_id)
        if record["state"] not in ("published", "withdrawn", "deprecated", "archived"):
            raise ManualDocumentRejected(
                "review", "not_published", f"状态 {record['state']} 不可执行 {state}"
            )
        with self._store.transaction():
            self._store.remove_file_artifacts(
                record["repo_path"], [record["file_path"]]
            )
            self._store.upsert(
                "documents",
                [
                    {
                        "document_id": record["document_id"],
                        "lifecycle_state": state,
                        "chunk_count": 0,
                        "edited_at": _utcnow(),
                    }
                ],
            )
            self._store.commit()
            return self._transition(
                manual_document_id, state, actor=actor, note=note
            )

    # ------------------------------------------------------------------
    # 持久化
    # ------------------------------------------------------------------

    def _persist(self, record: Mapping[str, Any], parsed: Mapping[str, Any]) -> None:
        # 修订后内容变化，``content_hash`` 随之变化，``chunk_id`` 也就变了；
        # 新切片是新主键，覆盖写碰不到旧切片，旧的会永远留在库里并继续被检索到。
        self._store.remove_file_artifacts(record["repo_path"], [record["file_path"]])
        metadata = record["metadata"]
        document = dict(parsed["document"])
        document.update(
            {
                "title": metadata.get("title") or document.get("title"),
                "language": metadata.get("language") or document.get("language"),
                "doc_type": metadata.get("doc_type") or document.get("doc_type"),
                "authority_level": metadata.get("authority_level") or "B",
                "lifecycle_state": "published",
                "license_status": metadata.get("authorization"),
                "review_status": "approved",
                "upstream_url": metadata.get("upstream_url"),
                "upstream_url_status": (
                    "resolved"
                    if metadata.get("upstream_url")
                    else "not_applicable"
                ),
                "edited_at": metadata.get("edited_at"),
                "snapshot_url": doc_snapshot_url(
                    record["document_id"], record["revision_id"]
                ),
                "api_levels": json.dumps(
                    list(metadata.get("api_levels") or []), ensure_ascii=False
                ),
                "arkts_language_version": metadata.get("arkts_language_version"),
                "chunk_count": len(parsed["chunks"]),
            }
        )
        # 解析产物里的 schema/统计字段不属于 documents 表，逐一挑出需要的列，
        # 而不是整包写入——整包写入会依赖 extra_json 兜底，把统计信息混进事实表。
        self._store.upsert("documents", [_document_row(document)])
        self._store.upsert(
            "document_revisions",
            [
                {
                    "revision_id": record["revision_id"],
                    "document_id": record["document_id"],
                    "blob_oid": record["content_hash"],
                    "raw_hash": document.get("raw_hash"),
                    "normalized_hash": document.get("normalized_hash"),
                    "observed_at": _utcnow(),
                }
            ],
        )
        sections = [_section_row(item) for item in parsed["sections"]]
        if sections:
            self._store.upsert("sections", sections)
        chunks = [_chunk_row(item, metadata) for item in parsed["chunks"]]
        self._store.upsert("chunks", chunks)
        # MAN-010：切片必须同时进入全文索引，否则发布后搜不到。
        self._store.sync_chunk_index(chunks)
        self._store.commit()

    def _upsert_draft(
        self,
        *,
        doc_id: str,
        revision: str,
        content_hash: str,
        repo_path: str,
        file_path: str,
        metadata: Mapping[str, Any],
        uploaded_by: str,
        original_filename: str,
        normalized_hash: str | None,
    ) -> str:
        manual_id = hash_parts("manualdoc", doc_id, length=24)
        existing = self._store.fetch(
            "SELECT revision_history_json FROM manual_documents WHERE manual_document_id = ?",
            (manual_id,),
        )
        history = _decode_history(existing[0][0] if existing else None)
        previous = dict(history.get("current") or {})
        unchanged_draft = bool(
            existing
            and previous.get("state") == "draft"
            and previous.get("revision_id") == revision
            and previous.get("content_hash") == content_hash
            and previous.get("repo_path") == repo_path
            and previous.get("file_path") == file_path
            and previous.get("metadata") == dict(metadata)
            and previous.get("normalized_hash") == normalized_hash
        )
        if unchanged_draft:
            # HTTP 重试必须返回原草稿，不能重复增加 manual_revision/history/audit。
            return manual_id
        current = {
            "revision_id": revision,
            "content_hash": content_hash,
            "repo_path": repo_path,
            "file_path": file_path,
            "state": "draft",
            "metadata": dict(metadata),
            "manual_revision": f"r{len(history['history']) + 1}",
            "normalized_hash": normalized_hash,
        }
        # 新草稿与在线 revision 是正交事实。修订期间继续保留已激活指针，
        # 直到新候选 RuntimeBundle 真正切换成功。
        for name in (
            "active_revision_id",
            "active_release_id",
            "active_lifecycle_state",
        ):
            if previous.get(name):
                current[name] = previous[name]
        if (
            current.get("active_revision_id")
            and "active_lifecycle_state" not in current
        ):
            current["active_lifecycle_state"] = previous.get("state")
        history["current"] = current
        history["history"].append(
            {
                "revision_id": revision,
                "content_hash": content_hash,
                "state": "draft",
                "actor": uploaded_by,
                "at": _utcnow(),
                "note": "",
            }
        )
        self._store.upsert(
            "manual_documents",
            [
                {
                    "manual_document_id": manual_id,
                    "document_id": doc_id,
                    "original_filename": original_filename,
                    "uploaded_by": uploaded_by,
                    "author": metadata.get("author"),
                    "authorization": metadata.get("authorization"),
                    "internal_links_json": json.dumps(
                        {"snapshot_url": doc_snapshot_url(doc_id, revision)},
                        ensure_ascii=False,
                    ),
                    "revision_history_json": json.dumps(history, ensure_ascii=False),
                    "uploaded_at": _utcnow(),
                    "edited_at": metadata.get("edited_at"),
                }
            ],
        )
        self._store.commit()
        self._admin._audit(  # noqa: SLF001 - 人工服务与治理服务共用唯一审计事实
            actor=uploaded_by,
            action=(
                "manual_document.revised"
                if existing
                else "manual_document.uploaded"
            ),
            object_type="manual_document",
            object_id=manual_id,
            before=(
                {
                    "revision_id": previous.get("revision_id"),
                    "state": previous.get("state"),
                }
                if existing
                else {}
            ),
            after={"revision_id": revision, "state": "draft"},
        )
        return manual_id

    def _transition(
        self, manual_document_id: str, state: str, *, actor: str, note: str = ""
    ) -> str:
        with self._store.transaction():
            return self._transition_in_transaction(
                manual_document_id, state, actor=actor, note=note
            )

    def _transition_in_transaction(
        self, manual_document_id: str, state: str, *, actor: str, note: str = ""
    ) -> str:
        if state not in MANUAL_STATES:
            raise ConfigurationError(f"未知状态 {state!r}；可选 {list(MANUAL_STATES)}")
        if not actor:
            raise ConfigurationError("状态变更必须记录操作人")
        rows = self._store.fetch(
            "SELECT revision_history_json FROM manual_documents WHERE manual_document_id = ?",
            (manual_document_id,),
        )
        if not rows:
            raise ConfigurationError(f"人工文档不存在: {manual_document_id}")
        history = _decode_history(rows[0][0])
        before = history["current"].get("state")
        if state == "rejected":
            self._assert_no_inflight_publication(manual_document_id)
        allowed = {
            "draft": frozenset({"in_review"}),
            "rejected": frozenset({"in_review"}),
            "in_review": frozenset({"rejected", "published"}),
            "published": frozenset({"withdrawn", "deprecated", "archived"}),
            "withdrawn": frozenset({"published"}),
            "deprecated": frozenset({"published"}),
            "archived": frozenset({"published"}),
        }
        if state not in allowed.get(str(before), frozenset()):
            raise ManualDocumentRejected(
                "review",
                "invalid_manual_transition",
                f"不允许从 {before!r} 转到 {state!r}",
                before=before,
                requested=state,
            )
        history["current"]["state"] = state
        history["history"].append(
            {
                "revision_id": history["current"].get("revision_id"),
                "content_hash": history["current"].get("content_hash"),
                "state": state,
                "actor": actor,
                "at": _utcnow(),
                "note": note,
            }
        )
        self._store.upsert(
            "manual_documents",
            [
                {
                    "manual_document_id": manual_document_id,
                    "reviewer": actor if state in ("published", "rejected") else None,
                    "revision_history_json": json.dumps(history, ensure_ascii=False),
                }
            ],
        )
        self._store.commit()
        if self._admin is not None:
            self._admin._audit(  # noqa: SLF001 - 审计入口在 AdminService，故意共用
                actor=actor,
                action=f"manual_document.{state}",
                object_type="manual_document",
                object_id=manual_document_id,
                before={"state": before},
                after={"state": state, "note": note},
            )
        return state

    def _assert_no_inflight_publication(self, manual_document_id: str) -> None:
        if self._publication is None:
            return
        rows = self._store.fetch(
            "SELECT job_id,revision_id,status FROM publication_jobs "
            "WHERE manual_document_id=? AND status IN "
            "('queued','snapshotting','building','validating','activating') "
            "ORDER BY created_at LIMIT 1",
            (manual_document_id,),
        )
        if rows:
            job_id, revision, status = rows[0]
            raise ManualDocumentRejected(
                "review",
                "publication_in_progress",
                "发布候选仍在构建或激活，当前 revision 暂时不可修改或退回",
                job_id=job_id,
                revision_id=revision,
                publication_status=status,
            )

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    def history(self, manual_document_id: str) -> list[dict[str, Any]]:
        return self._load(manual_document_id)["history"]

    def state(self, manual_document_id: str) -> str:
        return self._load(manual_document_id)["state"]

    def is_searchable(self, manual_document_id: str) -> bool:
        if self._publication is None:
            return self.state(manual_document_id) in _SEARCHABLE_STATES
        record = self._load(manual_document_id)
        return bool(
            self._retrieval_status(manual_document_id, record.get("revision_id")).get(
                "searchable"
            )
        )

    def review_queue(
        self, *, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """只从人工控制表读取；冻结 Git/PDF 语料结构上不可能进入队列。"""
        requested = "in_review" if status in (None, "unreviewed") else status
        if requested not in MANUAL_STATES:
            raise ConfigurationError(
                f"未知人工审核状态 {requested!r}；可选 {list(MANUAL_STATES)}"
            )
        rows = self._store.fetch(
            "SELECT manual_document_id,document_id,uploaded_by,edited_at,"
            "revision_history_json FROM manual_documents ORDER BY edited_at DESC,"
            "manual_document_id LIMIT ?",
            (max(1, min(int(limit) * 5, 2500)),),
        )
        result: list[dict[str, Any]] = []
        for manual_id, document_id_value, uploaded_by, edited_at, raw in rows:
            history = _decode_history(raw)
            current = history["current"]
            state = current.get("state") or "draft"
            if state != requested:
                continue
            publication = self._retrieval_status(manual_id, current.get("revision_id"))
            metadata = dict(current.get("metadata") or {})
            result.append(
                {
                    "manual_document_id": manual_id,
                    "document_id": document_id_value,
                    "revision_id": current.get("revision_id"),
                    "active_revision_id": publication.get("active_revision_id"),
                    "state": state,
                    "review_status": state,
                    "title": metadata.get("title"),
                    "repo_path": current.get("repo_path"),
                    "file_path": current.get("file_path"),
                    "metadata": metadata,
                    "uploaded_by": uploaded_by,
                    "edited_at": edited_at,
                    "retrieval_status": publication,
                }
            )
            if len(result) >= limit:
                break
        return result

    def detail(self, manual_document_id: str) -> dict[str, Any]:
        record = self._load(manual_document_id)
        content = self._read_revision(record["document_id"], record["content_hash"])
        parsed = self._parse(
            record["repo_path"],
            record["file_path"],
            content,
            record["document_id"],
            record["revision_id"],
            record["metadata"],
        )
        retrieval = self._retrieval_status(
            manual_document_id, record.get("revision_id")
        )
        return {
            "manual_document_id": manual_document_id,
            "document_id": record["document_id"],
            "revision_id": record["revision_id"],
            "active_revision_id": retrieval.get("active_revision_id"),
            "active_release_id": retrieval.get("active_release_id"),
            "state": record["state"],
            "searchable": self.is_searchable(manual_document_id),
            "repo_path": record["repo_path"],
            "file_path": record["file_path"],
            "metadata": dict(record["metadata"]),
            "uploaded_by": record.get("uploaded_by"),
            "edited_at": record.get("edited_at"),
            "content": content.decode("utf-8-sig"),
            "preview": _preview_of(parsed),
            "history": record["history"],
            "retrieval_status": retrieval,
        }

    def _retrieval_status(
        self, manual_document_id: str, revision_id_value: str | None
    ) -> dict[str, Any]:
        control_rows = self._store.fetch(
            "SELECT document_id,revision_history_json FROM manual_documents "
            "WHERE manual_document_id=?",
            (manual_document_id,),
        )
        document_id_value = control_rows[0][0] if control_rows else None
        current = (
            _decode_history(control_rows[0][1])["current"] if control_rows else {}
        )
        rows = self._store.fetch(
            "SELECT p.status,p.job_id,p.candidate_release_id,p.revision_id,p.activated_at,"
            "j.error_code FROM manual_publications p LEFT JOIN publication_jobs j "
            "ON j.job_id=p.job_id WHERE p.manual_document_id=? "
            "ORDER BY p.created_at DESC LIMIT 1",
            (manual_document_id,),
        )
        if not rows:
            active_revision = current.get("active_revision_id")
            active_release = current.get("active_release_id")
            active_state = current.get("active_lifecycle_state")
            runtime_release = (
                self._active_release() if self._active_release is not None else None
            )
            searchable = self._active_membership(
                document_id_value,
                active_revision,
                fallback=bool(
                    active_revision
                    and active_release
                    and active_state in _SEARCHABLE_STATES
                    and runtime_release == active_release
                ),
            )
            return {
                "status": "not_started",
                "job_id": None,
                "release_id": active_release,
                "candidate_release_id": None,
                "active_revision_id": active_revision,
                "active_release_id": active_release,
                "error_code": None,
                "searchable": searchable,
            }
        (
            state,
            job_id,
            candidate_release,
            published_revision,
            activated_at,
            error_code,
        ) = rows[0]
        row_active = state == "active" and activated_at is not None
        active_revision = current.get("active_revision_id") or (
            published_revision if row_active else None
        )
        active_release = current.get("active_release_id") or (
            candidate_release if row_active else None
        )
        active_state = current.get("active_lifecycle_state") or (
            current.get("state") if active_revision else None
        )
        runtime_release = (
            self._active_release() if self._active_release is not None else None
        )
        searchable = self._active_membership(
            document_id_value,
            active_revision,
            fallback=bool(
                active_revision
                and active_release
                and active_state in _SEARCHABLE_STATES
                and runtime_release == active_release
            ),
        )
        return {
            "status": state,
            "job_id": job_id,
            "release_id": active_release,
            "candidate_release_id": candidate_release,
            "active_revision_id": active_revision,
            "active_release_id": active_release,
            "current_revision_id": revision_id_value,
            "error_code": error_code,
            "searchable": searchable,
        }

    def _active_membership(
        self,
        document_id_value: str | None,
        revision_id_value: str | None,
        *,
        fallback: bool,
    ) -> bool:
        checker = getattr(self._publication, "is_active_member", None)
        if not callable(checker):
            return fallback
        return bool(checker(document_id_value or "", revision_id_value or ""))

    def _load(self, manual_document_id: str) -> dict[str, Any]:
        rows = self._store.fetch(
            "SELECT document_id, revision_history_json, uploaded_by, edited_at "
            "FROM manual_documents"
            " WHERE manual_document_id = ?",
            (manual_document_id,),
        )
        if not rows:
            raise ConfigurationError(f"人工文档不存在: {manual_document_id}")
        history = _decode_history(rows[0][1])
        current = history["current"]
        return {
            "manual_document_id": manual_document_id,
            "document_id": rows[0][0],
            "revision_id": current.get("revision_id"),
            "content_hash": current.get("content_hash"),
            "repo_path": current.get("repo_path"),
            "file_path": current.get("file_path"),
            "metadata": current.get("metadata") or {},
            "state": current.get("state") or "draft",
            "history": history["history"],
            "uploaded_by": rows[0][2],
            "edited_at": rows[0][3],
        }

    # ------------------------------------------------------------------

    def _repo_path(self, space: str) -> str:
        spec = self._spaces.get(space)
        if spec is None:
            raise ConfigurationError(f"人工命名空间未登记: {space}")
        return str(spec["repo_path"])

    def _revision_path(self, doc_id: str, content_hash: str) -> str:
        return os.path.join(self._root, doc_id, f"{content_hash}.md")

    def _write_revision(self, doc_id: str, content_hash: str, content: bytes) -> None:
        path = self._revision_path(doc_id, content_hash)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path):
            return
        temporary = f"{path}.{hash_parts('manual-write', os.getpid(), _utcnow(), length=12)}.tmp"
        try:
            with open(temporary, "xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _read_revision(self, doc_id: str, content_hash: str) -> bytes:
        path = self._revision_path(doc_id, content_hash)
        if not os.path.exists(path):
            raise ConfigurationError(f"修订正文丢失: {path}")
        with open(path, "rb") as handle:
            return handle.read()


# ----------------------------------------------------------------------


def _utcnow() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds")


def _space_index(config: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    if config is None:
        return {name: dict(spec) for name, spec in _DEFAULT_MANUAL_SPACES.items()}
    namespace = str(config.get("namespace") or MANUAL_NAMESPACE)
    if namespace != MANUAL_NAMESPACE:
        raise ConfigurationError(
            f"manual_spaces namespace 必须是 {MANUAL_NAMESPACE!r}，实际 {namespace!r}"
        )
    result: dict[str, dict[str, Any]] = {}
    for raw in config.get("spaces") or ():
        space = str(raw.get("space") or "")
        repo_path = str(raw.get("repo_path") or "")
        kind = str(raw.get("kind") or "")
        authority = str(raw.get("authority_level") or "")
        if (
            not space
            or space in result
            or repo_path != f"{MANUAL_NAMESPACE}/{space}"
            or kind not in MANUAL_SOURCE_KINDS
            or not authority
        ):
            raise ConfigurationError(f"manual_spaces 中存在无效空间登记: {raw!r}")
        result[space] = {
            "repo_path": repo_path,
            "kind": kind,
            "authority_level": authority,
            "corpus_dialect": raw.get("corpus_dialect"),
        }
    if not result:
        raise ConfigurationError("manual_spaces 至少需要登记一个空间")
    return result


def _decode_history(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {"current": {}, "history": []}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"current": {}, "history": []}
    data.setdefault("current", {})
    data.setdefault("history", [])
    return data


_DOCUMENT_COLUMNS = frozenset(
    """document_id revision_id snapshot_id repo_path file_path title language
    translation_key doc_type source_format authority_level corpus_dialect
    lifecycle_state version_status api_levels arkts_language_version raw_hash
    normalized_hash bytes extent chunk_count snapshot_url upstream_url
    upstream_url_status source_commit source_commit_committed_at fetched_at
    indexed_at edited_at last_checked_at license_status review_status
    dedup_cluster_id is_primary translation_of chunking_profile_version
    analyzer_profile_version""".split()
)

_SECTION_COLUMNS = frozenset(
    "section_id document_id revision_id heading_path title level line_start"
    " line_end page_start page_end".split()
)

_CHUNK_COLUMNS = frozenset(
    """chunk_id document_id revision_id snapshot_id chunk_index heading_path
    section_title text embed_text content_hash chars line_start line_end
    page_start page_end printed_page_start printed_page_end locator
    printed_locator language authority_level corpus_dialect source_format
    chunking_profile_version analyzer_profile_version snapshot_url""".split()
)


def _document_row(document: Mapping[str, Any]) -> dict[str, Any]:
    row = {key: value for key, value in document.items() if key in _DOCUMENT_COLUMNS}
    row["version_status"] = document.get("version_status") or "unknown"
    return row


def _section_row(section: Mapping[str, Any]) -> dict[str, Any]:
    row = {key: value for key, value in section.items() if key in _SECTION_COLUMNS}
    row["heading_path"] = json.dumps(
        section.get("heading_path") or [], ensure_ascii=False
    )
    return row


def _chunk_row(chunk: Mapping[str, Any], metadata: Mapping[str, Any]) -> dict[str, Any]:
    row = {key: value for key, value in chunk.items() if key in _CHUNK_COLUMNS}
    row["heading_path"] = json.dumps(chunk.get("heading_path") or [], ensure_ascii=False)
    row["authority_level"] = metadata.get("authority_level") or "B"
    return row


def _preview_of(parsed: Mapping[str, Any]) -> dict[str, Any]:
    """预览只给结构与前几段，不回传整篇正文——上传者手里本来就有原文。"""
    document = parsed["document"]
    return {
        "title": document.get("title"),
        "sections": len(parsed["sections"]),
        "chunks": len(parsed["chunks"]),
        "chars": sum(item.get("chars") or 0 for item in parsed["chunks"]),
        "outline": [
            {"heading_path": item.get("heading_path"), "level": item.get("level")}
            for item in parsed["sections"][:50]
        ],
        "first_chunks": [
            {"heading_path": item.get("heading_path"), "text": item.get("text")}
            for item in parsed["chunks"][:3]
        ],
        "api_levels": document.get("api_levels"),
        "version_status": document.get("version_status"),
    }
