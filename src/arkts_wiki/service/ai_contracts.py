"""AI 助手的最小响应外壳与服务错误（SRS 附录 G）。

附录 G 只冻结**便于流式传输、引用展示和故障处理**的最小外壳，不冻结模型的
内部工作流、响应状态机或建议报告模板。因此本模块刻意很薄：只有 ``content``、
``request_id`` 与实际引用 Wiki 时的 ``citations[]`` 是必填，其余按需出现，
**不生成空字段占位**——空占位会诱使前端按固定模板渲染，而 AIA-003 要求报告
结构随任务自适应。

一条硬边界：服务故障不得伪装成建议报告。模型不可用时返回 ``AIErrorResponse``
而不是一份"很抱歉"的正文，否则用户和监控都无法区分"AI 认为无解"与"AI 没跑起来"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

__all__ = [
    "AI_CONTRACT_VERSION",
    "AI_ERROR_CONTRACT_VERSION",
    "ERROR_CODES",
    "Citation",
    "AIResponse",
    "AIErrorResponse",
    "AIServiceError",
    "AuthenticationFailed",
    "AuthorizationDenied",
    "QuotaExceeded",
    "PolicyBlocked",
    "ModelTimeout",
    "ModelUnavailable",
    "InternalError",
]

AI_CONTRACT_VERSION = "ai-response-contract-1.0.0"
AI_ERROR_CONTRACT_VERSION = "ai-error-contract-1.0.0"

# 附录 G 冻结表：错误码 -> (http_status, retryable 基线)。
# `http_status` MUST 等于本表取值，不得按调用方或实现变化——否则前端只能靠
# 猜测状态码分支，而"同一故障在不同入口有不同状态码"正是契约存在的意义。
ERROR_CODES: Mapping[str, tuple[int, bool]] = {
    "authentication_failed": (401, False),
    "authorization_denied": (403, False),
    "quota_exceeded": (429, False),
    "policy_blocked": (403, False),
    "timeout": (504, True),
    "model_unavailable": (503, True),
    "internal_error": (500, True),
}


@dataclass(frozen=True, slots=True)
class Citation:
    """一条来源索引（AIA-018）。

    ``index`` 是正文中可点击编号的取值，必须与 ``content`` 里的 ``[n]`` 对应。
    索引**只能由实际检索命中生成**：模型给出的编号若无对应命中，属于伪造来源
    （§11.2 门槛为 0），必须在装配阶段剔除而不是原样透出。
    """

    index: int
    title: str
    snapshot_url: str
    result_kind: str
    document_id: str | None = None
    revision_id: str | None = None
    chunk_id: str | None = None
    symbol_id: str | None = None
    section_path: str | None = None
    locator: str | None = None
    applicable_version: str | None = None
    upstream_url: str | None = None
    source_commit: str | None = None
    manual_revision: str | None = None
    authority_level: str | None = None
    lifecycle_state: str | None = None

    def __post_init__(self) -> None:
        if self.index < 1:
            raise ValueError("来源索引编号从 1 开始")
        if not self.title:
            raise ValueError("来源索引必须有标题（AIA-018）")
        if not self.snapshot_url:
            raise ValueError("来源索引必须有内部 snapshot_url（AIA-018）")
        if self.result_kind == "chunk" and not self.chunk_id:
            raise ValueError("切片来源必须携带 chunk_id")
        if self.result_kind == "symbol" and not self.symbol_id:
            raise ValueError("符号来源必须携带 symbol_id")

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in _asdict(self).items() if value is not None}


@dataclass(frozen=True, slots=True)
class AIResponse:
    contract_version: str
    content: str
    request_id: str
    citations: tuple[Citation, ...] = ()
    follow_up_questions: tuple[str, ...] = ()
    notices: tuple[str, ...] = ()
    diagnostics: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.contract_version != AI_CONTRACT_VERSION:
            raise ValueError(
                f"契约版本必须是 {AI_CONTRACT_VERSION}，收到 {self.contract_version!r}"
            )
        if not self.content:
            raise ValueError("content 必填：服务故障应使用 AIErrorResponse 而非空正文")
        if not self.request_id:
            raise ValueError("request_id 必填，用于流式事件、日志与故障关联")
        expected = list(range(1, len(self.citations) + 1))
        if [item.index for item in self.citations] != expected:
            raise ValueError(
                "来源索引编号必须从 1 连续编号，否则正文里的 [n] 无法稳定关联"
            )

    def to_dict(self) -> dict[str, Any]:
        """按附录 G 序列化：**按需字段为空时整体省略**，不产生空占位。"""
        payload: dict[str, Any] = {
            "contract_version": self.contract_version,
            "content": self.content,
            "request_id": self.request_id,
        }
        if self.citations:
            payload["citations"] = [item.to_dict() for item in self.citations]
        if self.follow_up_questions:
            payload["follow_up_questions"] = list(self.follow_up_questions)
        if self.notices:
            payload["notices"] = list(self.notices)
        if self.diagnostics is not None:
            payload["diagnostics"] = dict(self.diagnostics)
        return payload


@dataclass(frozen=True, slots=True)
class AIErrorResponse:
    contract_version: str
    error_code: str
    http_status: int
    message: str
    retryable: bool
    request_id: str
    retry_after: str | int | None = None

    def __post_init__(self) -> None:
        if self.contract_version != AI_ERROR_CONTRACT_VERSION:
            raise ValueError(
                f"契约版本必须是 {AI_ERROR_CONTRACT_VERSION}，收到 {self.contract_version!r}"
            )
        if self.error_code not in ERROR_CODES:
            raise ValueError(
                f"未冻结的错误码 {self.error_code!r}；附录 G 限定为 {sorted(ERROR_CODES)}"
            )
        status, _ = ERROR_CODES[self.error_code]
        if self.http_status != status:
            raise ValueError(
                f"{self.error_code} 的 http_status 必须是 {status}，收到 {self.http_status}"
            )
        if not self.retryable and self.retry_after is not None:
            raise ValueError("不可重试的错误不得给出 retry_after")
        if self.error_code == "quota_exceeded" and self.retryable and self.retry_after is None:
            raise ValueError("配额硬限声明可重试时必须给出恢复时间或条件（附录 G）")
        if not self.request_id:
            raise ValueError("request_id 必填")

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "error_code": self.error_code,
            "http_status": self.http_status,
            "message": self.message,
            "retryable": self.retryable,
            "retry_after": self.retry_after,
            "request_id": self.request_id,
        }


class AIServiceError(Exception):
    """可直接转成附录 G ``ErrorResponse`` 的服务故障。

    子类只声明错误码，状态码与可重试基线一律从冻结表取，
    避免同一错误在不同抛出点被写成不同状态码。
    """

    error_code = "internal_error"

    def __init__(self, message: str, *, retry_after: str | int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return ERROR_CODES[self.error_code][1]

    def to_response(self, request_id: str) -> AIErrorResponse:
        status, retryable = ERROR_CODES[self.error_code]
        return AIErrorResponse(
            contract_version=AI_ERROR_CONTRACT_VERSION,
            error_code=self.error_code,
            http_status=status,
            message=self.message,
            retryable=retryable,
            retry_after=self.retry_after if retryable else None,
            request_id=request_id,
        )


class AuthenticationFailed(AIServiceError):
    error_code = "authentication_failed"


class AuthorizationDenied(AIServiceError):
    error_code = "authorization_denied"


class QuotaExceeded(AIServiceError):
    error_code = "quota_exceeded"

    @property
    def retryable(self) -> bool:
        # 附录 G：有确定恢复窗口时才可重试，否则明确不可重试。
        return self.retry_after is not None

    def to_response(self, request_id: str) -> AIErrorResponse:
        retryable = self.retry_after is not None
        return AIErrorResponse(
            contract_version=AI_ERROR_CONTRACT_VERSION,
            error_code=self.error_code,
            http_status=ERROR_CODES[self.error_code][0],
            message=self.message,
            retryable=retryable,
            retry_after=self.retry_after if retryable else None,
            request_id=request_id,
        )


class PolicyBlocked(AIServiceError):
    error_code = "policy_blocked"


class ModelTimeout(AIServiceError):
    error_code = "timeout"


class ModelUnavailable(AIServiceError):
    error_code = "model_unavailable"


class InternalError(AIServiceError):
    error_code = "internal_error"


def _asdict(item: Citation) -> dict[str, Any]:
    return {name: getattr(item, name) for name in item.__slots__}
