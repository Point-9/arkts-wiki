"""L5 服务层：检索、管理与 AI 编排。"""

from __future__ import annotations

from .admin import ADMIN_SERVICE_VERSION, AdminService, LicensePolicy
from .contracts import (
    CONTRACT_VERSION,
    ENTRY_AI_TOOL,
    ENTRY_DOCUMENT,
    ENTRY_POINTS,
    ENTRY_REFERENCE,
    ENTRY_SCENARIO,
    Locator,
    SearchHit,
    SearchResponse,
    Timestamps,
)
from .search import SearchService

__all__ = [
    "ADMIN_SERVICE_VERSION",
    "AdminService",
    "CONTRACT_VERSION",
    "ENTRY_AI_TOOL",
    "ENTRY_DOCUMENT",
    "ENTRY_POINTS",
    "ENTRY_REFERENCE",
    "ENTRY_SCENARIO",
    "LicensePolicy",
    "Locator",
    "SearchHit",
    "SearchResponse",
    "SearchService",
    "Timestamps",
]
