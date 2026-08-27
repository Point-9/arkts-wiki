"""FastAPI 薄封装（ADR-004）。

**薄**是硬性要求：本模块只做传输、序列化与错误码映射，不含任何检索规则。
阈值、排序、去重折叠、能力校验全部发生在 :class:`SearchService`；
一旦规则渗进 HTTP 层，CLI 与评测回放走的就不再是同一条执行路径，
而 SEA-014 的「同一契约」也就只在 HTTP 上成立。

本模块**故意不写** ``from __future__ import annotations``：FastAPI 依赖运行时
可解析的类型注解，延迟注解会让请求体模型被误判为查询参数。
"""

from enum import StrEnum
from typing import Annotated, Any, Dict, List, Literal, Optional, Sequence

from fastapi import FastAPI, HTTPException, Query, Request, Response, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import APIKeyCookie
from pydantic import BaseModel, Field

from ..errors import ConfigurationError
from ..identity import hash_parts
from ..index.backends.base import FilterExpression
from .admin import AdminService, GovernanceConflict
from .auth import (
    AuthService,
    AuthorizationError,
    Capability,
    Principal,
    SessionCookiePolicy,
    require_capability,
    require_trusted_origin,
)
from .ai import AIRequest, AIService
from .ai_contracts import AIResponse, AIServiceError, InternalError
from .catalog import CatalogService
from .contracts import CALLER_DOCUMENT_SEARCH, CALLERS
from .library import DEFAULT_OVERVIEW_LANGUAGE, MAX_CATEGORY_PAGE, LibraryService
from .manual import ManualDocumentRejected, ManualDocumentService
from .publication import PublicationConflict, PublicationError
from .runtime import RuntimeRouter
from .search import SearchRequest, SearchService
from .search_errors import UnsupportedSearchCapability

__all__ = [
    "create_app",
    "FilterPayload",
    "SearchPayload",
    "AskPayload",
    "SaveDraftPayload",
    "ResolvePayload",
    "DocumentLinksPayload",
    "DocumentLinksResponse",
    "ReviewPayload",
    "LifecyclePayload",
    "ManualUploadPayload",
    "ManualActionPayload",
    "ManualMetadataPayload",
    "LoginPayload",
]


class FilterPayload(BaseModel):
    field: str
    operator: str
    values: List[Any] = Field(default_factory=list)
    lower: Optional[Any] = None
    upper: Optional[Any] = None
    include_unknown: bool = False


class SearchPayload(BaseModel):
    query: str
    limit: Optional[int] = None
    channels: Optional[List[str]] = None
    filters: List[FilterPayload] = Field(default_factory=list)
    exact_anchors: List[str] = Field(default_factory=list)
    caller: str = CALLER_DOCUMENT_SEARCH


class AskPayload(BaseModel):
    question: str
    session_id: Optional[str] = None
    user_id: Optional[str] = None
    user_material: str = ""
    conversation_context: List[Dict[str, str]] = Field(default_factory=list)


class SaveDraftPayload(BaseModel):
    """AIA-009：回答默认临时，只有显式保存才形成草稿。

    此处必须回传完整报告而不是服务端缓存 request_id：服务端缓存等于把
    未保存回答落到服务器上，而 AIA-009 要求默认不持久化。
    """

    question: str
    response: Dict[str, Any]
    saved_by: Optional[str] = Field(default=None, deprecated=True)


class ResolvePayload(BaseModel):
    url: str


class DocumentLinksPayload(BaseModel):
    hrefs: list[Annotated[str, Field(max_length=4096)]] = Field(max_length=1000)


class DocumentLinkResolutionResponse(BaseModel):
    source_href: str
    kind: Literal["relative", "external", "same_page", "invalid"]
    status: Literal[
        "resolved",
        "target_missing",
        "ambiguous",
        "external",
        "same_page",
        "invalid",
    ]
    resolved_href: str | None
    target_document_id: str | None
    fragment: str | None
    fallback_href: str | None
    message: str


class DocumentLinksResponse(BaseModel):
    document_id: str
    links: list[DocumentLinkResolutionResponse]


class ReviewPayload(BaseModel):
    status: str
    reviewer: Optional[str] = Field(default=None, deprecated=True)
    note: str = ""


class LifecyclePayload(BaseModel):
    state: str
    actor: Optional[str] = Field(default=None, deprecated=True)
    reason: str = ""


