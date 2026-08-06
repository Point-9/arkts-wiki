"""检索后端实现。"""

from __future__ import annotations

from .base import (
    BACKEND_CONTRACT_VERSION,
    RECALL_KEYWORD,
    RECALL_SYMBOL,
    RECALL_VECTOR,
    Candidate,
    SearchBackend,
    SearchFilters,
)
from .sqlite import SqliteSearchBackend

__all__ = [
    "BACKEND_CONTRACT_VERSION",
    "RECALL_KEYWORD",
    "RECALL_SYMBOL",
    "RECALL_VECTOR",
    "Candidate",
    "SearchBackend",
    "SearchFilters",
    "SqliteSearchBackend",
]
