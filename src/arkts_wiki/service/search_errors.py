"""检索错误契约 `search-error-contract-1.0.0`（SEA-017 / 附录 F）。

只有**无法安全降级**的不支持能力才走这里：HTTP 422 +
``error_code=unsupported_search_capability``。可安全降级的情况必须返回成功响应
并携带 ``degradation_notices[]``，二者不得同时出现。

错误体是契约的一部分，不是 HTTP 层的实现细节：把它定义在传输层会让 CLI、
评测回放与 AIService 各自编造一套错误形状。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Sequence

__all__ = [
    "SEARCH_ERROR_CONTRACT_VERSION",
    "ERROR_UNSUPPORTED_CAPABILITY",
    "SearchErrorResponse",
    "UnsupportedSearchCapability",
]

SEARCH_ERROR_CONTRACT_VERSION = "search-error-contract-1.0.0"

ERROR_UNSUPPORTED_CAPABILITY = "unsupported_search_capability"


@dataclass(frozen=True, slots=True)
class SearchErrorResponse:
    error_code: str
    message: str
    unsupported_capabilities: tuple[str, ...]
    request_id: str
    http_status: int = 422
    contract_version: str = SEARCH_ERROR_CONTRACT_VERSION

    def __post_init__(self) -> None:
        if not self.message:
            raise ValueError("错误体必须给出非空 message")
        if not self.unsupported_capabilities:
            raise ValueError(
                "unsupported_capabilities[] 至少一项：不指名是哪项能力不被支持，"
                "调用方只能靠猜（附录 F minItems=1）"
            )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class UnsupportedSearchCapability(Exception):
    """请求了当前发布未声明的检索能力。"""

    def __init__(
        self,
        capabilities: Sequence[str],
        message: str,
        *,
        request_id: str = "",
    ) -> None:
        super().__init__(message)
        self.capabilities = tuple(capabilities)
        self.message = message
        self.request_id = request_id

    def to_response(self, request_id: str | None = None) -> SearchErrorResponse:
        return SearchErrorResponse(
            error_code=ERROR_UNSUPPORTED_CAPABILITY,
            message=self.message,
            unsupported_capabilities=self.capabilities,
            request_id=request_id or self.request_id,
        )