class ManualMetadataPayload(BaseModel):
    title: str
    author: str
    platforms: List[str]
    api_levels: List[int]
    language: str
    doc_type: str
    authorization: str = "pending"
    edited_at: str
    upstream_url: Optional[str] = None
    arkts_language_version: Optional[str] = None
    # 迁移期接受旧客户端字段；ManualDocumentService 会忽略客户端对服务端字段的覆盖。
    source_kind: Optional[str] = None
    authority_level: Optional[str] = None
    corpus_dialect: Optional[str] = None


class ManualUploadPayload(BaseModel):
    space: str
    path: str
    content: str
    metadata: ManualMetadataPayload
    uploaded_by: Optional[str] = Field(default=None, deprecated=True)
    original_filename: Optional[str] = None


class ManualActionPayload(BaseModel):
    actor: Optional[str] = Field(default=None, deprecated=True)
    note: str = ""
    authorization_decision: Optional[Literal["approved", "denied"]] = None
    authorization_basis: Optional[str] = None


class ManualAction(StrEnum):
    SUBMIT = "submit"
    REJECT = "reject"
    PUBLISH = "publish"
    WITHDRAW = "withdraw"
    DEPRECATE = "deprecate"
    ARCHIVE = "archive"
    RESTORE = "restore"


class LoginPayload(BaseModel):
    username: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=1, max_length=1024)


class AuthSessionResponse(BaseModel):
    principal_id: str
    roles: List[str]
    capabilities: List[str]
    session_id: Optional[str] = None
    authenticated_at: Optional[str] = None
    expires_at: str


class LogoutResponse(BaseModel):
    principal_id: str
    logged_out: bool


class APIErrorResponse(BaseModel):
    """管理面稳定错误体；各阶段可按需补充上下文字段。"""

    code: str
    message: Optional[str] = None
    error: Optional[str] = None
    request_id: Optional[str] = None
    stage: Optional[str] = None
    retryable: Optional[bool] = None
    context: Optional[Dict[str, Any]] = None
    details: Optional[List[Dict[str, Any]]] = None


_AUTH_RESPONSES = {
    401: {"model": APIErrorResponse, "description": "未登录、会话失效或凭据错误"},
    403: {"model": APIErrorResponse, "description": "权限不足或请求来源不受信任"},
}
_CONFLICT_RESPONSE = {
    409: {"model": APIErrorResponse, "description": "状态冲突或幂等发布冲突"}
}


class ManualPreviewResponse(BaseModel):
    title: Optional[str] = None
    sections: int
    chunks: int
    chars: int
    outline: List[Dict[str, Any]]
    first_chunks: List[Dict[str, Any]]
    api_levels: Optional[Any] = None
    version_status: Optional[str] = None


class RetrievalStatusResponse(BaseModel):
    status: str
    job_id: Optional[str] = None
    release_id: Optional[str] = None
    candidate_release_id: Optional[str] = None
    active_revision_id: Optional[str] = None
    active_release_id: Optional[str] = None
    current_revision_id: Optional[str] = None
    error_code: Optional[str] = None


class ManualDraftResponse(BaseModel):
    manual_document_id: str
    document_id: str
    revision_id: str
    state: str
    repo_path: str
    file_path: str
    metadata: ManualMetadataPayload
    preview: ManualPreviewResponse


class ManualStateResponse(BaseModel):
    manual_document_id: str
    state: str


class PublicationJobResponse(BaseModel):
    job_id: str
    idempotency_key: str
    manual_document_id: str
    document_id: str
    revision_id: str
    action: str
    parent_release_id: str
    candidate_release_id: Optional[str] = None
    rules_fingerprint: str
    requested_by: str
    status: str
    stage: str
    attempts: int
    max_attempts: int
    lease_owner: Optional[str] = None
    lease_expires_at: Optional[str] = None
    progress: Dict[str, Any]
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    retryable: bool
    knowledge_digest: Optional[str] = None
    index_input_digest: Optional[str] = None
    staging_path: Optional[str] = None
    created_at: str
    updated_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    activated_at: Optional[str] = None


class ManualQueueItemResponse(BaseModel):
    manual_document_id: str
    document_id: str
    revision_id: str
    active_revision_id: Optional[str] = None
    state: str
    review_status: str
    title: Optional[str] = None
    repo_path: str
    file_path: str
    metadata: ManualMetadataPayload
    uploaded_by: str
    edited_at: Optional[str] = None
    retrieval_status: RetrievalStatusResponse


class ReviewQueueResponse(BaseModel):
    documents: List[ManualQueueItemResponse]


