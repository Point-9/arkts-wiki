"""回归校验：现有解析产物必须符合 schemas/ 中的记录契约。

这是 P0 阶段的完成判据之一（ARCHITECTURE.md §10）。除了断言合法性，
测试还会输出「Schema 未覆盖的字段」，作为 P1 重构时收敛字段的依据。
"""

from __future__ import annotations

import glob
import json
import os

import pytest

from arkts_wiki.schema import SchemaRegistry

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PARSED_ROOT = os.path.join(REPO_ROOT, "work", "parsed")
SCHEMA_DIR = os.path.join(REPO_ROOT, "schemas")

pytestmark = pytest.mark.regression


@pytest.fixture(scope="module")
def registry() -> SchemaRegistry:
    return SchemaRegistry(SCHEMA_DIR)


def _first(pattern: str) -> str | None:
    matches = sorted(glob.glob(os.path.join(PARSED_ROOT, pattern)))
    return matches[-1] if matches else None


def _require(path: str | None, description: str) -> str:
    if not path or not os.path.exists(path):
        pytest.skip(f"缺少产物：{description}")
    return path


# (schema 名, 产物 glob, 描述)
ARTIFACTS = [
    ("document", "openharmony_docs__*/documents.jsonl", "Markdown 文档"),
    ("chunk", "openharmony_docs__*/chunks.jsonl", "Markdown 切片"),
    ("document", "arkts_specification_pdf__*/documents.jsonl", "PDF 文档"),
    ("chunk", "arkts_specification_pdf__*/chunks.jsonl", "PDF 切片"),
    ("symbol", "openharmony_interface_sdk_js__*/symbols.jsonl", "声明文件符号"),
    ("symbol", "sample_component_collection__*/symbols.jsonl", "工程代码符号"),
    ("relation", "sample_component_collection__*/relations.jsonl", "工程关系"),
]


@pytest.mark.parametrize("schema_name,pattern,description", ARTIFACTS, ids=[a[2] for a in ARTIFACTS])
def test_existing_artifacts_conform(registry, schema_name, pattern, description, capsys):
    path = _require(_first(pattern), description)
    report = registry.validate_jsonl(schema_name, path)

    with capsys.disabled():
        uncovered = ", ".join(f"{k}({v})" for k, v in report.uncovered_fields.most_common(8))
        print(
            f"\n  {description:14s} {report.valid}/{report.total} 合法"
            + (f" | 未覆盖字段: {uncovered}" if uncovered else "")
        )

    assert report.passed, (
        f"{description} 有 {report.invalid} 条记录不符合 {schema_name} 契约，"
        f"前若干条: {json.dumps(report.errors[:3], ensure_ascii=False)}"
    )


def test_all_schemas_are_loadable(registry):
    names = registry.names()
    assert {"document", "chunk", "symbol", "relation", "change_set"} <= set(names)
    for name in names:
        schema = registry.load(name)
        assert "$id" in schema and "properties" in schema


def test_identifier_pattern_is_enforced(registry):
    """标识长度或形态变化必须导致契约校验失败，而不是静默通过。"""
    report = registry.validate_records("relation", [
        {
            "relation_id": "too-short",
            "kind": "module_has_file",
            "source": "a",
            "target": "b",
            "confidence": 1.0,
            "evidence": "test",
        }
    ])
    assert not report.passed
