"""FastAPI 薄封装（ADR-004）。

**薄**是硬性要求：本模块只做传输、序列化与错误码映射，不含任何检索规则。
阈值、排序、去重折叠、能力校验全部发生在 :class:`SearchService`；
一旦规则渗进 HTTP 层，CLI 与评测回放走的就不再是同一条执行路径，
而 SEA-014 的「同一契约」也就只在 HTTP 上成立。

本模块**故意不写** ``from __future__ import annotations``：FastAPI 依赖运行时
可解析的类型注解，延迟注解会让请求体模型被误判为查询参数。
"""

from typing import Any, Dict, List, Optional, Sequence

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..errors import ConfigurationError
from ..identity import hash_parts
from ..index.backends.base import FilterExpression
from .admin import AdminService
from .ai import AIRequest, AIService
from .ai_contracts import AIResponse, AIServiceError, InternalError
from .catalog import CatalogService
from .contracts import CALLER_DOCUMENT_SEARCH, CALLERS
from .library import LibraryService
from .manual import ManualDocumentRejected, ManualDocumentService
from .search import SearchRequest, SearchService
from .search_errors import UnsupportedSearchCapability

__all__ = [
    "create_app",
    "FilterPayload",
    "SearchPayload",
    "AskPayload",
    "SaveDraftPayload",
    "ResolvePayload",
    "ReviewPayload",
    "LifecyclePayload",
    "ManualUploadPayload",
    "ManualActionPayload",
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
    saved_by: Optional[str] = None


class ResolvePayload(BaseModel):
    url: str


class ReviewPayload(BaseModel):
    status: str
    reviewer: str
    note: str = ""


class LifecyclePayload(BaseModel):
    state: str
    actor: str
    reason: str = ""


class ManualUploadPayload(BaseModel):
    space: str
    path: str
    content: str
    metadata: Dict[str, Any]
    uploaded_by: str
    original_filename: Optional[str] = None


class ManualActionPayload(BaseModel):
    actor: str
    note: str = ""


def create_app(
    service: SearchService,
    ai_service: AIService | None = None,
    *,
    library: LibraryService | None = None,
    catalog: CatalogService | None = None,
    admin: AdminService | None = None,
    manual: ManualDocumentService | None = None,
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
        return JSONResponse(status_code=status, content={"error": message})

    @app.exception_handler(ManualDocumentRejected)
    async def _manual_rejected(request: Request, exc: ManualDocumentRejected):
        # MAN-011：拒绝必须说明是哪一环、为什么。422 而非 400：
        # 请求格式本身是对的，是内容或元数据未通过发布前校验。
        return JSONResponse(status_code=422, content=exc.to_dict())

    @app.get("/v1/capabilities")
    def capabilities() -> dict:
        return service.capabilities.to_dict()

    @app.post("/v1/search")
    def search(payload: SearchPayload, request: Request) -> dict:
        if payload.caller not in CALLERS:
            raise UnsupportedSearchCapability(
                [f"caller:{payload.caller}"],
                f"未知调用方 {payload.caller!r}；可选 {list(CALLERS)}",
            )
        channels = tuple(payload.channels or service.capabilities.supported_channels[:1])
        response = service.search(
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

    if ai_service is not None:
        _mount_ai(app, ai_service)
    if library is not None:
        _mount_library(app, library)
    if catalog is not None:
        _mount_catalog(app, catalog)
    if admin is not None:
        _mount_admin(app, admin)
    if manual is not None:
        _mount_manual(app, manual)

    return app


def _mount_manual(app: FastAPI, manual: ManualDocumentService) -> None:
    @app.post("/v1/manual/documents")
    def upload(payload: ManualUploadPayload) -> dict:
        draft = manual.upload(
            space=payload.space,
            path=payload.path,
            content=payload.content.encode("utf-8"),
            metadata=payload.metadata,
            uploaded_by=payload.uploaded_by,
            original_filename=payload.original_filename,
        )
        return draft.to_dict()

    @app.post("/v1/manual/documents/{manual_document_id}/{action}")
    def act(manual_document_id: str, action: str, payload: ManualActionPayload) -> dict:
        handlers = {
            "submit": manual.submit_for_review,
            "reject": manual.reject,
            "publish": manual.publish,
            "withdraw": manual.withdraw,
            "deprecate": manual.deprecate,
            "archive": manual.archive,
            "restore": manual.restore,
        }
        handler = handlers.get(action)
        if handler is None:
            raise HTTPException(
                status_code=404, detail=f"未知操作 {action}；可选 {sorted(handlers)}"
            )
        kwargs = {"actor": payload.actor}
        if action != "submit":
            kwargs["note"] = payload.note
        return {"manual_document_id": manual_document_id, "state": handler(manual_document_id, **kwargs)}

    @app.get("/v1/manual/documents/{manual_document_id}")
    def detail(manual_document_id: str) -> dict:
        return {
            "manual_document_id": manual_document_id,
            "state": manual.state(manual_document_id),
            "searchable": manual.is_searchable(manual_document_id),
            "history": manual.history(manual_document_id),
        }


def _mount_library(app: FastAPI, library: LibraryService) -> None:
    @app.get("/v1/documents/{document_id}")
    def document(document_id: str, body: bool = Query(True)) -> dict:
        return library.document(document_id, include_body=body).to_dict()

    @app.get("/v1/symbols/{symbol_id}")
    def symbol(symbol_id: str) -> dict:
        return library.symbol(symbol_id).to_dict()

    @app.get("/v1/symbols")
    def symbols(name: str = Query(..., min_length=1), limit: int = Query(50, ge=1, le=200)) -> dict:
        return {"name": name, "symbols": [dict(item) for item in library.symbols_by_name(name, limit=limit)]}

    @app.post("/v1/resolve")
    def resolve(payload: ResolvePayload) -> dict:
        """SEA-013：粘贴原文档 URL 定位。

        未收录仍返回 200：“这个链接不在语料里”是一个**有效的答案**，不是错误。
        用 404 会让前端把它当成故障处理，而 SEA-013 要求明确提示未收录。
        """
        return library.resolve_url(payload.url).to_dict()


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


def _mount_admin(app: FastAPI, admin: AdminService) -> None:
    @app.get("/v1/admin/review-queue")
    def review_queue(status: Optional[str] = None, limit: int = Query(100, ge=1, le=500)) -> dict:
        return {"documents": admin.review_queue(status=status, limit=limit)}

    @app.post("/v1/admin/documents/{document_id}/review")
    def review(document_id: str, payload: ReviewPayload) -> dict:
        admin.set_review_status(
            document_id=document_id,
            status=payload.status,
            reviewer=payload.reviewer,
            note=payload.note,
        )
        return {"document_id": document_id, "review_status": payload.status}

    @app.post("/v1/admin/documents/{document_id}/lifecycle")
    def lifecycle(document_id: str, payload: LifecyclePayload) -> dict:
        admin.set_lifecycle_state(
            document_id=document_id,
            state=payload.state,
            actor=payload.actor,
            reason=payload.reason,
        )
        return {"document_id": document_id, "lifecycle_state": payload.state}

    @app.get("/v1/admin/audit/{object_id}")
    def audit(object_id: str) -> dict:
        return {"events": admin.audit_trail(object_id)}


def _mount_ai(app: FastAPI, ai_service: AIService) -> None:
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
                for event in ai_service.stream(ai_request, request_id=rid):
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

    @app.post("/v1/ai/drafts")
    def save_draft(payload: SaveDraftPayload) -> dict:
        response = payload.response
        draft_id = ai_service.save_draft(
            AIRequest(question=payload.question),
            AIResponse(
                contract_version=response["contract_version"],
                content=response["content"],
                request_id=response["request_id"],
                citations=_citations(response.get("citations") or []),
                notices=tuple(response.get("notices") or ()),
                diagnostics=response.get("diagnostics"),
            ),
            saved_by=payload.saved_by,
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