class ManualDetailResponse(BaseModel):
    manual_document_id: str
    document_id: str
    revision_id: str
    active_revision_id: Optional[str] = None
    active_release_id: Optional[str] = None
    state: str
    searchable: bool
    repo_path: str
    file_path: str
    metadata: ManualMetadataPayload
    uploaded_by: str
    edited_at: Optional[str] = None
    content: str
    preview: ManualPreviewResponse
    history: List[Dict[str, Any]]
    retrieval_status: RetrievalStatusResponse


class ManualBatchResponse(BaseModel):
    accepted: List[ManualDraftResponse]
    rejected: List[Dict[str, Any]]


class PublicationJobsResponse(BaseModel):
    jobs: List[PublicationJobResponse]


def create_app(
    service: SearchService,
    ai_service: AIService | None = None,
    *,
    library: LibraryService | None = None,
    catalog: CatalogService | None = None,
    admin: AdminService | None = None,
    manual: ManualDocumentService | None = None,
    auth: AuthService | None = None,
    cookie_policy: SessionCookiePolicy | None = None,
    trusted_origins: Sequence[str] = (),
    publication: Any | None = None,
    runtime: RuntimeRouter | None = None,
) -> FastAPI:
    app = FastAPI(title="ArkTS Wiki 统一检索", version="2.0.0")

    @app.exception_handler(UnsupportedSearchCapability)
    async def _unsupported(request: Request, exc: UnsupportedSearchCapability):
        body = exc.to_response(_request_id(request)).to_dict()
        return JSONResponse(status_code=body["http_status"], content=body)

    @app.exception_handler(AIServiceError)
    async def _ai_failed(request: Request, exc: AIServiceError):
        body = exc.to_response(_request_id(request)).to_dict()
        return JSONResponse(status_code=body["http_status"], content=body)

    @app.exception_handler(ConfigurationError)
    async def _bad_request(request: Request, exc: ConfigurationError):
        # 对象不存在与参数不合法在 L5 都是 ConfigurationError；
        # 在边界上区分 404/400，而不是让服务层去感知 HTTP 语义。
        message = str(exc)
        status = 404 if "不存在" in message else 400
        return JSONResponse(
            status_code=status,
            content={
                "code": "configuration_error",
                "error": message,
                "request_id": _request_id(request),
            },
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_failed(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "code": "request_validation_failed",
                "message": "请求字段校验失败",
                "details": [
                    {key: value for key, value in item.items() if key != "ctx"}
                    for item in exc.errors()
                ],
                "request_id": _request_id(request),
            },
        )

    @app.exception_handler(ManualDocumentRejected)
    async def _manual_rejected(request: Request, exc: ManualDocumentRejected):
        # MAN-011：拒绝必须说明是哪一环、为什么。422 而非 400：
        # 请求格式本身是对的，是内容或元数据未通过发布前校验。
        status = 409 if exc.code in {
            "invalid_manual_transition",
            "not_in_review",
            "not_retired",
            "not_published",
            "publication_already_running",
            "publication_in_progress",
        } else 422
        return JSONResponse(status_code=status, content={**exc.to_dict(), "request_id": _request_id(request)})

    @app.exception_handler(GovernanceConflict)
    async def _governance_conflict(request: Request, exc: GovernanceConflict):
        return JSONResponse(
            status_code=409,
            content={
                "code": exc.code,
                "message": str(exc),
                "request_id": _request_id(request),
            },
        )

    @app.exception_handler(AuthorizationError)
    async def _authorization_failed(request: Request, exc: AuthorizationError):
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_detail(request_id=_request_id(request)),
        )

    @app.exception_handler(PublicationError)
    async def _publication_failed(request: Request, exc: PublicationError):
        if isinstance(exc, PublicationConflict):
            status = 404 if exc.code.endswith("_not_found") else 409
        else:
            status = 422
        return JSONResponse(
            status_code=status,
            content={**exc.to_dict(), "request_id": _request_id(request)},
        )

    @app.get("/v1/capabilities")
    def capabilities() -> dict:
        if runtime is None:
            return service.capabilities.to_dict()
        with runtime.lease() as bundle:
            return bundle.search.capabilities.to_dict()

    @app.post("/v1/search")
    def search(payload: SearchPayload, request: Request) -> dict:
        if payload.caller not in CALLERS:
            raise UnsupportedSearchCapability(
                [f"caller:{payload.caller}"],
                f"未知调用方 {payload.caller!r}；可选 {list(CALLERS)}",
            )
        if runtime is None:
            active_service = service
            channels = tuple(payload.channels or active_service.capabilities.supported_channels[:1])
            response = active_service.search(
                SearchRequest(
                    query=payload.query,
                    limit=payload.limit,
                    channels=channels,
                    filters=_expressions(payload.filters),
                    exact_anchors=tuple(payload.exact_anchors),
                    caller=payload.caller,
                )
            )
            return response.to_dict()
        with runtime.lease() as bundle:
            active_service = bundle.search
            channels = tuple(payload.channels or active_service.capabilities.supported_channels[:1])
            response = active_service.search(
                SearchRequest(
                    query=payload.query,
                    limit=payload.limit,
                    channels=channels,
                    filters=_expressions(payload.filters),
                    exact_anchors=tuple(payload.exact_anchors),
                    caller=payload.caller,
                )
            )
            return response.to_dict()

    policy = cookie_policy or SessionCookiePolicy()
    app.state.auth_cookie_name = policy.name
    session_scheme = APIKeyCookie(
        name=policy.name,
        scheme_name="SessionCookie",
        description="本地管理员登录后由服务端设置的 HttpOnly 会话 Cookie",
        auto_error=False,
    )
    security_dependencies = (
        [Security(session_scheme)] if auth is not None else []
    )
    if auth is not None:
        _mount_auth(
            app,
            auth,
            policy,
            tuple(trusted_origins),
            security_dependencies,
        )
    if ai_service is not None:
        _mount_ai(
            app,
            ai_service,
            runtime=runtime,
            auth=auth,
            trusted_origins=tuple(trusted_origins),
            security_dependencies=security_dependencies,
        )
    if library is not None:
        _mount_library(app, library, runtime=runtime)
    if catalog is not None:
        _mount_catalog(app, catalog)
    if admin is not None:
        _mount_admin(
            app,
            admin,
            manual=manual,
            auth=auth,
            trusted_origins=tuple(trusted_origins),
            publication=publication,
            security_dependencies=security_dependencies,
        )
    if manual is not None:
        _mount_manual(
            app,
            manual,
            auth=auth,
            trusted_origins=tuple(trusted_origins),
            security_dependencies=security_dependencies,
        )

    return app


