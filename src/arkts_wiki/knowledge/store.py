"""知识层存储接口与 SQLite 实现（ARCHITECTURE.md §6 L3、§8）。

上层只依赖 :class:`KnowledgeStore`，后端从 SQLite 换到 PostgreSQL 时不应改动
L2/L3/L5 的代码。因此接口只暴露"写入实体、应用增量、读取事实、计算摘要"，
不暴露 SQL、连接或游标。

一条必须显式处理的规则（ARCHITECTURE §4.2 规则 3）：
**入库层必须比对输入行数与落库行数**。若直接用 ``INSERT OR REPLACE``，
同一批次内标识碰撞的记录会相互覆盖且毫无声响——这正是重构前吞掉 874 组
重载签名的原因。这里把两种情况明确区分：

* **同一批次内**出现重复主键 = 标识生成有缺陷，计入 ``collisions`` 并上报指标；
* **跨批次**出现相同主键 = 增量重放，属于正常的幂等更新。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Sequence

from ..errors import ContractViolation
from ..identity import document_id
from ..logging_setup import StageLogger
from ..metrics import metrics

__all__ = [
    "KNOWLEDGE_SCHEMA_VERSION",
    "DIGEST_VERSION",
    "KnowledgeStore",
    "SqliteKnowledgeStore",
    "UpsertResult",
    "StoreReport",
]

KNOWLEDGE_SCHEMA_VERSION = "knowledge-1.1.0"
DIGEST_VERSION = "knowledge-digest-1.0.0"

# 检索索引删除的分批大小。取值远大于主键查询的批量：那里是索引查找，
# 这里每批要付一次全表扫描，批越大扫描次数越少。上限受 SQLite 变量数约束。
_INDEX_DELETE_BATCH = 5000

_SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")

# 与存储实现无关的知识内容摘要口径。
# 只覆盖"事实"，不含时间戳、路径与统计，使同一输入重复构建必得同值（DAT-011）。
_DIGEST_QUERIES: tuple[tuple[str, str], ...] = (
    ("documents", "SELECT document_id, normalized_hash, chunk_count FROM documents ORDER BY document_id"),
    ("chunks", "SELECT chunk_id, content_hash FROM chunks ORDER BY chunk_id"),
    ("symbols", "SELECT symbol_id, qualified_name, kind FROM symbols ORDER BY symbol_id"),
    ("relations", "SELECT relation_id, confidence FROM relations ORDER BY relation_id"),
    (
        "dedup",
        "SELECT cluster_id, primary_document_id, member_count FROM dedup_clusters ORDER BY cluster_id",
    ),
)

# 可由**单一提交**推导出的内容摘要，用于 I3（增量等价）。
#
# 与完整状态摘要的差别在于排除**历史派生物**：全量重建只看得到一个提交，
# 无从知道哪些文档曾经存在过、哪些是从别处重命名而来。把这些纳入比较
# 会让 I3 永远不可能成立，而它们的缺失并不说明增量有错。
#
#   * 墙碎文档（``lifecycle_state='tombstoned'``）——行保留只为让旧链接仍可解析（§4.7）；
#   * ``superseded_by`` 关系——来自重命名探测，本质上需要历史。
_CONTENT_DIGEST_QUERIES: tuple[tuple[str, str], ...] = (
    (
        "documents",
        "SELECT document_id, normalized_hash, chunk_count FROM documents "
        "WHERE lifecycle_state IS NOT 'tombstoned' ORDER BY document_id",
    ),
    ("chunks", "SELECT chunk_id, content_hash FROM chunks ORDER BY chunk_id"),
    ("symbols", "SELECT symbol_id, qualified_name, kind FROM symbols ORDER BY symbol_id"),
    (
        "relations",
        "SELECT relation_id, confidence FROM relations "
        "WHERE kind IS NOT 'superseded_by' ORDER BY relation_id",
    ),
    (
        "dedup",
        "SELECT cluster_id, primary_document_id, member_count FROM dedup_clusters ORDER BY cluster_id",
    ),
)


@dataclass(frozen=True, slots=True)
class UpsertResult:
    table: str
    input_count: int
    inserted: int
    updated: int
    collisions: int
    collision_ids: tuple[str, ...] = ()
    unknown_fields: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.collisions == 0

    def to_dict(self) -> dict:
        return {
            "table": self.table,
            "input_count": self.input_count,
            "inserted": self.inserted,
            "updated": self.updated,
            "collisions": self.collisions,
            "collision_ids": list(self.collision_ids[:20]),
            "unknown_fields": list(self.unknown_fields),
        }


@dataclass
class StoreReport:
    """一次写入会话的汇总，用于发布校验与问题定位。"""

    upserts: list[UpsertResult] = field(default_factory=list)

    def add(self, result: UpsertResult) -> UpsertResult:
        self.upserts.append(result)
        return result

    @property
    def total_collisions(self) -> int:
        return sum(item.collisions for item in self.upserts)

    def to_dict(self) -> dict:
        return {
            "total_collisions": self.total_collisions,
            "tables": [item.to_dict() for item in self.upserts],
        }


class KnowledgeStore(ABC):
    """知识层持久化接口。

    这里划的界是**机制与策略**：本接口负责"怎么存"（表、索引、事务），
    :class:`~arkts_wiki.knowledge.writer.DeltaWriter` 负责"存什么"（一个增量意味着
    哪些实体变化）。因此接口必须覆盖全部存储动作，包括检索索引维护与墓碑生效——
    把这些留给调用方写 SQL，等于把后端细节泄漏到 L3，换后端时就得重写写入逻辑。
    """

    @abstractmethod
    def upsert(self, table: str, records: Sequence[dict]) -> UpsertResult:
        """写入一批记录；同批次内主键重复计为碰撞而非静默覆盖。"""

    @abstractmethod
    def delete(self, table: str, key_values: Sequence[str]) -> int: ...

    @abstractmethod
    def count(self, table: str) -> int: ...

    @abstractmethod
    def fetch(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]: ...

    @abstractmethod
    def knowledge_digest(self) -> str:
        """与存储实现无关的内容摘要（完整状态，含历史派生物）。"""

    @abstractmethod
    def content_digest(self) -> str:
        """只覆盖可由单一提交推导的内容，用于增量与全量的等价比对。"""

    @abstractmethod
    def remove_file_artifacts(self, repo_path: str, file_paths: Sequence[str]) -> dict[str, int]:
        """清除指定文件派生的全部产物。"""

    # -- 事务 -----------------------------------------------------------

    @abstractmethod
    def commit(self) -> None: ...

    @abstractmethod
    def rollback(self) -> None: ...

    @abstractmethod
    def transaction(self) -> Any:
        """在整个多语句工作单元期间持有写锁，异常时整体回滚。"""
        ...

    # -- 检索索引 -------------------------------------------------------

    @abstractmethod
    def sync_chunk_index(self, chunks: Sequence[dict]) -> None:
        """让切片的检索索引与实体一致。"""

    @abstractmethod
    def sync_symbol_index(self, symbols: Sequence[dict]) -> None: ...

    # -- 去重 -----------------------------------------------------------

    @abstractmethod
    def upsert_dedup_members(self, members: Sequence[dict]) -> None: ...

    @abstractmethod
    def record_not_merged(self, items: Sequence[dict]) -> None: ...

    @abstractmethod
    def replace_dedup(
        self,
        clusters: Sequence[dict],
        members: Sequence[dict],
        not_merged: Sequence[dict],
    ) -> None:
        """整体替换去重结果。

        必须是替换而非追加：文档内容变化后旧簇可能不再成立，
        只追加会让已经不同的文档永远包在同一个簇里。
        """

    @abstractmethod
    def apply_document_derivations(self, rows: Sequence[dict]) -> None:
        """回写文档上的全局派生字段（所属簇、是否主本、译文关联）。"""

    # -- 生命周期 -------------------------------------------------------

    @abstractmethod
    def apply_tombstones(self, tombstones: Sequence[dict]) -> tuple[int, int]:
        """使墓碑生效，返回（立碑文档数，清除切片数）。"""

    @abstractmethod
    def is_delta_applied(self, delta_id: str) -> bool: ...

    @abstractmethod
    def mark_delta_applied(self, delta_id: str, applied_at: str) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    def __enter__(self) -> "KnowledgeStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class _Rows(list):
    """已在锁内取完的结果集。

    保留 ``fetchone``/``fetchall``/``rowcount`` 以兼容既有调用点，同时确保**不会**
    有惰性游标逃出锁外——游标绑定在连接上，在别的线程里继续取行等于绕过串行化。
    """

    __slots__ = ("rowcount",)

    def __init__(self, rows: Any, rowcount: int) -> None:
        super().__init__(rows)
        self.rowcount = rowcount

    def fetchall(self) -> list:
        return list(self)

    def fetchone(self):
        return self[0] if self else None


class _SerializedConnection:
    """把 sqlite3 连接的每次调用串行化。

    起因是同一类缺陷第二次出现：FastAPI 的同步端点跑在线程池里，每个请求线程
    不同，sqlite3 默认的同线程检查会让写入直接抛
    ``SQLite objects created in a thread can only be used in that same thread``。
    P4 已在检索后端踩过一次，这里是写入侧。CLI 与批量管线是单线程的，
    永远暴露不了这个问题，只有端到端请求才会。

    用代理而不是逐个方法加锁：本类有 50 多个方法会碰连接，漏掉任何一个都是
    间歇性崩溃。代理让"必须持锁"成为结构性事实而不是编码纪律。

    **保证的**：单条语句连同取行不会跨线程交错，连接对象不会被并发使用。
    **不保证的**：多语句逻辑操作的跨线程原子性。当前写入方要么是单线程批量
    管线，要么是主键互不相同的单行写入，因此够用；将来若出现并发的多语句事务，
    需要改成在整个操作上持锁。
    """

    __slots__ = ("_conn", "_lock", "_transaction_depth", "_rollback_only")

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._lock = threading.RLock()
        self._transaction_depth = 0
        self._rollback_only = False

    def execute(self, *args: Any, **kwargs: Any) -> _Rows:
        with self._lock:
            cursor = self._conn.execute(*args, **kwargs)
            return _Rows(cursor.fetchall(), cursor.rowcount)

    def executemany(self, *args: Any, **kwargs: Any) -> _Rows:
        with self._lock:
            cursor = self._conn.executemany(*args, **kwargs)
            return _Rows((), cursor.rowcount)

    def executescript(self, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            self._conn.executescript(*args, **kwargs)

    def commit(self) -> None:
        with self._lock:
            if self._transaction_depth == 0:
                self._conn.commit()

    def rollback(self) -> None:
        with self._lock:
            if self._transaction_depth:
                self._rollback_only = True
            else:
                self._conn.rollback()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """持锁覆盖整个事务，并允许旧代码中的 ``commit`` 安全嵌套。"""
        with self._lock:
            outermost = self._transaction_depth == 0
            if outermost and not self._conn.in_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
            if outermost:
                self._rollback_only = False
            self._transaction_depth += 1
            try:
                yield
            except Exception:
                self._rollback_only = True
                raise
            finally:
                self._transaction_depth -= 1
                if outermost:
                    try:
                        if self._rollback_only:
                            self._conn.rollback()
                        else:
                            self._conn.commit()
                    finally:
                        self._rollback_only = False

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class SqliteKnowledgeStore(KnowledgeStore):
    """M0 的 SQLite 实现（ADR-003）。"""

    def __init__(
        self, db_path: str, *, create: bool = True, read_only: bool = False
    ) -> None:
        self._path = os.path.abspath(db_path)
        exists = os.path.exists(self._path)
        if read_only:
            create = False
        if not exists and not create:
            raise FileNotFoundError(f"知识库不存在: {self._path}")
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        target = (
            f"file:{Path(self._path).as_posix()}?mode=ro"
            if read_only
            else self._path
        )
        self._conn = _SerializedConnection(
            sqlite3.connect(target, check_same_thread=False, uri=read_only)
        )
        self._log = StageLogger("knowledge.store")
        self._columns: dict[str, tuple[str, ...]] = {}
        self._primary_keys: dict[str, str] = {}
        if not exists:
            self._create_schema()
        self._verify_schema_version()

    # -- 模式 -----------------------------------------------------------

    def _create_schema(self) -> None:
        with open(_SCHEMA_PATH, encoding="utf-8") as handle:
            self._conn.executescript(handle.read())
        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?,?)",
            ("schema_version", KNOWLEDGE_SCHEMA_VERSION),
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?,?)",
            ("digest_version", DIGEST_VERSION),
        )
        self._conn.commit()
        self._log.info("knowledge_schema_created", schema_version=KNOWLEDGE_SCHEMA_VERSION)

    def _verify_schema_version(self) -> None:
        row = self._conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        found = row[0] if row else None
        if found != KNOWLEDGE_SCHEMA_VERSION:
            raise ContractViolation(
                f"知识库模式版本不匹配: 期望 {KNOWLEDGE_SCHEMA_VERSION}，实际 {found}"
            )

    def tables(self) -> list[str]:
        # LIKE 中的 `_` 是单字符通配符：不转义的 '%_fts%' 会把 ai_drafts（含 "afts"）也滤掉。
        rows = self._conn.execute(
            r"SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite\_%' ESCAPE '\' "
            r"AND name NOT LIKE '%\_fts%' ESCAPE '\' ORDER BY name"
        )
        return [row[0] for row in rows]

    def _table_info(self, table: str) -> tuple[tuple[str, ...], str]:
        if table in self._columns:
            return self._columns[table], self._primary_keys[table]
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        if not rows:
            raise ContractViolation(f"知识库中不存在表 {table}")
        columns = tuple(row[1] for row in rows)
        primaries = [row[1] for row in rows if row[5]]
        if len(primaries) != 1:
            raise ContractViolation(f"表 {table} 需要单列主键才能做碰撞检测，实际为 {primaries}")
        self._columns[table] = columns
        self._primary_keys[table] = primaries[0]
        return columns, primaries[0]

    # -- 写入 -----------------------------------------------------------

    def upsert(self, table: str, records: Sequence[dict]) -> UpsertResult:
        """写入一批记录。

        **只写记录里实际出现的列。** 记录未提及的列保持库中原值，不被置空。

        这一点必须严格：整行覆盖会让摄取侧无声地清掉它根本不产出的字段——
        管理员的审校状态、许可批准、人工编辑时间都存在同一张表里，
        每次重新摄取都会被抹平，而且不会有任何报错。
        字段归属应由"谁产出谁负责"决定，而不是由"谁最后写库"决定。

        实现上按"行是否已存在"分流，而不是用 ``INSERT ... ON CONFLICT DO UPDATE``：
        后者会先尝试插入，非空约束在冲突处理**之前**就生效，
        因此表达不了"只更新已有行的部分列"。分流后语义也更准确——
        新行缺必填列本就该报错，已有行则完全不必碰未提及的列。
        """
        columns, primary_key = self._table_info(table)
        column_set = set(columns)
        has_extra = "extra_json" in column_set

        seen: dict[str, int] = {}
        collisions: list[str] = []
        unknown: set[str] = set()
        prepared: list[tuple[str, tuple[str, ...], list[Any]]] = []

        for record in records:
            key = record.get(primary_key)
            if key is None:
                raise ContractViolation(f"表 {table} 的记录缺少主键 {primary_key}")
            if key in seen:
                # 同批次内重复主键说明标识生成有缺陷；继续写入只会相互覆盖
                collisions.append(str(key))
                continue
            seen[key] = 1

            extra: dict[str, Any] = {}
            for name, value in record.items():
                if name not in column_set:
                    if has_extra:
                        extra[name] = value
                    else:
                        unknown.add(name)

            present = [name for name in columns if name in record and name != "extra_json"]
            if extra:
                present.append("extra_json")
            values = [
                json.dumps(extra, ensure_ascii=False, sort_keys=True)
                if name == "extra_json"
                else _encode(record.get(name))
                for name in present
            ]
            prepared.append((str(key), tuple(present), values))

        existing = self._existing_keys(table, primary_key, list(seen))
        # 按"出现了哪些列"分组：同一批次内不同来源的记录可能覆盖不同字段集
        inserts: dict[tuple[str, ...], list[tuple]] = {}
        updates: dict[tuple[str, ...], list[tuple]] = {}
        for key, signature, values in prepared:
            if key in existing:
                assignable = [name for name in signature if name != primary_key]
                if not assignable:
                    continue  # 只带主键，无可更新内容
                ordered = [value for name, value in zip(signature, values) if name != primary_key]
                updates.setdefault(tuple(assignable), []).append(tuple([*ordered, key]))
            else:
                inserts.setdefault(signature, []).append(tuple(values))

        inserted = 0
        for signature, rows in inserts.items():
            placeholders = ",".join("?" * len(signature))
            self._conn.executemany(
                f"INSERT INTO {table} ({','.join(signature)}) VALUES ({placeholders})", rows
            )
            inserted += len(rows)

        updated = 0
        for signature, rows in updates.items():
            assignments = ",".join(f"{name}=?" for name in signature)
            self._conn.executemany(
                f"UPDATE {table} SET {assignments} WHERE {primary_key}=?", rows
            )
            updated += len(rows)

        result = UpsertResult(
            table=table,
            input_count=len(records),
            inserted=inserted,
            updated=updated,
            collisions=len(collisions),
            collision_ids=tuple(collisions[:20]),
            unknown_fields=tuple(sorted(unknown)),
        )
        if collisions:
            metrics.increment("knowledge.id_collisions", len(collisions), table=table)
            self._log.warning(
                "id_collisions",
                table=table,
                count=len(collisions),
                sample=collisions[:5],
            )
        if unknown:
            # 字段落不进任何列意味着契约与模式已经脱节，必须让人看见
            self._log.warning("unknown_fields", table=table, fields=sorted(unknown))
        metrics.increment("knowledge.rows_written", inserted + updated, table=table)
        return result

    def _existing_keys(self, table: str, primary_key: str, keys: list[str]) -> set[str]:
        found: set[str] = set()
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            placeholders = ",".join("?" * len(batch))
            rows = self._conn.execute(
                f"SELECT {primary_key} FROM {table} WHERE {primary_key} IN ({placeholders})", batch
            )
            found.update(row[0] for row in rows)
        return found

    def delete(self, table: str, key_values: Sequence[str]) -> int:
        _, primary_key = self._table_info(table)
        removed = 0
        for start in range(0, len(key_values), 500):
            batch = list(key_values[start : start + 500])
            placeholders = ",".join("?" * len(batch))
            cursor = self._conn.execute(
                f"DELETE FROM {table} WHERE {primary_key} IN ({placeholders})", batch
            )
            removed += cursor.rowcount
        return removed

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        """回滚未提交的改动。

        必须用连接自带的 rollback 而不是执行 ``ROLLBACK`` 语句：无活动事务时
        后者会抛 ``cannot rollback - no transaction is active``，
        在异常处理路径上把真正的失败原因顶掉。
        """
        self._conn.rollback()

    def transaction(self) -> Any:
        """返回持有连接级可重入写锁的事务上下文。"""
        return self._conn.transaction()

    # -- 检索索引 -------------------------------------------------------

    def sync_chunk_index(self, chunks: Sequence[dict]) -> None:
        if not chunks:
            return
        # 先删后插：FTS5 非外部内容表不跟随主表变化，只插不删会在重放时累积重复行
        self._delete_from_index("chunks_fts", "chunk_id", [item["chunk_id"] for item in chunks])
        self._conn.executemany(
            "INSERT INTO chunks_fts(chunk_id, embed_text) VALUES (?,?)",
            [
                (item["chunk_id"], _sanitize_text(item.get("embed_text") or item.get("text") or ""))
                for item in chunks
            ],
        )

    def sync_symbol_index(self, symbols: Sequence[dict]) -> None:
        if not symbols:
            return
        self._delete_from_index("symbols_fts", "symbol_id", [item["symbol_id"] for item in symbols])
        self._conn.executemany(
            "INSERT INTO symbols_fts(symbol_id, name, qualified_name, signature) VALUES (?,?,?,?)",
            [
                (
                    item["symbol_id"],
                    _sanitize_text(item.get("name") or ""),
                    _sanitize_text(item.get("qualified_name") or ""),
                    _sanitize_text(item.get("signature") or ""),
                )
                for item in symbols
            ],
        )

    def _delete_from_index(self, table: str, key_column: str, keys: Sequence[str]) -> None:
        """从检索索引中批量删除。

        必须分批用 ``IN``，不能逐行 ``executemany``：标识列在 FTS5 里是
        ``UNINDEXED``，等值查询只能全表扫描。逐行删除会退化为平方复杂度——
        在已填满的索引上重放一次全量增量需要数十亿次行访问，耗时以小时计。
        分批后扫描次数从行数量级降到批数量级。
        """
        for start in range(0, len(keys), _INDEX_DELETE_BATCH):
            batch = keys[start : start + _INDEX_DELETE_BATCH]
            placeholders = ",".join("?" * len(batch))
            self._conn.execute(
                f"DELETE FROM {table} WHERE {key_column} IN ({placeholders})", batch
            )

    # -- 去重 -----------------------------------------------------------

    def upsert_dedup_members(self, members: Sequence[dict]) -> None:
        if not members:
            return
        self._conn.executemany(
            "INSERT INTO dedup_members(cluster_id, document_id, is_primary, similarity) "
            "VALUES (?,?,?,?) ON CONFLICT(cluster_id, document_id) DO UPDATE SET "
            "is_primary=excluded.is_primary, similarity=excluded.similarity",
            [
                (
                    item["cluster_id"],
                    item["document_id"],
                    int(bool(item.get("is_primary"))),
                    item.get("similarity"),
                )
                for item in members
            ],
        )

    def record_not_merged(self, items: Sequence[dict]) -> None:
        if not items:
            return
        self._conn.executemany(
            "INSERT INTO dedup_not_merged(normalized_hash, document_id, reason) VALUES (?,?,?) "
            "ON CONFLICT(normalized_hash, document_id) DO UPDATE SET reason=excluded.reason",
            [(item["normalized_hash"], item["document_id"], item.get("reason")) for item in items],
        )

    def replace_dedup(
        self,
        clusters: Sequence[dict],
        members: Sequence[dict],
        not_merged: Sequence[dict],
    ) -> None:
        # 先清后写：文档内容一变，旧簇可能已不成立，追加会让它们永远粘在一起
        self._conn.execute("DELETE FROM dedup_members")
        self._conn.execute("DELETE FROM dedup_clusters")
        self._conn.execute("DELETE FROM dedup_not_merged")
        if clusters:
            self.upsert("dedup_clusters", list(clusters))
        self.upsert_dedup_members(members)
        self.record_not_merged(not_merged)

    def apply_document_derivations(self, rows: Sequence[dict]) -> None:
        if not rows:
            return
        self._conn.executemany(
            "UPDATE documents SET dedup_cluster_id=?, is_primary=?, translation_of=? "
            "WHERE document_id=?",
            [
                (
                    row.get("dedup_cluster_id"),
                    row.get("is_primary"),
                    row.get("translation_of"),
                    row["document_id"],
                )
                for row in rows
            ],
        )

    # -- 生命周期 -------------------------------------------------------

    def apply_tombstones(self, tombstones: Sequence[dict]) -> tuple[int, int]:
        if not tombstones:
            return 0, 0
        self.upsert("tombstones", tombstones)
        document_ids = [item["document_id"] for item in tombstones]
        removed = 0
        for start in range(0, len(document_ids), 500):
            batch = document_ids[start : start + 500]
            placeholders = ",".join("?" * len(batch))
            # 切片必须从检索索引与主表一并清除，否则已删除正文仍会被搜到
            self._conn.execute(
                f"DELETE FROM chunks_fts WHERE chunk_id IN "
                f"(SELECT chunk_id FROM chunks WHERE document_id IN ({placeholders}))",
                batch,
            )
            removed += self._conn.execute(
                f"DELETE FROM chunks WHERE document_id IN ({placeholders})", batch
            ).rowcount
            self._conn.execute(f"DELETE FROM sections WHERE document_id IN ({placeholders})", batch)
            # 文档行保留：旧 snapshot_url 必须仍可解析并提示已移除（ARCHITECTURE §4.7）
            self._conn.execute(
                f"UPDATE documents SET lifecycle_state='tombstoned', chunk_count=0 "
                f"WHERE document_id IN ({placeholders})",
                batch,
            )
        metrics.increment("knowledge.tombstones", len(document_ids))
        return len(document_ids), removed

    def remove_file_artifacts(self, repo_path: str, file_paths: Sequence[str]) -> dict[str, int]:
        """清除指定文件派生的全部产物。

        必须覆盖**切片与章节**，而不只是符号与关系：文件内容一变，
        ``content_hash`` 随之改变，``chunk_id`` 也就变了——新切片是新主键，
        覆盖写碰不到旧切片，旧的会永远留在库里并继续出现在检索结果中。

        墓碑只处理文档与切片；符号与关系不在其中，一个被删掉的声明文件
        会让它的符号永远留在库里，检索仍能命中一个已经不存在的 API。
        因此增量必须按"这个文件产出过什么"整体清理。
        """
        if not file_paths:
            return {"chunks": 0, "sections": 0, "symbols": 0, "relations": 0}
        removed = {"chunks": 0, "sections": 0, "symbols": 0, "relations": 0}
        document_ids = [document_id(repo_path, path) for path in file_paths]

        for start in range(0, len(document_ids), 500):
            batch = document_ids[start : start + 500]
            placeholders = ",".join("?" * len(batch))
            self._delete_from_index(
                "chunks_fts",
                "chunk_id",
                [
                    row[0]
                    for row in self._conn.execute(
                        f"SELECT chunk_id FROM chunks WHERE document_id IN ({placeholders})", batch
                    )
                ],
            )
            removed["chunks"] += self._conn.execute(
                f"DELETE FROM chunks WHERE document_id IN ({placeholders})", batch
            ).rowcount
            removed["sections"] += self._conn.execute(
                f"DELETE FROM sections WHERE document_id IN ({placeholders})", batch
            ).rowcount

        for start in range(0, len(file_paths), 500):
            paths = list(file_paths[start : start + 500])
            placeholders = ",".join("?" * len(paths))
            self._delete_from_index(
                "symbols_fts",
                "symbol_id",
                [
                    row[0]
                    for row in self._conn.execute(
                        f"SELECT symbol_id FROM symbols WHERE repo_path=? "
                        f"AND file_path IN ({placeholders})",
                        [repo_path, *paths],
                    )
                ],
            )
            removed["symbols"] += self._conn.execute(
                f"DELETE FROM symbols WHERE repo_path=? AND file_path IN ({placeholders})",
                [repo_path, *paths],
            ).rowcount

        endpoints = [f"file:{repo_path}#{path}" for path in file_paths]
        for start in range(0, len(endpoints), 500):
            batch = endpoints[start : start + 500]
            placeholders = ",".join("?" * len(batch))
            removed["relations"] += self._conn.execute(
                f"DELETE FROM relations WHERE source IN ({placeholders})", batch
            ).rowcount
        metrics.increment("knowledge.file_artifacts_removed", len(file_paths))
        return removed

    def is_delta_applied(self, delta_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM schema_meta WHERE key=?", (f"delta:{delta_id}",)
        ).fetchone()
        return bool(row)

    def mark_delta_applied(self, delta_id: str, applied_at: str) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?,?)",
            (f"delta:{delta_id}", applied_at),
        )

    # -- 读取 -----------------------------------------------------------

    def count(self, table: str) -> int:
        return self._conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def fetch(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        return self._conn.execute(sql, params).fetchall()

    def counts(self) -> dict[str, int]:
        return {table: self.count(table) for table in self.tables()}

    def check_integrity(self) -> dict[str, int]:
        """显式校验引用完整性。

        模式不开启外键强制（实体跨快照写入，强制会要求全局写入顺序），
        因此孤儿行必须在发布前主动查一遍，而不是等检索时才发现。
        """
        return {
            "orphan_chunks": self._conn.execute(
                "SELECT count(*) FROM chunks c LEFT JOIN documents d "
                "ON c.document_id = d.document_id WHERE d.document_id IS NULL"
            ).fetchone()[0],
            "orphan_sections": self._conn.execute(
                "SELECT count(*) FROM sections s LEFT JOIN documents d "
                "ON s.document_id = d.document_id WHERE d.document_id IS NULL"
            ).fetchone()[0],
            "orphan_dedup_members": self._conn.execute(
                "SELECT count(*) FROM dedup_members m LEFT JOIN dedup_clusters c "
                "ON m.cluster_id = c.cluster_id WHERE c.cluster_id IS NULL"
            ).fetchone()[0],
            "documents_missing_snapshot_url": self._conn.execute(
                "SELECT count(*) FROM documents WHERE snapshot_url IS NULL OR snapshot_url = ''"
            ).fetchone()[0],
            "chunks_missing_snapshot_url": self._conn.execute(
                "SELECT count(*) FROM chunks WHERE snapshot_url IS NULL OR snapshot_url = ''"
            ).fetchone()[0],
            "chunks_missing_chunking_profile": self._conn.execute(
                "SELECT count(*) FROM chunks c LEFT JOIN chunking_profiles p "
                "ON c.chunking_profile_version = p.profile_version "
                "WHERE c.chunking_profile_version IS NOT NULL AND p.profile_version IS NULL"
            ).fetchone()[0],
            "chunks_fts_mismatch": abs(
                self._conn.execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
                - self._conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
            ),
            "tombstoned_with_chunks": self._conn.execute(
                "SELECT count(*) FROM chunks c JOIN tombstones t ON c.document_id = t.document_id"
            ).fetchone()[0],
        }

    def knowledge_digest(self) -> str:
        return self._digest(_DIGEST_QUERIES)

    def content_digest(self) -> str:
        return self._digest(_CONTENT_DIGEST_QUERIES)

    def _digest(self, queries: tuple[tuple[str, str], ...]) -> str:
        digest = hashlib.sha256()
        digest.update(DIGEST_VERSION.encode())
        for label, sql in queries:
            digest.update(label.encode())
            for row in self._conn.execute(sql):
                digest.update(("\0".join("" if v is None else str(v) for v in row) + "\n").encode())
        return digest.hexdigest()

    def close(self) -> None:
        try:
            self._conn.commit()
        finally:
            self._conn.close()


def _encode(value: Any) -> Any:
    """把记录值转成 SQLite 可存的形态。

    列表与字典序列化为紧凑 JSON（键排序），保证同一输入得到同一文本，
    否则内容摘要会随字典迭代顺序漂移。
    """
    if value is None:
        return None
    if isinstance(value, bool):  # bool 是 int 的子类，必须先判定
        return int(value)
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, (int, float, bytes)):
        return value
    return _sanitize_text(json.dumps(value, ensure_ascii=False, sort_keys=True))


# 部分上游声明（如 SDK 的 UTF-16 Char 内建类型）含未配对代理项，
# 无法编码为 UTF-8，SQLite 的 TEXT 存不下。
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _sanitize_text(value: str) -> str:
    """把未配对代理项替换为 U+FFFD。

    这是**有损**变换，因此：

    * 只在存储边界做，不影响已经算好的标识与内容指纹（否则不同符号
      会因为都变成 U+FFFD 而碰撞，正是 DAT-023 要求避免的）；
    * 必须计数并上报，不得静默丢弃整条记录（DAT-010）。
    """
    if not _SURROGATE_RE.search(value):
        return value
    metrics.increment("knowledge.sanitized_fields")
    return _SURROGATE_RE.sub("\ufffd", value)
