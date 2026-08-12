"""L4 索引构建与发布（SEA-004 / SEA-017 / §9.2 / §3.4）。

重点验证四件出错时不会报警的事：

1. 平台派生只用被批准的事实，无证据时判 ``unknown`` 而不是默认填一个平台；
2. 核心过滤器不使用覆盖率闸门，条件能力必须按实测覆盖率关闭；
3. §9.2 的条件必填矩阵会拦下未解决的外部来源链接；
4. 未通过闸门的发布不得被激活。
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.index.builder import (
    INDEX_BUILDER_VERSION,
    IndexBuilder,
    ReleaseRegistry,
)
from arkts_wiki.index.facets import FACETS_TABLE, decode_platforms
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.capabilities import (
    CONDITIONAL_FILTER_FIELDS,
    CORE_FILTER_FIELDS,
    load_capabilities,
)
from arkts_wiki.service.contracts import CONTRACT_VERSION

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

GIT_REPO = "official/demo_gitcode/docs"
PDF_ROOT = "official/spec_pdf/1.2.0"
STRAY_REPO = "official/not_registered"

SOURCES = {
    "schema_version": 1,
    "set_id": "builder-test",
    "git_sources": [
        {"id": "demo_docs", "repo_path": GIT_REPO, "authority_level": "A"}
    ],
    "file_sources": [
        {"id": "spec_pdf", "root_path": PDF_ROOT, "authority_level": "A"}
    ],
}


@pytest.fixture(scope="module")
def capabilities_config():
    with open(
        os.path.join(REPO_ROOT, "config", "search_capabilities.json"), encoding="utf-8"
    ) as handle:
        return json.load(handle)


def _document(document_id: str, repo_path: str, **overrides) -> dict:
    record = {
        "document_id": document_id,
        "revision_id": f"rev-{document_id}",
        "repo_path": repo_path,
        "file_path": f"{document_id}.md",
        "snapshot_url": f"/d/{document_id}",
        "corpus_dialect": "openharmony",
        "doc_type": "howto",
        "lifecycle_state": "active",
        "authority_level": "A",
        "arkts_language_version": "1.1",
        "version_status": "explicit",
        "api_levels": [12, 14],
        "upstream_url": "https://example.invalid/doc",
        "upstream_url_status": "resolved",
        "source_commit": "abc123",
        "source_commit_committed_at": "2026-01-01T00:00:00+08:00",
        "fetched_at": "2026-01-02T00:00:00+08:00",
        "edited_at": None,
    }
    record.update(overrides)
    return record


def _chunk(chunk_id: str, document_id: str, dialect: str | None = "openharmony") -> dict:
    return {
        "chunk_id": chunk_id,
        "document_id": document_id,
        "revision_id": f"rev-{document_id}",
        "text": "正文",
        "embed_text": "正文",
        "snapshot_url": f"/c/{chunk_id}",
        "language": "zh-cn",
        "authority_level": "A",
        "corpus_dialect": dialect,
        "line_start": 1,
        "line_end": 5,
    }


@pytest.fixture()
def knowledge_db(tmp_path):
    path = str(tmp_path / "knowledge.db")
    with SqliteKnowledgeStore(path, create=True) as store:
        store.upsert(
            "source_snapshots",
            [
                {
                    "snapshot_id": "snap-git",
                    "source_id": "demo_docs",
                    "repo_path": GIT_REPO,
                    "source_kind": "git",
                    "source_commit": "abc123",
                    "source_commit_committed_at": "2026-01-01T00:00:00+08:00",
                    "fetched_at": "2026-01-02T00:00:00+08:00",
                    "remote": "https://example.invalid/docs",
                    "created_at": "2026-01-02T00:00:00+08:00",
                }
            ],
        )
        store.upsert(
            "documents",
            [
                _document("doc-git", GIT_REPO),
                _document(
                    "doc-pdf",
                    PDF_ROOT,
                    upstream_url=None,
                    upstream_url_status="pending_admin",
                    source_commit=None,
                    source_commit_committed_at=None,
                    fetched_at=None,
                ),
                _document("doc-stray", STRAY_REPO, corpus_dialect=None),
            ],
        )
        store.upsert(
            "chunks",
            [
                _chunk("chunk-git", "doc-git"),
                _chunk("chunk-pdf", "doc-pdf"),
                _chunk("chunk-stray", "doc-stray", dialect=None),
            ],
        )
        store.upsert(
            "symbols",
            [
                {
                    "symbol_id": "sym-1",
                    "snapshot_id": "snap-git",
                    "repo_path": GIT_REPO,
                    # 故意不与 documents.file_path 匹配：证明符号从
                    # source_snapshots 回退 provenance，而不依赖偶然的文档联接。
                    "file_path": "symbol-only.d.ts",
                    "name": "Column",
                    "kind": "component",
                    "api_level": 12,
                    "arkts_language_version": "1.1",
                    "version_status": "explicit",
                    "authority_level": "A",
                    "corpus_dialect": "openharmony",
                    "is_crossplatform": 1,
                    "syscap": "SystemCapability.ArkUI.ArkUI.Full",
                    "extraction_mode": "declaration",
                    "symbol_confidence": 1.0,
                    "snapshot_url": "/s/sym-1",
                }
            ],
        )
        store.commit()
    return path


@pytest.fixture()
def built(knowledge_db, capabilities_config, tmp_path):
    builder = IndexBuilder(
        capabilities_config, SOURCES, rules_fingerprint="fp-test",
        retrieval_profile_version="retrieval-test",
    )
    return builder, builder.build(knowledge_db, str(tmp_path / "work"))


class TestFacets:
    def test_assets_are_written(self, built):
        _, result = built
        for name in ("facets.db", "capabilities.json", "manifest.json"):
            assert os.path.exists(os.path.join(result.directory, name)), name

    def test_every_retrievable_record_has_a_facet_row(self, built):
        _, result = built
        rows = _facet_rows(result.directory)
        assert result.counts == {"chunk": 3, "symbol": 1}
        assert len(rows) == 4

    def test_platform_comes_from_corpus_dialect(self, built):
        _, result = built
        row = _facet_rows(result.directory)[("chunk", "chunk-git")]
        assert decode_platforms(row["platforms"]) == ("openharmony",)
        assert row["platform_basis"] == "corpus_dialect:openharmony"

    def test_crossplatform_symbol_gains_arkui_x(self, built):
        """@crossplatform 是 ArkUI-X 可用性的直接证据。"""
        _, result = built
        row = _facet_rows(result.directory)[("symbol", "sym-1")]
        assert decode_platforms(row["platforms"]) == ("openharmony", "arkui_x")
        assert "symbol:@crossplatform" in row["platform_basis"]

    def test_syscap_is_recorded_but_does_not_decide_platform(self, built):
        """syscap 约束的是设备能力而非目标平台，混用会让平台过滤悄悄失真。"""
        _, result = built
        row = _facet_rows(result.directory)[("symbol", "sym-1")]
        assert "syscap_recorded:" in row["platform_basis"]
        assert "SystemCapability" not in row["platforms"]

    def test_no_evidence_yields_unknown_not_a_default_platform(self, built):
        _, result = built
        row = _facet_rows(result.directory)[("chunk", "chunk-stray")]
        assert decode_platforms(row["platforms"]) == ("unknown",)
        assert row["platform_basis"] == "no_evidence"

    def test_source_kind_follows_the_registered_source(self, built):
        _, result = built
        rows = _facet_rows(result.directory)
        assert rows[("chunk", "chunk-git")]["source_kind"] == "git"
        assert rows[("chunk", "chunk-pdf")]["source_kind"] == "file_external"
        assert rows[("chunk", "chunk-stray")]["source_kind"] is None

    def test_symbol_provenance_falls_back_to_source_snapshot(
        self, knowledge_db, capabilities_config
    ):
        builder = IndexBuilder(
            capabilities_config, SOURCES, rules_fingerprint="fp-test"
        )
        connection = sqlite3.connect(knowledge_db)
        connection.row_factory = sqlite3.Row
        try:
            symbol = next(
                row
                for row in builder._iter_rows(connection)
                if row.result_kind == "symbol"
            )
        finally:
            connection.close()
        assert symbol.upstream_url == "https://example.invalid/docs"
        assert symbol.source_commit == "abc123"
        assert symbol.source_commit_committed_at == "2026-01-01T00:00:00+08:00"
        assert symbol.published_at == "2026-01-01T00:00:00+08:00"
        assert symbol.fetched_at == "2026-01-02T00:00:00+08:00"

    def test_sdk_version_is_left_null_rather_than_guessed(self, built):
        _, result = built
        assert all(row["sdk_version"] is None for row in _facet_rows(result.directory).values())


class TestFrozenCapabilities:
    def test_capabilities_bind_to_the_release(self, built):
        _, result = built
        frozen = load_capabilities(os.path.join(result.directory, "capabilities.json"))
        assert frozen.index_release_id == result.release_id
        assert frozen.contract_version == "search-capabilities-1.0.0"

    @pytest.mark.parametrize("field", CORE_FILTER_FIELDS)
    def test_core_filters_are_enabled_without_a_coverage_gate(self, built, field):
        _, result = built
        capability = result.capabilities.filter_for(field)
        assert capability.enabled is True
        assert capability.coverage_threshold is None

    def test_conditional_filters_declare_the_frozen_threshold(self, built):
        _, result = built
        for field in CONDITIONAL_FILTER_FIELDS:
            assert result.capabilities.filter_for(field).coverage_threshold == 0.95

    def test_sdk_filter_is_disabled_because_the_fact_does_not_exist(self, built):
        """覆盖率为 0 时必须禁用，不得声称该维度已被严格过滤（SEA-004）。"""
        _, result = built
        capability = result.capabilities.filter_for("sdk_version")
        assert (capability.covered_count, capability.measured_coverage) == (0, 0.0)
        assert capability.enabled is False

    def test_language_denominator_excludes_symbols(self, built):
        """符号没有自然语言属性，按适用性规则排除出分母而不是计为未覆盖。"""
        _, result = built
        capability = result.capabilities.filter_for("language")
        assert capability.applicable_count == 3
        assert capability.measured_coverage == 1.0

    def test_published_at_denominator_is_git_only(self, built):
        _, result = built
        capability = result.capabilities.filter_for("published_at")
        assert capability.applicable_count == 2  # chunk-git + sym-1
        assert capability.enabled is True

    def test_rerank_is_reported_as_enabled(self, built):
        """P5 交付了版本化重排档案，因此对外声明为启用（M1 判据）。"""
        _, result = built
        assert result.capabilities.rerank_enabled is True

    def test_vector_channel_is_not_claimed(self, built):
        _, result = built
        assert result.capabilities.supported_channels == ("keyword", "symbol")


class TestReleaseGate:
    def test_valid_git_chunk_and_symbol_satisfy_commit_time_gate(self, built):
        _, result = built
        codes = {item["code"] for item in result.blocking_issues}
        assert "missing_source_commit_committed_at" not in codes

    def test_missing_git_commit_time_still_blocks_the_release(
        self, knowledge_db, capabilities_config, tmp_path
    ):
        with sqlite3.connect(knowledge_db) as connection:
            connection.execute(
                "UPDATE documents SET source_commit_committed_at = NULL "
                "WHERE document_id = 'doc-git'"
            )
            connection.execute(
                "UPDATE source_snapshots SET source_commit_committed_at = NULL "
                "WHERE snapshot_id = 'snap-git'"
            )

        builder = IndexBuilder(
            capabilities_config,
            SOURCES,
            rules_fingerprint="fp-test",
        )
        result = builder.build(knowledge_db, str(tmp_path / "work"))
        issue = next(
            item
            for item in result.blocking_issues
            if item["code"] == "missing_source_commit_committed_at"
        )
        assert issue["count"] == 2  # chunk-git + sym-1

    def test_unresolved_external_link_blocks_the_release(self, built):
        _, result = built
        codes = {item["code"] for item in result.blocking_issues}
        assert "upstream_url_unresolved" in codes
        assert "missing_fetched_at" in codes
        assert "missing_manual_revision" not in codes
        assert result.validation_passed is False

    def test_unregistered_source_is_reported(self, built):
        _, result = built
        codes = {item["code"] for item in result.blocking_issues}
        assert "source_not_registered" in codes

    def test_issue_samples_are_bounded(self, built):
        _, result = built
        assert all(len(item["samples"]) <= 5 for item in result.blocking_issues)

    def test_manifest_records_the_gate_conclusion(self, built):
        _, result = built
        with open(os.path.join(result.directory, "manifest.json"), encoding="utf-8") as handle:
            manifest = json.load(handle)
        assert manifest["validation_passed"] is False
        assert manifest["knowledge_digest"] == result.knowledge_digest
        assert manifest["rules_fingerprint"] == "fp-test"
        assert manifest["index_builder_version"] == INDEX_BUILDER_VERSION
        assert manifest["search_contract_version"] == CONTRACT_VERSION


class TestDeterminism:
    def test_same_inputs_produce_the_same_release_id(
        self, knowledge_db, capabilities_config, tmp_path
    ):
        builder = IndexBuilder(capabilities_config, SOURCES, rules_fingerprint="fp-test")
        first = builder.build(knowledge_db, str(tmp_path / "w1"))
        second = builder.build(knowledge_db, str(tmp_path / "w2"))
        assert first.release_id == second.release_id
        assert first.capabilities.to_dict() == second.capabilities.to_dict()

    def test_search_contract_version_participates_in_release_id(
        self, capabilities_config, monkeypatch
    ):
        from arkts_wiki.service import contracts

        builder = IndexBuilder(capabilities_config, SOURCES, rules_fingerprint="fp-test")
        original = builder._derive_release_id("knowledge-digest")
        monkeypatch.setattr(contracts, "CONTRACT_VERSION", "search-contract-next")
        changed = builder._derive_release_id("knowledge-digest")
        assert changed != original


class TestRegistry:
    def test_failed_gate_cannot_be_activated(self, built, knowledge_db):
        _, result = built
        with SqliteKnowledgeStore(knowledge_db, create=False) as store:
            registry = ReleaseRegistry(store)
            registry.record(result)
            with pytest.raises(ConfigurationError, match="发布闸门"):
                registry.activate(result.release_id)
            assert registry.active_release() is None

    def test_activation_and_rollback_switch_the_pointer(self, built, knowledge_db):
        _, result = built
        with SqliteKnowledgeStore(knowledge_db, create=False) as store:
            registry = ReleaseRegistry(store)
            result.blocking_issues.clear()
            registry.record(result)
            registry.activate(result.release_id)
            assert registry.active_release() == result.release_id

            store.upsert(
                "index_releases",
                [{"release_id": "rel-next", "validation_passed": 1, "built_at": "z"}],
            )
            registry.activate("rel-next")
            assert registry.active_release() == "rel-next"
            assert registry.rollback() == result.release_id


class TestConfigGuards:
    def test_missing_core_filter_is_rejected(self, capabilities_config):
        broken = dict(
            capabilities_config,
            filters=[
                item for item in capabilities_config["filters"] if item["field"] != "platform"
            ],
        )
        with pytest.raises(ConfigurationError, match="核心过滤维度"):
            IndexBuilder(broken, SOURCES)

    def test_unknown_applicability_mode_is_rejected(self, capabilities_config):
        filters = [dict(item) for item in capabilities_config["filters"]]
        filters[0]["applicable_when"] = "whatever"
        with pytest.raises(ConfigurationError, match="适用性判定模式"):
            IndexBuilder(dict(capabilities_config, filters=filters), SOURCES)

    def test_platform_rule_cannot_invent_vocabulary(self, capabilities_config):
        rules = dict(capabilities_config["platform_applicability"])
        rules["dialect_map"] = dict(rules["dialect_map"], openharmony=["ios"])
        with pytest.raises(ConfigurationError, match="词表之外"):
            IndexBuilder(
                dict(capabilities_config, platform_applicability=rules), SOURCES
            )


def _facet_rows(directory: str) -> dict[tuple[str, str], dict]:
    connection = sqlite3.connect(os.path.join(directory, "facets.db"))
    try:
        cursor = connection.execute(f"SELECT * FROM {FACETS_TABLE}")
        columns = [item[0] for item in cursor.description]
        return {
            (row[0], row[1]): dict(zip(columns, row)) for row in cursor.fetchall()
        }
    finally:
        connection.close()