def _mount_auth(
    app: FastAPI,
    auth: AuthService,
    cookie: SessionCookiePolicy,
    trusted_origins: Sequence[str],
    security_dependencies: Sequence[Any],
) -> None:
    @app.post(
        "/v1/auth/login",
        response_model=AuthSessionResponse,
        responses=_AUTH_RESPONSES,
    )
    def login(payload: LoginPayload, request: Request):
        if trusted_origins:
            require_trusted_origin(request.method, request.headers.get("origin"), trusted_origins)
        issued = auth.login(payload.username, payload.password)
        body = {
            "principal_id": issued.principal.principal_id,
            "roles": sorted(role.value for role in issued.principal.roles),
            "capabilities": sorted(cap.value for cap in issued.principal.capabilities),
            "expires_at": issued.expires_at.isoformat(),
        }
        response = JSONResponse(content=body)
        from datetime import datetime, timezone

        max_age = max(1, int((issued.expires_at - datetime.now(timezone.utc)).total_seconds()))
        response.set_cookie(value=issued.token, **cookie.set_cookie_kwargs(max_age=max_age))
        return response

    @app.get(
        "/v1/auth/session",
        response_model=AuthSessionResponse,
        responses=_AUTH_RESPONSES,
        dependencies=security_dependencies,
    )
    def session(request: Request) -> dict:
        return _principal_response(auth.authenticate(request.cookies.get(cookie.name)))

    @app.post(
        "/v1/auth/logout",
        response_model=LogoutResponse,
        responses=_AUTH_RESPONSES,
        dependencies=security_dependencies,
    )
    def logout(request: Request):
        if trusted_origins:
            require_trusted_origin(request.method, request.headers.get("origin"), trusted_origins)
        principal = auth.logout(request.cookies.get(cookie.name))
        response = JSONResponse(content={"principal_id": principal.principal_id, "logged_out": True})
        response.delete_cookie(**cookie.delete_cookie_kwargs())
        return response


