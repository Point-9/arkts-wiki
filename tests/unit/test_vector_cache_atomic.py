"""VectorCache 的崩溃恢复与跨进程 single-flight。"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import time
from pathlib import Path
from queue import Empty

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.index import embeddings
from arkts_wiki.index.embeddings import Embedder, VectorCache

np = pytest.importorskip("numpy")

TEXTS = ("LazyForEach 列表", "Column 纵向布局", "Row 横向布局")


class StableEmbedder(Embedder):
    """跨 spawn 进程仍逐位确定的轻量假嵌入器。"""

    model_id = "atomic-test-embedder"
    dimension = 4

    def __init__(self, *, call_log: str | None = None, delay: float = 0.0) -> None:
        self._call_log = call_log
        self._delay = delay

    def profile(self) -> dict[str, object]:
        return {
            "embedding_model": self.model_id,
            "dimension": self.dimension,
            "normalization": "l2",
        }

    def embed(self, texts):
        if self._call_log:
            with open(self._call_log, "a", encoding="utf-8", newline="\n") as handle:
                handle.writelines(hashlib.sha256(text.encode("utf-8")).hexdigest() + "\n" for text in texts)
                handle.flush()
                os.fsync(handle.fileno())
        if self._delay:
            time.sleep(self._delay)
        matrix = np.zeros((len(texts), self.dimension), dtype="float32")
        for row, text in enumerate(texts):
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            values = [
                int.from_bytes(digest[start : start + 4], "little") % 10_000 + 1
                for start in range(0, self.dimension * 4, 4)
            ]
            vector = np.asarray(values, dtype="float32")
            matrix[row] = vector / np.linalg.norm(vector)
        return matrix


def _resolve_worker(root: str, gate, output, call_log: str) -> None:
    """multiprocessing spawn 需要模块顶层目标。"""
    try:
        cache = VectorCache(root, StableEmbedder(call_log=call_log, delay=0.15))
        gate.wait(10)
        matrix, stats = cache.resolve(TEXTS)
        output.put({"stats": stats, "matrix": matrix.tolist()})
    except BaseException as exc:
        output.put({"error": repr(exc)})
        raise


def _paths(cache: VectorCache) -> tuple[Path, Path]:
    directory = Path(cache.directory)
    return directory / "index.json", directory / "vectors.f32"


def test_unregistered_complete_and_partial_tail_is_truncated(tmp_path):
    cache = VectorCache(str(tmp_path), StableEmbedder())
    expected, _ = cache.resolve(TEXTS)
    _, vectors_path = _paths(cache)
    committed_bytes = len(TEXTS) * StableEmbedder.dimension * 4

    with vectors_path.open("ab") as handle:
        handle.write(b"x" * (StableEmbedder.dimension * 4 + 3))

    recovered = VectorCache(str(tmp_path), StableEmbedder())
    assert vectors_path.stat().st_size == committed_bytes
    actual, stats = recovered.resolve(TEXTS)
    assert stats["embedded"] == 0
    assert np.array_equal(actual, expected)


def test_registered_rows_missing_from_vector_file_are_refused(tmp_path):
    cache = VectorCache(str(tmp_path), StableEmbedder())
    cache.resolve(TEXTS)
    _, vectors_path = _paths(cache)
    with vectors_path.open("r+b") as handle:
        handle.truncate(vectors_path.stat().st_size - 1)

    with pytest.raises(ConfigurationError, match="不完整"):
        VectorCache(str(tmp_path), StableEmbedder())


def test_crash_between_vector_and_index_replace_recovers_old_commit(
    tmp_path, monkeypatch
):
    cache = VectorCache(str(tmp_path), StableEmbedder())
    original, _ = cache.resolve([TEXTS[0]])
    index_path, vectors_path = _paths(cache)
    old_index = json.loads(index_path.read_text(encoding="utf-8"))
    old_size = vectors_path.stat().st_size
    real_replace = os.replace

    def fail_index_replace(source: str, target: str) -> None:
        if os.path.abspath(target) == os.path.abspath(index_path):
            raise OSError("simulated crash before index commit")
        real_replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(embeddings.os, "replace", fail_index_replace)
        with pytest.raises(OSError, match="simulated crash"):
            cache.resolve([TEXTS[0], TEXTS[1]])

    # vectors 已换成两行而 index 仍是旧提交；重新加载必须截断第二行。
    assert json.loads(index_path.read_text(encoding="utf-8")) == old_index
    assert vectors_path.stat().st_size > old_size
    recovered = VectorCache(str(tmp_path), StableEmbedder())
    assert vectors_path.stat().st_size == old_size
    still_original, stats = recovered.resolve([TEXTS[0]])
    assert stats["reused"] == 1
    assert np.array_equal(still_original, original)

    final, stats = recovered.resolve([TEXTS[0], TEXTS[1]])
    assert stats == {"requested": 2, "unique": 2, "reused": 1, "embedded": 1}
    assert np.array_equal(final, StableEmbedder().embed([TEXTS[0], TEXTS[1]]))


def test_concurrent_resolve_is_single_flight_and_keeps_rows_aligned(tmp_path):
    context = multiprocessing.get_context("spawn")
    gate = context.Event()
    output = context.Queue()
    call_log = str(tmp_path / "embed-calls.log")
    processes = [
        context.Process(
            target=_resolve_worker,
            args=(str(tmp_path), gate, output, call_log),
        )
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    gate.set()
    for process in processes:
        process.join(20)
        if process.is_alive():
            process.terminate()
            process.join(5)
            pytest.fail("并发 VectorCache.resolve 未在时限内完成")
        assert process.exitcode == 0

    results = []
    try:
        for _ in processes:
            results.append(output.get(timeout=5))
    except Empty:
        pytest.fail("并发子进程没有返回结果")
    assert not [item for item in results if "error" in item]
    assert sorted(item["stats"]["embedded"] for item in results) == [0, len(TEXTS)]
    assert np.array_equal(results[0]["matrix"], results[1]["matrix"])

    # 两个进程都以空缓存起步，但只有持锁者执行推理；后到者重读提交并全量复用。
    calls = Path(call_log).read_text(encoding="utf-8").splitlines()
    assert len(calls) == len(TEXTS)
    cache = VectorCache(str(tmp_path), StableEmbedder())
    index_path, vectors_path = _paths(cache)
    keys = json.loads(index_path.read_text(encoding="utf-8"))["keys"]
    assert len(keys) == len(set(keys)) == len(TEXTS)
    assert vectors_path.stat().st_size == len(TEXTS) * StableEmbedder.dimension * 4
    actual, stats = cache.resolve(TEXTS)
    assert stats["embedded"] == 0
    assert np.array_equal(actual, StableEmbedder().embed(TEXTS))
