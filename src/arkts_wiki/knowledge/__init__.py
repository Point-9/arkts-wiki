"""L3 知识层：实体持久化、去重、生命周期与关系对账。"""

from .assembler import AssemblyReport, DeltaAssembler
from .delta import AffectedScope, KnowledgeDelta, Tombstone
from .reconcile import ReconcileReport, reconcile_store
from .relations import ResolutionReport, SymbolIndex, resolve_symbol_candidates
from .store import KnowledgeStore, SqliteKnowledgeStore, StoreReport, UpsertResult
from .writer import ApplyResult, DeltaWriter

__all__ = [
    "AffectedScope",
    "ApplyResult",
    "AssemblyReport",
    "DeltaAssembler",
    "DeltaWriter",
    "KnowledgeDelta",
    "KnowledgeStore",
    "ReconcileReport",
    "ResolutionReport",
    "SqliteKnowledgeStore",
    "StoreReport",
    "SymbolIndex",
    "Tombstone",
    "UpsertResult",
    "reconcile_store",
    "resolve_symbol_candidates",
]