def _mount_manual(
    app: FastAPI,
    manual: ManualDocumentService,
    *,
    auth: AuthService | None,
    trusted_origins: Sequence[str],
    security_dependencies: Sequence[Any],
) -> None:
    @app.post(
        "/v1/manual/documents",
        response_model=ManualDraftResponse,
        responses=_AUTH_RESPONSES,
        dependencies=security_dependencies,
    )
    def upload(payload: ManualUploadPayload, request: Request) -> dict:
        actor = _authorized_actor(
            request,
            auth,
            Capability.MANUAL_EDIT,
            trusted_origins,
            legacy_actor=_deprecated_value(payload, "uploaded_by"),
        )
        draft = manual.upload(
            space=payload.space,
            path=payload.path,
            content=payload.content.encode("utf-8"),
            metadata=_model_dict(payload.metadata),
            uploaded_by=actor,
            original_filename=payload.original_filename,
        )
        return draft.to_dict()

    @app.post(
        "/v1/manual/documents/batch",
        response_model=ManualBatchResponse,
        responses=_AUTH_RESPONSES,
        dependencies=security_dependencies,
    )
    def upload_batch(payload: List[ManualUploadPayload], request: Request) -> dict:
        actor = _authorized_actor(
            request,
            auth,
            Capability.MANUAL_EDIT,
            trusted_origins,
            legacy_actor=next(
                (
                    _deprecated_value(item, "uploaded_by")
                    for item in payload
                    if _deprecated_value(item, "uploaded_by")
                ),
                None,
            ),
        )
        return manual.upload_batch(
            [
                {
                    "space": item.space,
                    "path": item.path,
                    "content": item.content.encode("utf-8"),
                    "metadata": _model_dict(item.metadata),
                    "original_filename": item.original_filename,
                }
                for item in payload
            ],
            uploaded_by=actor,
        )

    @app.post(
        "/v1/manual/documents/{manual_document_id}/{action}",
        response_model=ManualStateResponse | PublicationJobResponse,
        responses={
            **_AUTH_RESPONSES,
            **_CONFLICT_RESPONSE,
            202: {"model": PublicationJobResponse, "description": "候选发布任务已排队"},
        },
        dependencies=security_dependencies,
    )
    def act(
        manual_document_id: str,
        action: ManualAction,
        payload: ManualActionPayload,
        request: Request,
        response: Response,
    ) -> dict:
        action_name = action.value
        capability = {
            "submit": Capability.MANUAL_SUBMIT,
            "reject": Capability.MANUAL_REVIEW,
            "publish": Capability.MANUAL_PUBLISH,
            "withdraw": Capability.MANUAL_LIFECYCLE,
            "deprecate": Capability.MANUAL_LIFECYCLE,
            "archive": Capability.MANUAL_LIFECYCLE,
            "restore": Capability.MANUAL_LIFECYCLE,
        }[action_name]
        actor = _authorized_actor(
            request,
            auth,
            capability,
            trusted_origins,
            legacy_actor=_deprecated_value(payload, "actor"),
        )
        handlers = {
            "submit": manual.submit_for_review,
            "reject": manual.reject,
            "publish": manual.publish,
            "withdraw": manual.withdraw,
            "deprecate": manual.deprecate,
            "archive": manual.archive,
            "restore": manual.restore,
        }
        handler = handlers[action_name]
        kwargs: dict[str, Any] = {"actor": actor}
        if action_name != "submit":
            kwargs["note"] = payload.note
        if action_name == "publish":
            kwargs["authorization_decision"] = payload.authorization_decision
            kwargs["authorization_basis"] = payload.authorization_basis
        result = handler(manual_document_id, **kwargs)
        if hasattr(result, "to_dict"):
            if getattr(result, "job_id", None):
                response.status_code = 202
            return result.to_dict()
        if isinstance(result, dict):
            return result
        return {"manual_document_id": manual_document_id, "state": result}

    @app.get(
        "/v1/manual/documents/{manual_document_id}",
        response_model=ManualDetailResponse,
        responses=_AUTH_RESPONSES,
        dependencies=security_dependencies,
    )
    def detail(manual_document_id: str, request: Request) -> dict:
        _authorized_actor(
            request,
            auth,
            Capability.MANUAL_READ,
            (),
            legacy_actor="legacy-reader",
        )
        return manual.detail(manual_document_id)


