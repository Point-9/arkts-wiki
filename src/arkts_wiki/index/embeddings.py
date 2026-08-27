"""语义通道的嵌入器（DEC-005）。

**为什么是接口而不是直接调用某个库**：DEC-005 长期悬置，嵌入模型必然会换。
换模型意味着全部向量失效，因此模型标识与维度必须随发布一起冻结——
:meth:`Embedder.profile` 就是这份冻结记录，检索期用它校验向量资产是否与当前模型匹配。

索引期与查询期 MUST 使用同一模型：向量空间不同的两个模型算出来的余弦相似度
仍然是个 0—1 之间的数，看起来完全正常，但排序毫无意义。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import tempfile
import time
from abc import ABC, abstractmethod
from typing import Any, BinaryIO, Iterable, Sequence

from ..errors import ConfigurationError

__all__ = ["Embedder", "FastEmbedEmbedder", "VectorCache", "load_embedder"]

# 一次性把整批文本送进 ONNX 推理；批过小浪费启动开销，过大占内存。
_EMBED_BATCH = 256


class _FingerprintLock:
    """同一嵌入档案目录的跨进程排他锁。

    锁文件长期存在，真正的所有权由操作系统文件锁持有。进程崩溃时内核会自动
    释放锁，不需要为可能运行数分钟的嵌入猜测 stale timeout。Windows 的
    ``msvcrt.locking`` 必须锁定一个实际字节，因此首次打开时写入占位字节。
    """

    _POLL_SECONDS = 0.05

    def __init__(self, directory: str) -> None:
        self._directory = directory
        self._path = os.path.join(directory, ".cache.lock")
        self._handle: BinaryIO | None = None

    def __enter__(self) -> "_FingerprintLock":
        os.makedirs(self._directory, exist_ok=True)
        handle = open(self._path, "a+b", buffering=0)
        self._handle = handle
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            os.fsync(handle.fileno())
        handle.seek(0)

        try:
            if os.name == "nt":
                import msvcrt

                while True:
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                            raise
                        time.sleep(self._POLL_SECONDS)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except BaseException:
            self._handle = None
            handle.close()
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


class Embedder(ABC):
    """把文本映射为**已 L2 归一化**的稠密向量。

    归一化在这里而不是在检索端做：只要有一处忘了归一，点积就不再是余弦相似度，
    而分数依然落在合理区间，谁也看不出来。
    """

    model_id: str = "abstract"
    dimension: int = 0

    @abstractmethod
    def embed(self, texts: Sequence[str]) -> Any:
        """返回形如 ``(len(texts), dimension)`` 的 float32 数组。"""

    def input_key(self, text: str) -> str:
        """本嵌入器**实际消费**的文本。

        向量缓存按它做键：若按完整原文做键，一篇文档尾部改动会让头部未变的
        切片也变成缓存未命中，而它们重算出来的向量与原来逐位相同。
        """
        return text

    def profile(self) -> dict[str, Any]:
        return {
            "embedding_model": self.model_id,
            "dimension": self.dimension,
            "normalization": "l2",
        }


class FastEmbedEmbedder(Embedder):
    """ONNX 推理的轻量嵌入器，无需 GPU 与 PyTorch。"""

    def __init__(
        self,
        model_id: str = "BAAI/bge-small-zh-v1.5",
        *,
        batch_size: int = 64,
        threads: int | None = None,
        input_chars: int = 512,
    ) -> None:
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:  # pragma: no cover - 依赖缺失时的显式提示
            raise ConfigurationError(
                "语义通道需要 fastembed：pip install \"arkts-wiki[semantic]\""
            ) from exc
        self.model_id = model_id
        self._batch_size = batch_size
        # 输入长度预算是**会改变向量的参数**，因此写进档案并参与发布号推导。
        # 实测：不截断时 16 线程 17.7 docs/s（16 万切片约 155 分钟），
        # 截到 512 字符后 47.5 docs/s（约 58 分钟）。
        # 切片的 embed_text 以标题与标题路径开头，主题信号集中在头部；
        # 全文信号仍由关键词通道覆盖。模型本身的上限也只有 512 token。
        self._input_chars = input_chars
        self._threads = threads or os.cpu_count() or 1
        self._model = TextEmbedding(model_name=model_id, threads=self._threads)
        self.dimension = int(self._model.embedding_size)

    def profile(self) -> dict[str, Any]:
        return {
            "embedding_model": self.model_id,
            "dimension": self.dimension,
            "normalization": "l2",
            "input_chars": self._input_chars,
        }

    def input_key(self, text: str) -> str:
        return text[: self._input_chars]

    def embed(self, texts: Sequence[str]) -> Any:
        import numpy as np

        if not texts:
            return np.zeros((0, self.dimension), dtype="float32")
        clipped = [text[: self._input_chars] for text in texts]
        vectors = np.asarray(
            list(self._model.embed(clipped, batch_size=self._batch_size)),
            dtype="float32",
        )
        return _l2_normalize(vectors)


def _l2_normalize(vectors: Any) -> Any:
    import numpy as np

    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    # 零向量（空文本）会让除法产生 nan，而 nan 在排序里既不大于也不小于任何值，
    # 结果就是这条候选的位置由排序算法的实现细节决定。
    norms[norms == 0] = 1.0
    return (vectors / norms).astype("float32")


def load_embedder(profile: dict[str, Any] | None) -> Embedder | None:
    """按发布清单里的嵌入档案还原嵌入器；未启用时返回 ``None``。"""
    if not profile or not profile.get("embedding_model"):
        return None
    embedder = FastEmbedEmbedder(
        str(profile["embedding_model"]),
        input_chars=int(profile.get("input_chars", 512)),
    )
    expected = profile.get("dimension")
    if expected is not None and int(expected) != embedder.dimension:
        raise ConfigurationError(
            f"嵌入模型维度与发布记录不符：清单 {expected}，实际 {embedder.dimension}。"
            "向量资产必须与生成它的模型一起使用，否则相似度仍会给出看似正常的数值"
        )
    return embedder


def iter_batches(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


class VectorCache:
    """按内容寻址的向量缓存，让重建只嵌入真正变化的切片。

    **复用为什么是安全的**：实测同一段文本在不同批次、不同批内位置上的输出
    逐位相同（``max|diff| = 0.0``），因此命中缓存得到的向量与重算完全一致，
    发布资产不因是否命中缓存而改变。这一点是前提而不是假设——若嵌入依赖批次
    组成，缓存就会让两次构建产出不同的 ``vectors.npy``，破坏发布可重现性。

    **键必须是文本而不是 chunk_id**：``chunk_id`` 只覆盖切片自身的正文，
    而送进模型的 ``embed_text`` 还含有来自**前一个切片**的 150 字符重叠
    （chunk-md-1.2.1）。前一切片改动时，本切片的 ``chunk_id`` 不变而 ``embed_text``
    已变，按 ``chunk_id`` 复用会取到过期向量——而且相似度依然落在正常区间，
    没有任何迹象。

    **档案指纹进目录名**：模型、维度、归一化口径或输入长度预算一变，缓存目录随之
    改变，旧向量在结构上不可能被读到。写成条件判断的话，漏一个字段就是静默串用。
    """

    _INDEX_FILE = "index.json"
    _VECTORS_FILE = "vectors.f32"

    def __init__(self, root: str, embedder: Embedder) -> None:
        from ..identity import hash_parts

        self._embedder = embedder
        self._profile = dict(embedder.profile())
        self.fingerprint = hash_parts(
            "vector_cache",
            json.dumps(self._profile, sort_keys=True, ensure_ascii=True),
            length=16,
        )
        self.directory = os.path.join(root, "vector-cache", self.fingerprint)
        self._keys: list[str] = []
        self._load_index()

    def _load_index(self) -> None:
        with _FingerprintLock(self.directory):
            self._load_index_locked()

    def _load_index_locked(self) -> None:
        path = os.path.join(self.directory, self._INDEX_FILE)
        if not os.path.exists(path):
            self._keys = []
            self._repair_vector_tail_locked()
            return
        try:
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigurationError(
                f"向量缓存索引 {path} 无法解析，拒绝复用: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise ConfigurationError(f"向量缓存索引 {path} 不是 JSON 对象，拒绝复用")
        if payload.get("profile") != self._profile:
            # 指纹已进目录名，走到这里说明缓存目录被人为改动过。
            raise ConfigurationError(
                f"向量缓存 {self.directory} 的嵌入档案与当前不符，拒绝复用"
            )
        raw_keys = payload.get("keys") or []
        if not isinstance(raw_keys, list) or not all(
            isinstance(item, str) and item for item in raw_keys
        ):
            raise ConfigurationError(
                f"向量缓存 {self.directory} 的 keys 格式非法，拒绝复用"
            )
        keys = list(raw_keys)
        if len(set(keys)) != len(keys):
            raise ConfigurationError(
                f"向量缓存 {self.directory} 含重复 keys，向量行可能错位，拒绝复用"
            )
        self._keys = keys
        self._repair_vector_tail_locked()

    def _repair_vector_tail_locked(self) -> None:
        """以 index 为提交标记，校验并回收未登记的完整行或残缺尾部。"""
        dimension = int(self._embedder.dimension)
        if dimension <= 0:
            raise ConfigurationError(f"嵌入向量维度必须为正数，实际为 {dimension}")
        row_bytes = dimension * 4  # 缓存格式固定为原始 float32
        expected = len(self._keys) * row_bytes
        path = os.path.join(self.directory, self._VECTORS_FILE)
        if not os.path.exists(path):
            if expected:
                raise ConfigurationError(
                    f"向量缓存 {self.directory} 的索引登记了 {len(self._keys)} 行，"
                    "但 vectors.f32 不存在，拒绝复用"
                )
            return
        actual = os.path.getsize(path)
        if actual < expected:
            complete = actual // row_bytes
            raise ConfigurationError(
                f"向量缓存 {self.directory} 不完整：index 登记 {len(self._keys)} 行，"
                f"vectors.f32 只有 {complete} 个完整行（{actual} 字节），拒绝复用"
            )
        if actual == expected:
            return
        # vectors 先于 index 替换；崩溃在两次替换之间只会留下未登记尾部。
        # 它可能是完整行，也可能只有半行，都绝不能被当作缓存命中。
        with open(path, "r+b") as handle:
            handle.truncate(expected)
            handle.flush()
            os.fsync(handle.fileno())

    def resolve(self, texts: Sequence[str], *, log: Any = None) -> tuple[Any, dict[str, int]]:
        """返回 ``(matrix, stats)``；``matrix`` 与 ``texts`` 一一对应。"""
        # 推理也在锁内完成。若先解锁计算，两个进程会同时判定同一文本缺失，
        # 随后各自追加，产生重复 key 或向量行错位。缓存构建是低频离线任务，
        # single-flight 的正确性收益高于并行推理收益。
        with _FingerprintLock(self.directory):
            # 实例可能早于另一个写入进程创建，进入临界区后必须重读最新提交。
            self._load_index_locked()
            return self._resolve_locked(texts, log=log)

    def _resolve_locked(
        self, texts: Sequence[str], *, log: Any = None
    ) -> tuple[Any, dict[str, int]]:
        import numpy as np

        dimension = self._embedder.dimension
        digests = [_digest(self._embedder.input_key(text)) for text in texts]
        known = {digest: row for row, digest in enumerate(self._keys)}

        missing: list[str] = []
        missing_rows: dict[str, int] = {}
        for digest, text in zip(digests, texts):
            if digest not in known and digest not in missing_rows:
                missing_rows[digest] = len(missing)
                missing.append(self._embedder.input_key(text))

        matrix = np.zeros((len(texts), dimension), dtype="float32")
        # 先把命中的行**拷贝出来**再释放映射：Windows 上 mmap 会锁住文件，
        # 之后的原子替换会失败。显式关闭底层 mmap，不能依赖延迟 GC。
        hits = [
            (position, known[digest])
            for position, digest in enumerate(digests)
            if digest in known
        ]
        if hits:
            cached = self._open_matrix(len(self._keys))
            try:
                for position, row in hits:
                    matrix[position] = cached[row]
            finally:
                mapping = getattr(cached, "_mmap", None)
                if mapping is not None:
                    mapping.close()
                del cached

        fresh = self._embed_missing(missing, log)
        for position, digest in enumerate(digests):
            if digest in missing_rows:
                matrix[position] = fresh[missing_rows[digest]]

        if missing:
            self._append(digests, missing_rows, fresh)
        return matrix, {
            "requested": len(texts),
            "unique": len({*digests}),
            "reused": len(hits),
            "embedded": len(missing),
        }

    def _open_matrix(self, rows: int) -> Any:
        import numpy as np

        path = os.path.join(self.directory, self._VECTORS_FILE)
        if rows == 0 or not os.path.exists(path):
            return np.zeros((0, self._embedder.dimension), dtype="float32")
        return np.memmap(
            path, dtype="float32", mode="r", shape=(rows, self._embedder.dimension)
        )

    def _embed_missing(self, missing: Sequence[str], log: Any) -> Any:
        import numpy as np

        if not missing:
            return np.zeros((0, self._embedder.dimension), dtype="float32")
        out = np.zeros((len(missing), self._embedder.dimension), dtype="float32")
        for start in range(0, len(missing), _EMBED_BATCH):
            batch = missing[start : start + _EMBED_BATCH]
            out[start : start + len(batch)] = self._embedder.embed(list(batch))
            if log is not None:
                log.info("embedding_progress", done=start + len(batch), total=len(missing))
        return out

    def _append(
        self, digests: Sequence[str], missing_rows: dict[str, int], fresh: Any
    ) -> None:
        """把新增行作为一个崩溃安全的缓存提交。"""
        ordered = [""] * len(missing_rows)
        for digest, row in missing_rows.items():
            ordered[row] = digest
        self._append_rows(ordered, fresh)

    def _append_rows(self, ordered: Sequence[str], fresh: Any) -> None:
        """完整落盘临时 vectors/index，再以 index 作为最后提交标记。

        两个文件无法用一次系统调用共同替换，顺序必须是 vectors → index。若进程
        在中间崩溃，只会留下未登记的向量尾部，下次加载可安全截断；反过来先替换
        index 会留下指向不存在行的 key，无法恢复。
        """
        if not ordered:
            return
        import numpy as np

        rows = np.asarray(fresh, dtype="float32")
        expected_shape = (len(ordered), int(self._embedder.dimension))
        if rows.shape != expected_shape:
            raise ConfigurationError(
                f"待追加向量形状 {rows.shape} 与预期 {expected_shape} 不一致"
            )
        if any(not item for item in ordered) or len(set(ordered)) != len(ordered):
            raise ConfigurationError("待追加向量的 keys 为空或重复，拒绝写入")
        if set(ordered).intersection(self._keys):
            raise ConfigurationError("待追加向量含已登记 key，拒绝重复写入")

        os.makedirs(self.directory, exist_ok=True)
        vectors_path = os.path.join(self.directory, self._VECTORS_FILE)
        index_path = os.path.join(self.directory, self._INDEX_FILE)
        vector_fd, vector_temp = tempfile.mkstemp(
            prefix=".vectors-", suffix=".tmp", dir=self.directory
        )
        index_fd, index_temp = tempfile.mkstemp(
            prefix=".index-", suffix=".tmp", dir=self.directory
        )
        os.close(vector_fd)
        os.close(index_fd)
        next_keys = [*self._keys, *ordered]
        try:
            with open(vector_temp, "wb") as target:
                if os.path.exists(vectors_path):
                    with open(vectors_path, "rb") as source:
                        shutil.copyfileobj(source, target, length=1024 * 1024)
                target.write(rows.tobytes(order="C"))
                target.flush()
                os.fsync(target.fileno())
            with open(index_temp, "w", encoding="utf-8", newline="\n") as target:
                json.dump(
                    {"profile": self._profile, "keys": next_keys},
                    target,
                    ensure_ascii=False,
                )
                target.flush()
                os.fsync(target.fileno())

            # 两份完整临时资产都持久化后才开始替换。Windows 上 os.replace 要求
            # 旧 mmap 已关闭，_resolve_locked 在进入这里前已显式关闭。
            os.replace(vector_temp, vectors_path)
            vector_temp = ""
            _fsync_directory(self.directory)
            os.replace(index_temp, index_path)
            index_temp = ""
            _fsync_directory(self.directory)
            self._keys = next_keys
        finally:
            for path in (vector_temp, index_temp):
                if not path:
                    continue
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass

    def seed(self, texts: Sequence[str], vectors: Any) -> dict[str, int]:
        """把已有向量导入缓存，不做任何推理。

        用于承接历史发布：那些向量本就是同一档案下算出来的，重算一遍只是把
        一小时的推理再付一次。调用方必须先核对发布清单里的嵌入档案与本缓存一致——
        档案不一致时导入的向量与当前模型不在同一空间，而相似度依然会给出正常数值。
        """
        import numpy as np

        matrix = np.asarray(vectors, dtype="float32")
        if matrix.shape[0] != len(texts):
            raise ConfigurationError(
                f"向量条数 {matrix.shape[0]} 与文本条数 {len(texts)} 不一致"
            )
        if matrix.shape[1] != self._embedder.dimension:
            raise ConfigurationError(
                f"向量维度 {matrix.shape[1]} 与当前模型 {self._embedder.dimension} 不符"
            )
        with _FingerprintLock(self.directory):
            self._load_index_locked()
            known = set(self._keys)
            selected_rows: list[int] = []
            digests: list[str] = []
            for row, text in enumerate(texts):
                digest = _digest(self._embedder.input_key(text))
                if digest in known:
                    continue
                known.add(digest)
                digests.append(digest)
                selected_rows.append(row)

            if selected_rows:
                self._append_rows(digests, matrix[selected_rows])
            return {
                "offered": len(texts),
                "imported": len(selected_rows),
                "total": len(self._keys),
            }

    def vector_affecting_profile(self) -> dict[str, Any]:
        return dict(self._profile)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _fsync_directory(path: str) -> None:
    """持久化 replace 的目录项；Windows 不支持对目录句柄 fsync。"""
    if os.name == "nt":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
