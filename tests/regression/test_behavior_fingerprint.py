"""行为不变式 I2 的回归锁定（ARCHITECTURE.md §9）。

指纹把解析行为固化为一组数值。任何使指纹变化的改动都必须被显式解释：
要么是有意的行为变更（需修订架构文档并重新锁定基准），要么就是回归缺陷。

分类别摘要用于快速定位变化范围，避免只知道"变了"却不知道"哪里变了"。

**基准的含义已经演进**：重构期间它锁的是"新代码与旧实现一致"，
该对照已完成并关闭（ARCHITECTURE.md §9.3）；此后它锁的是"当前产物不再变化"。
两者机制相同、用途不同：前者以外部实现为参照，后者自指。
"""

from __future__ import annotations

import json
import os

import pytest

from arkts_wiki.verification import (
    FINGERPRINT_VERSION,
    ContentFingerprint,
    fingerprint_parsed_root,
    fingerprint_records,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PARSED_ROOT = os.path.join(REPO_ROOT, "work", "parsed")

pytestmark = pytest.mark.regression

# 当前产物集合的基准（自指）。
#
# 重构前实现的摘要已随对照关闭而移除，结论记录在 ARCHITECTURE.md §9.3。
# 保留一个不参与断言的外部数值，只会诱导人拿它当参照。
BASELINE_DIGEST = "cc5099534c919f2edda527531235474b00a9a55246361d8f647d366fd8a5e99a"
BASELINE_SECTIONS = {
    "documents": "109d48588888da07b4a9a7ee1160c32331ca938432de20e8b7aa3b9bb0ce2b43",
    "chunks": "0b3735b25e4b42123922d6b832949a5ec28ef4e786e56caa6e7fe8f2731b21af",
    "symbols": "ab34f9a8d3b196a224ac12b87044321239d1782fa998f21aed6c3fece758eb3f",
    "relations": "540c2b49c1640f72930f2bdf83b228203dcb6e92fe8a150a27ac5240215570b3",
}
BASELINE_COUNTS = {"documents": 10619, "chunks": 164631, "symbols": 26259, "relations": 3520}


@pytest.fixture(scope="module")
def fingerprint() -> ContentFingerprint:
    if not os.path.isdir(PARSED_ROOT):
        pytest.skip("缺少解析产物目录 work/parsed")
    return fingerprint_parsed_root(PARSED_ROOT)


def test_fingerprint_version_matches_baseline():
    """指纹字段集合变更必须提升版本，否则基准值失去意义。"""
    assert FINGERPRINT_VERSION == "content-fingerprint-1.0.0"


def test_baseline_is_locked(fingerprint):
    """基准必须已锁定。

    未锁定时给出可直接采用的数值，避免让人自己去拼指纹。
    """
    if BASELINE_DIGEST and BASELINE_SECTIONS and BASELINE_COUNTS:
        return
    pytest.fail(
        "I2 基准尚未锁定。确认产物正确后，把下列数值写入本文件：\n"
        f'BASELINE_DIGEST = "{fingerprint.digest()}"\n'
        f"BASELINE_SECTIONS = {json.dumps(fingerprint.section_digests(), indent=4)}\n"
        f"BASELINE_COUNTS = {json.dumps(fingerprint.counts, indent=4)}"
    )


@pytest.mark.skipif(not BASELINE_COUNTS, reason="基准尚未锁定")
def test_record_counts_unchanged(fingerprint):
    assert fingerprint.counts == BASELINE_COUNTS


@pytest.mark.skipif(not BASELINE_SECTIONS, reason="基准尚未锁定")
@pytest.mark.parametrize("section", sorted(BASELINE_SECTIONS))
def test_section_digest_unchanged(fingerprint, section):
    actual = fingerprint.section_digests()[section]
    assert actual == BASELINE_SECTIONS[section], (
        f"{section} 的解析行为发生了变化。若为有意变更，请修订 ARCHITECTURE.md §9 "
        f"并同步更新基准值；否则应视为回归缺陷。"
    )


@pytest.mark.skipif(not BASELINE_DIGEST, reason="基准尚未锁定")
def test_overall_digest_unchanged(fingerprint):
    assert fingerprint.digest() == BASELINE_DIGEST


class TestFingerprintProperties:
    """指纹本身的性质：必须对行为变化敏感，对无关变化不敏感。"""

    def _doc(self, **overrides) -> dict:
        base = {
            "repo_path": "repo",
            "file_path": "docs/a.md",
            "title": "标题",
            "language": "zh-CN",
            "doc_type": "reference",
            "normalized_hash": "a" * 64,
            "chunks": 3,
            "version_status": "explicit",
        }
        base.update(overrides)
        return base

    def test_insensitive_to_derived_identifiers(self):
        """标识实现改变不得影响指纹，否则重构安全网会产生假阳性。"""
        first = fingerprint_records(documents=[self._doc(document_id="x" * 24)])
        second = fingerprint_records(documents=[self._doc(document_id="y" * 24)])
        assert first.digest() == second.digest()

    def test_insensitive_to_timestamps(self):
        first = fingerprint_records(documents=[self._doc(indexed_at="2026-01-01T00:00:00+08:00")])
        second = fingerprint_records(documents=[self._doc(indexed_at="2026-08-05T00:00:00+08:00")])
        assert first.digest() == second.digest()

    def test_insensitive_to_record_order(self):
        first = fingerprint_records(documents=[self._doc(file_path="a.md"), self._doc(file_path="b.md")])
        second = fingerprint_records(documents=[self._doc(file_path="b.md"), self._doc(file_path="a.md")])
        assert first.digest() == second.digest()

    def test_sensitive_to_content_hash(self):
        first = fingerprint_records(documents=[self._doc()])
        second = fingerprint_records(documents=[self._doc(normalized_hash="b" * 64)])
        assert first.digest() != second.digest()

    def test_sensitive_to_chunk_boundaries(self):
        chunk = {
            "repo_path": "repo",
            "file_path": "docs/a.md",
            "chunk_index": 0,
            "content_hash": "c" * 64,
            "chars": 100,
            "line_start": 1,
            "line_end": 10,
            "heading_path": ["章"],
        }
        moved = {**chunk, "line_end": 11}
        assert fingerprint_records(chunks=[chunk]).digest() != fingerprint_records(chunks=[moved]).digest()

    def test_sensitive_to_symbol_facts(self):
        symbol = {
            "repo_path": "repo",
            "file_path": "api/a.d.ts",
            "kind": "method",
            "name": "reset",
            "qualified_name": "AnimatorResult.reset",
            "since": "23 static",
            "line_start": 10,
            "line_end": 12,
            "extraction_mode": "declaration",
            "symbol_confidence": 1.0,
        }
        changed = {**symbol, "since": "24 static"}
        assert fingerprint_records(symbols=[symbol]).digest() != fingerprint_records(symbols=[changed]).digest()

    def test_float_representation_does_not_cause_false_positive(self):
        """置信度的浮点表示差异不得被误判为行为变化。"""
        first = fingerprint_records(relations=[{"kind": "k", "source": "s", "target": "t", "confidence": 0.7}])
        second = fingerprint_records(relations=[{"kind": "k", "source": "s", "target": "t", "confidence": 0.70}])
        assert first.digest() == second.digest()

    def test_missing_field_is_distinguishable_from_empty(self):
        first = fingerprint_records(documents=[self._doc(title=None)])
        second = fingerprint_records(documents=[self._doc(title="")])
        assert first.digest() != second.digest()

    def test_report_shape(self):
        report = fingerprint_records(documents=[self._doc()]).to_report()
        assert set(report) == {"fingerprint_version", "digest", "section_digests", "counts"}
        assert json.dumps(report)