def _mount_library(
    app: FastAPI,
    library: LibraryService,
    *,
    runtime: RuntimeRouter | None = None,
) -> None:
    @app.get("/v1/overview")
    def overview(language: str = Query(DEFAULT_OVERVIEW_LANGUAGE, min_length=1)) -> dict:
        """总览第一层：大类别。

        ``language`` 只决定折叠后的代表用哪个语言版本，不改变分组本身，
        因此各类别的条数与语言无关。
        """
        if runtime is None:
            return library.overview(language=language).to_dict()
        with runtime.lease() as bundle:
            return bundle.library.overview(language=language).to_dict()

    @app.get("/v1/overview/{category}")
    def overview_category(
        category: str,
        language: str = Query(DEFAULT_OVERVIEW_LANGUAGE, min_length=1),
        limit: int = Query(50, ge=1, le=MAX_CATEGORY_PAGE),
        offset: int = Query(0, ge=0),
    ) -> dict:
        """总览第二层：该类别下的具体文档。结构到此为止，没有第三层。"""
        if runtime is None:
            active = library
            return active.category(
                category, language=language, limit=limit, offset=offset
            ).to_dict()
        with runtime.lease() as bundle:
            return bundle.library.category(
                category, language=language, limit=limit, offset=offset
            ).to_dict()

    @app.get("/v1/documents/{document_id}")
    def document(document_id: str, body: bool = Query(True)) -> dict:
        if runtime is None:
            return library.document(document_id, include_body=body).to_dict()
        with runtime.lease() as bundle:
            return bundle.library.document(document_id, include_body=body).to_dict()

    @app.post(
        "/v1/documents/{document_id}/resolve-links",
        response_model=DocumentLinksResponse,
    )
    def resolve_document_links(
        document_id: str, payload: DocumentLinksPayload
    ) -> dict:
        if runtime is None:
            return library.resolve_links(document_id, payload.hrefs).to_dict()
        with runtime.lease() as bundle:
            return bundle.library.resolve_links(document_id, payload.hrefs).to_dict()

    @app.get("/v1/symbols/{symbol_id}")
    def symbol(symbol_id: str) -> dict:
        if runtime is None:
            return library.symbol(symbol_id).to_dict()
        with runtime.lease() as bundle:
            return bundle.library.symbol(symbol_id).to_dict()

    @app.get("/v1/symbols")
    def symbols(name: str = Query(..., min_length=1), limit: int = Query(50, ge=1, le=200)) -> dict:
        if runtime is None:
            items = library.symbols_by_name(name, limit=limit)
        else:
            with runtime.lease() as bundle:
                items = bundle.library.symbols_by_name(name, limit=limit)
        return {"name": name, "symbols": [dict(item) for item in items]}

    @app.post("/v1/resolve")
    def resolve(payload: ResolvePayload) -> dict:
        """SEA-013：粘贴原文档 URL 定位。

        未收录仍返回 200：“这个链接不在语料里”是一个**有效的答案**，不是错误。
        用 404 会让前端把它当成故障处理，而 SEA-013 要求明确提示未收录。
        """
        if runtime is None:
            return library.resolve_url(payload.url).to_dict()
        with runtime.lease() as bundle:
            return bundle.library.resolve_url(payload.url).to_dict()


def _mount_catalog(app: FastAPI, catalog: CatalogService) -> None:
    @app.get("/v1/catalog/sources")
    def sources() -> dict:
        return {"sources": catalog.sources()}

    @app.get("/v1/catalog/exclusions")
    def exclusions(status: Optional[str] = None) -> dict:
        return {"exclusions": catalog.exclusions(status=status)}

    @app.get("/v1/catalog/dedup-clusters")
    def dedup_clusters() -> dict:
        return {"clusters": catalog.dedup_clusters()}

    @app.get("/v1/catalog/releases")
    def releases() -> dict:
        return {"releases": catalog.releases(), "profiles": catalog.profiles()}

    @app.get("/v1/catalog/gaps")
    def gaps(status: Optional[str] = None) -> dict:
        return {"gaps": catalog.source_gaps(status=status)}

    @app.get("/v1/catalog/health")
    def health() -> dict:
        return catalog.corpus_health()


