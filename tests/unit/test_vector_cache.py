"""向量缓存：让重建只嵌入真正变化的切片。"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.index.embeddings import Embedder, VectorCache

np = pytest.importorskip("numpy")


class CountingEmbedder(Embedder):
    """确定性假嵌入器：向量由文本哈希导出，因此"重算等于复用"可被直接断言。"""

    model_id = "fake-embedder"
    dimension = 8

    def __init__(self, *, input_chars: int = 512) -> None:
        self.calls: list[list[str]] = []
        self._input_chars = input_chars

    def input_key(self, text: str) -> str:
        return text[: self._input_chars]

    def embed(self, texts):
        self.calls.append(list(texts))
        out = np.zeros((len(texts), self.dimension), dtype="float32")
        for row, text in enumerate(texts):
            seed = abs(hash(text)) % (2**31)
            rng = np.random.default_rng(seed)
            vector = rng.standard_normal(self.dimension).astype("float32")
            out[row] = vector / np.linalg.norm(vector)
        return out

    def profile(self):
        return {
            "embedding_model": self.model_id,
            "dimension": self.dimension,
            "normalization": "l2",
            "input_chars": self._input_chars,
        }

    @property
    def embedded_count(self) -> int:
        return sum(len(batch) for batch in self.calls)


TEXTS = ["列表 懒加载 LazyForEach", "Column 纵向布局", "Row 横向布局"]


class TestReuse:
    def test_second_run_embeds_nothing(self, tmp_path):
        embedder = CountingEmbedder()
        first, stats = VectorCache(str(tmp_path), embedder).resolve(TEXTS)
        assert stats["embedded"] == 3 and stats["reused"] == 0

        second, stats = VectorCache(str(tmp_path), embedder).resolve(TEXTS)
        assert stats["embedded"] == 0 and stats["reused"] == 3
        assert embedder.embedded_count == 3

    def test_reused_vectors_are_bit_identical(self, tmp_path):
        """复用必须与重算完全一致，否则发布资产会因是否命中缓存而不同。"""
        embedder = CountingEmbedder()
        first, _ = VectorCache(str(tmp_path), embedder).resolve(TEXTS)
        second, _ = VectorCache(str(tmp_path), embedder).resolve(TEXTS)
        assert np.array_equal(first, second)

    def test_only_changed_texts_are_embedded(self, tmp_path):
        embedder = CountingEmbedder()
        VectorCache(str(tmp_path), embedder).resolve(TEXTS)
        changed = [TEXTS[0], "Column 纵向布局（已更新）", TEXTS[2]]
        _, stats = VectorCache(str(tmp_path), embedder).resolve(changed)
        assert stats == {"requested": 3, "unique": 3, "reused": 2, "embedded": 1}

    def test_order_is_preserved_when_mixing_hits_and_misses(self, tmp_path):
        embedder = CountingEmbedder()
        VectorCache(str(tmp_path), embedder).resolve([TEXTS[1]])
        matrix, _ = VectorCache(str(tmp_path), embedder).resolve(TEXTS)
        expected = CountingEmbedder().embed(TEXTS)
        assert np.array_equal(matrix, expected)

    def test_duplicate_texts_are_embedded_once(self, tmp_path):
        embedder = CountingEmbedder()
        matrix, stats = VectorCache(str(tmp_path), embedder).resolve(
            [TEXTS[0], TEXTS[0], TEXTS[1]]
        )
        assert stats["embedded"] == 2
        assert np.array_equal(matrix[0], matrix[1])

    def test_empty_input_is_handled(self, tmp_path):
        matrix, stats = VectorCache(str(tmp_path), CountingEmbedder()).resolve([])
        assert matrix.shape == (0, 8)
        assert stats["embedded"] == 0


class TestKeying:
    def test_key_is_the_text_the_model_actually_consumes(self, tmp_path):
        """按完整原文做键的话，尾部改动会让头部未变的切片也未命中——

        而它们重算出来的向量与原来逐位相同。
        """
        embedder = CountingEmbedder(input_chars=10)
        VectorCache(str(tmp_path), embedder).resolve(["0123456789 尾部原文"])
        _, stats = VectorCache(str(tmp_path), embedder).resolve(["0123456789 尾部换了"])
        assert stats["reused"] == 1

    def test_texts_differing_within_the_budget_are_distinct(self, tmp_path):
        embedder = CountingEmbedder(input_chars=10)
        VectorCache(str(tmp_path), embedder).resolve(["0123456789"])
        _, stats = VectorCache(str(tmp_path), embedder).resolve(["012345678X"])
        assert stats["embedded"] == 1


class TestProfileIsolation:
    """档案指纹进目录名：模型或参数一变，旧向量在结构上不可能被读到。"""

    def test_different_model_uses_a_different_cache(self, tmp_path):
        first = CountingEmbedder()
        VectorCache(str(tmp_path), first).resolve(TEXTS)

        other = CountingEmbedder()
        other.model_id = "another-model"
        cache = VectorCache(str(tmp_path), other)
        _, stats = cache.resolve(TEXTS)
        assert stats["embedded"] == 3, "换模型后不得复用旧向量"

    def test_different_input_budget_uses_a_different_cache(self, tmp_path):
        VectorCache(str(tmp_path), CountingEmbedder(input_chars=512)).resolve(TEXTS)
        _, stats = VectorCache(str(tmp_path), CountingEmbedder(input_chars=256)).resolve(
            TEXTS
        )
        assert stats["embedded"] == 3

    def test_fingerprint_appears_in_the_directory(self, tmp_path):
        cache = VectorCache(str(tmp_path), CountingEmbedder())
        assert cache.fingerprint in cache.directory

    def test_tampered_cache_is_refused(self, tmp_path):
        embedder = CountingEmbedder()
        cache = VectorCache(str(tmp_path), embedder)
        cache.resolve(TEXTS)
        path = os.path.join(cache.directory, "index.json")
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        payload["profile"]["dimension"] = 999
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        with pytest.raises(ConfigurationError, match="拒绝复用"):
            VectorCache(str(tmp_path), embedder)