def _mount_admin(
    app: FastAPI,
    admin: AdminService,
    *,
    manual: ManualDocumentService | None,
    auth: AuthService | None,
    trusted_origins: Sequence[str],
    publication: Any | None,
    security_dependencies: Sequence[Any],
) -> None:
    @app.get(
        "/v1/admin/review-queue",
        response_model=ReviewQueueResponse,
        responses=_AUTH_RESPONSES,
        dependencies=security_dependencies,
    )
    def review_queue(
        request: Request,
        status: Optional[str] = None,
        limit: int = Query(100, ge=1, le=500),
    ) -> dict:
        _authorized_actor(
            request,
            auth,
            Capability.MANUAL_REVIEW,
            (),
            legacy_actor="legacy-reviewer",
        )
        documents = (
            manual.review_queue(status=status, limit=limit)
            if manual is not None
            else admin.review_queue(status=status, limit=limit)
        )
        return {"documents": documents}

    @app.post(
        "/v1/admin/documents/{document_id}/review",
        responses={**_AUTH_RESPONSES, **_CONFLICT_RESPONSE},
        dependencies=security_dependencies,
    )
    def review(document_id: str, payload: ReviewPayload, request: Request) -> dict:
        actor = _authorized_actor(
            request,
            auth,
            Capability.MANUAL_REVIEW,
            trusted_origins,
            legacy_actor=_deprecated_value(payload, "reviewer"),
        )
        admin.set_review_status(
            document_id=document_id,
            status=payload.status,
            reviewer=actor,
            note=payload.note,
        )
        return {"document_id": document_id, "review_status": payload.status}

    @app.post(
        "/v1/admin/documents/{document_id}/lifecycle",
        responses={**_AUTH_RESPONSES, **_CONFLICT_RESPONSE},
        dependencies=security_dependencies,
    )
    def lifecycle(document_id: str, payload: LifecyclePayload, request: Request) -> dict:
        actor = _authorized_actor(
            request,
            auth,
            Capability.MANUAL_LIFECYCLE,
            trusted_origins,
            legacy_actor=_deprecated_value(payload, "actor"),
        )
        admin.set_lifecycle_state(
            document_id=document_id,
            state=payload.state,
            actor=actor,
            reason=payload.reason,
        )
        return {"document_id": document_id, "lifecycle_state": payload.state}

    @app.get(
        "/v1/admin/audit/{object_id}",
        responses=_AUTH_RESPONSES,
        dependencies=security_dependencies,
    )
    def audit(object_id: str, request: Request) -> dict:
        _authorized_actor(
            request,
            auth,
            Capability.MANUAL_REVIEW,
            (),
            legacy_actor="legacy-reviewer",
        )
        return {"events": admin.audit_trail(object_id)}

    if publication is not None:
        @app.get(
            "/v1/admin/publish-jobs/{job_id}",
            response_model=PublicationJobResponse,
            responses={**_AUTH_RESPONSES, **_CONFLICT_RESPONSE},
            dependencies=security_dependencies,
        )
        def publish_job(job_id: str, request: Request) -> dict:
            _authorized_actor(
                request,
                auth,
                Capability.PUBLICATION_READ,
                (),
                legacy_actor="legacy-release-manager",
            )
            return publication.get_job(job_id).to_dict()

        @app.get(
            "/v1/admin/publish-jobs",
            response_model=PublicationJobsResponse,
            responses=_AUTH_RESPONSES,
            dependencies=security_dependencies,
        )
        def publish_jobs(
            request: Request,
            manual_document_id: Optional[str] = None,
            limit: int = Query(100, ge=1, le=500),
        ) -> dict:
            _authorized_actor(
                request,
                auth,
                Capability.PUBLICATION_READ,
                (),
                legacy_actor="legacy-release-manager",
            )
            return {
                "jobs": [
                    item.to_dict()
                    for item in publication.list_jobs(
                        manual_document_id=manual_document_id, limit=limit
                    )
                ]
            }

        @app.post(
            "/v1/admin/publish-jobs/{job_id}/retry",
            response_model=PublicationJobResponse,
            responses={**_AUTH_RESPONSES, **_CONFLICT_RESPONSE},
            dependencies=security_dependencies,
        )
        def retry_publish_job(job_id: str, request: Request) -> dict:
            actor = _authorized_actor(
                request,
                auth,
                Capability.PUBLICATION_RETRY,
                trusted_origins,
                legacy_actor="legacy-release-manager",
            )
            return publication.retry(job_id, requested_by=actor).to_dict()


def _mount_ai(
    app: FastAPI,
    ai_service: AIService,
    *,
    runtime: RuntimeRouter | None = None,
    auth: AuthService | None = None,
    trusted_origins: Sequence[str] = (),
    security_dependencies: Sequence[Any] = (),
) -> None:
    @app.post("/v1/ai/ask")
    def ask(payload: AskPayload, request: Request):
        """SSE 流式建议报告。

        正文逐段推送（``delta`` 事件），最后一个 ``response`` 事件才携带完整
        契约体：来源索引要等模型引用完才能确定，中途给出会包含尚未被引用的条目。

        流开始后才发生的故障无法再改 HTTP 状态码，因此以 ``error`` 事件下发，
        仍使用附录 G 的错误体，不伪装成正常报告。
        """
        rid = _request_id(request)
        ai_request = AIRequest(
            question=payload.question,
            session_id=payload.session_id,
            user_id=payload.user_id,
            user_material=payload.user_material,
            conversation_context=tuple(payload.conversation_context),
        )

        def _events():
            try:
                if runtime is None:
                    iterator = ai_service.stream(ai_request, request_id=rid)
                    for event in iterator:
                        if isinstance(event, AIResponse):
                            yield _sse("response", event.to_dict())
                        else:
                            yield _sse("delta", {"text": event})
                else:
                    # lease 覆盖整个 SSE 生命周期；一次回答的多轮 wiki_search
                    # 不会在中途跨越 release。
                    with runtime.lease() as bundle:
                        active_ai = bundle.ai or ai_service
                        for event in active_ai.stream(ai_request, request_id=rid):
                            if isinstance(event, AIResponse):
                                yield _sse("response", event.to_dict())
                            else:
                                yield _sse("delta", {"text": event})
            except AIServiceError as exc:
                yield _sse("error", exc.to_response(rid).to_dict())
            except Exception as exc:  # noqa: BLE001 - 不得以断流代替错误契约
                yield _sse("error", InternalError(str(exc)).to_response(rid).to_dict())

        return StreamingResponse(
            _events(),
            media_type="text/event-stream",
            headers={"cache-control": "no-store", "x-request-id": rid},
        )

    @app.post(
        "/v1/ai/drafts",
        responses=_AUTH_RESPONSES,
        dependencies=security_dependencies,
    )
    def save_draft(payload: SaveDraftPayload, request: Request) -> dict:
        actor = _authorized_actor(
            request,
            auth,
            Capability.AI_DRAFT_SAVE,
            trusted_origins,
            legacy_actor=_deprecated_value(payload, "saved_by") or "legacy-ai-user",
        )
        response = payload.response
        ai_response = AIResponse(
            contract_version=response["contract_version"],
            content=response["content"],
            request_id=response["request_id"],
            citations=_citations(response.get("citations") or []),
            notices=tuple(response.get("notices") or ()),
            diagnostics=response.get("diagnostics"),
        )
        if runtime is None:
            draft_id = ai_service.save_draft(
                AIRequest(question=payload.question),
                ai_response,
                saved_by=actor,
            )
        else:
            with runtime.lease() as bundle:
                draft_id = (bundle.ai or ai_service).save_draft(
                    AIRequest(question=payload.question),
                    ai_response,
                    saved_by=actor,
                )
        return {"draft_id": draft_id, "review_status": "unreviewed"}


def _citations(items: Sequence[dict]) -> tuple:
    from .ai_contracts import Citation

    return tuple(Citation(**item) for item in items)


def _sse(event: str, payload: dict) -> str:
    import json

    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _expressions(payloads: Sequence[FilterPayload]) -> tuple:
    try:
        return tuple(
            FilterExpression(
                field=item.field,
                operator=item.operator,
                values=tuple(item.values),
                lower=item.lower,
                upper=item.upper,
                include_unknown=item.include_unknown,
            )
            for item in payloads
        )
    except ValueError as exc:
        # 过滤表达式本身讲不通属于「请求了不存在的能力」，按 SEA-017 归入 422。
        raise UnsupportedSearchCapability(["filter:malformed"], str(exc)) from exc


def _request_id(request: Request) -> str:
    header = request.headers.get("x-request-id")
    if header:
        return header
    return hash_parts("request", str(id(request)), length=16)


def _model_dict(model: BaseModel) -> dict[str, Any]:
    dumper = getattr(model, "model_dump", None)
    return dumper(exclude_none=True) if dumper is not None else model.dict(exclude_none=True)


def _deprecated_value(model: BaseModel, name: str) -> Any:
    """读取兼容字段但不触发 Pydantic 的 deprecated 使用告警。"""
    return model.__dict__.get(name)


def _authorized_actor(
    request: Request,
    auth: AuthService | None,
    capability: Capability,
    trusted_origins: Sequence[str],
    *,
    legacy_actor: str | None,
) -> str:
    """生产环境只信任会话；auth=None 仅保留测试/离线兼容装配。"""
    if auth is None:
        if not legacy_actor:
            raise HTTPException(status_code=401, detail="authentication_required")
        return legacy_actor
    if trusted_origins:
        require_trusted_origin(request.method, request.headers.get("origin"), trusted_origins)
    cookie_name = getattr(request.app.state, "auth_cookie_name", "arkts_wiki_session")
    principal = auth.authenticate(request.cookies.get(cookie_name))
    return require_capability(principal, capability).actor


def _principal_response(principal: Principal) -> dict[str, Any]:
    return {
        "principal_id": principal.principal_id,
        "roles": sorted(role.value for role in principal.roles),
        "capabilities": sorted(capability.value for capability in principal.capabilities),
        "session_id": principal.session_id,
        "authenticated_at": principal.authenticated_at.isoformat(),
        "expires_at": principal.expires_at.isoformat(),
    }
