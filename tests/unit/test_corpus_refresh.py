"""Full Chinese corpus refresh is exact, strict, and provenance-complete."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.errors import ConfigurationError
from arkts_wiki.ingest.corpus_refresh import (
    CORPUS_INGEST_PROFILE_VERSION,
    CorpusRefreshError,
    _path_digest,
    _validate_profile,
    refresh_managed_candidate,
)
from arkts_wiki.ingest.node_service import NodeParserService, NodeServiceUnavailable
from arkts_wiki.ingest.pipeline import IngestPipeline
from tests.fixtures.config_fixture import CONFIG_DIR, copy_configs

TARGET_REPO = "official/openharmony_gitcode/docs"
TARGET_REMOTE = "https://gitcode.com/openharmony/docs.git"
PRODUCTION_COMMIT = "189e0f2ddb93682c9e9d3e493007d35e35d105dd"
PRODUCTION_DOCUMENTS = 9247
PRODUCTION_PATH_DIGEST = (
    "30029e98e3eb33393291143be0f026f237fdaeb4b80396c696ef11080f08e52a"
)
DOCUMENT_SCOPES = ["zh-cn/**/*.md", "zh-cn/**/*.markdown"]

FIXTURE_DOCUMENTS = frozenset(
    {
        "zh-cn/application-dev/ui/ui-js-components-button.md",
        "zh-cn/application-dev/web/app-takeovers-web-media.md",
        "zh-cn/device-dev/reference/hdi-apis/Readme-CN.md",
        "zh-cn/root.markdown",
    }
)


@dataclass(frozen=True, slots=True)
class CorpusGitFixture:
    mirror_root: Path
    data_root: Path
    commit: str
    document_paths: frozenset[str]


def _git(repository: Path, *arguments: str) -> str:
    process = subprocess.run(
        [
            "git",
            "-c",
            "user.name=corpus-fixture",
            "-c",
            "user.email=corpus-fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.autocrlf=false",
            "-c",
            "gc.auto=0",
            "-C",
            str(repository),
            *arguments,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if process.returncode:
        raise RuntimeError(
            f"git {' '.join(arguments[:3])} failed: {process.stderr.strip()}"
        )
    return process.stdout


def _write_text(root: Path, relative_path: str, body: str) -> None:
    target = root.joinpath(*relative_path.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8", newline="\n")


@pytest.fixture()
def corpus_git(tmp_path) -> CorpusGitFixture:
    source = tmp_path / "source"
    source.mkdir()
    try:
        _git(source, "init", "--quiet", "--initial-branch=main")
    except (FileNotFoundError, RuntimeError) as exc:
        pytest.skip(f"git fixture is unavailable: {exc}")

    for index, path in enumerate(sorted(FIXTURE_DOCUMENTS), start=1):
        _write_text(
            source,
            path,
            f"# Fixture document {index}\n\n"
            f"Searchable fixture body for exact corpus path {path}.\n",
        )
    _write_text(
        source,
        "en/application-dev/web/ignored.md",
        "# English document\n\nThis must remain outside the Chinese corpus.\n",
    )
    image = source / "zh-cn" / "application-dev" / "web" / "figures" / "ignored.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"not-a-real-image")
    _write_text(
        source,
        "zh-cn/application-dev/web/ignored.txt",
        "This non-Markdown file must not become a document.\n",
    )

    _git(source, "add", "-A")
    _git(source, "commit", "--quiet", "-m", "frozen corpus fixture")
    commit = _git(source, "rev-parse", "HEAD").strip()

    mirror_root = tmp_path / "mirrors"
    mirror = mirror_root / "official" / "openharmony_gitcode" / "docs.git"
    mirror.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "--quiet", "--bare", str(source), str(mirror))
    return CorpusGitFixture(
        mirror_root=mirror_root,
        data_root=tmp_path / "data",
        commit=commit,
        document_paths=FIXTURE_DOCUMENTS,
    )


def _load_repository_json(name: str) -> dict[str, Any]:
    with open(os.path.join(CONFIG_DIR, name), encoding="utf-8") as handle:
        return json.load(handle)


def _fixture_configs(
    root: Path,
    fixture: CorpusGitFixture,
    *,
    expected_documents: int | None = None,
    expected_digest: str | None = None,
) -> ConfigBundle:
    config_dir = root / "config"
    copy_configs(
        str(config_dir),
        skip=("corpus_ingest.json", "corpus_profile.json"),
    )

    corpus_profile = _load_repository_json("corpus_profile.json")
    corpus_profile["primary_documents"]["source_commit"] = fixture.commit
    (config_dir / "corpus_profile.json").write_text(
        json.dumps(corpus_profile, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    corpus_ingest = _load_repository_json("corpus_ingest.json")
    corpus_ingest["expected_documents"] = (
        len(fixture.document_paths)
        if expected_documents is None
        else expected_documents
    )
    corpus_ingest["expected_document_paths_sha256"] = (
        _path_digest(set(fixture.document_paths))
        if expected_digest is None
        else expected_digest
    )
    source = corpus_ingest["git_sources"][0]
    source["ref"] = fixture.commit
    (config_dir / "corpus_ingest.json").write_text(
        json.dumps(corpus_ingest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return ConfigBundle(str(config_dir))


@pytest.fixture()
def markdown_only(monkeypatch):
    """The corpus fixture has no declarations, so Node must not be required."""

    def unavailable(_service: NodeParserService):
        raise NodeServiceUnavailable("disabled by corpus refresh unit test")

    monkeypatch.setattr(NodeParserService, "handshake", property(unavailable))


def test_repository_profile_freezes_the_verified_inventory():
    configs = ConfigBundle(CONFIG_DIR)
    profile = configs.corpus_ingest.data
    source = profile["git_sources"][0]

    assert configs.corpus_ingest.version == CORPUS_INGEST_PROFILE_VERSION
    assert profile["apply_document_exclusions"] is False
    assert profile["expected_documents"] == PRODUCTION_DOCUMENTS
    assert profile["expected_document_paths_sha256"] == PRODUCTION_PATH_DIGEST
    assert profile["file_sources"] == []
    assert source["repo_path"] == TARGET_REPO
    assert source["ref"] == PRODUCTION_COMMIT
    assert source["ref"] == configs.corpus.data["primary_documents"]["source_commit"]
    assert source["remote"] == TARGET_REMOTE
    assert source["path_scopes"] == DOCUMENT_SCOPES


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("apply_document_exclusions", True),
        ("expected_document_paths_sha256", "A" * 64),
    ],
)
def test_profile_rejects_unsafe_or_unverifiable_settings(field, value):
    configs = ConfigBundle(CONFIG_DIR)
    profile = copy.deepcopy(configs.corpus_ingest.data)
    profile[field] = value

    with pytest.raises(ConfigurationError):
        _validate_profile(profile, configs.corpus.data)


def test_profile_rejects_scope_drift():
    configs = ConfigBundle(CONFIG_DIR)
    profile = copy.deepcopy(configs.corpus_ingest.data)
    profile["git_sources"][0]["path_scopes"] = ["zh-cn/**"]

    with pytest.raises(ConfigurationError):
        _validate_profile(profile, configs.corpus.data)


def test_refresh_ingests_exact_chinese_markdown_inventory(
    tmp_path,
    corpus_git,
    markdown_only,
    monkeypatch,
):
    configs = _fixture_configs(tmp_path / "runtime", corpus_git)
    db_path = tmp_path / "candidate.db"
    work_root = tmp_path / "refresh-work"
    exclusions_seen: list[dict[str, dict]] = []
    original_run = IngestPipeline.run

    def capture_exclusions(self, *args, **kwargs):
        exclusions_seen.append(kwargs.get("document_exclusions"))
        return original_run(self, *args, **kwargs)

    monkeypatch.setattr(IngestPipeline, "run", capture_exclusions)

    report = refresh_managed_candidate(
        configs,
        db_path=str(db_path),
        mirror_root=str(corpus_git.mirror_root),
        data_root=str(corpus_git.data_root),
        work_root=str(work_root),
    )

    assert report.source_commit == corpus_git.commit
    assert report.expected_documents == len(corpus_git.document_paths)
    assert report.included_documents == len(corpus_git.document_paths)
    assert report.parsed_documents == len(corpus_git.document_paths)
    assert report.database_documents == len(corpus_git.document_paths)
    assert report.document_paths_sha256 == _path_digest(set(corpus_git.document_paths))
    assert report.parsed_sections >= len(corpus_git.document_paths)
    assert report.parsed_chunks >= len(corpus_git.document_paths)
    assert report.exclusions_applied is False
    assert exclusions_seen == [{}]
    assert report.failures == report.deferred == report.unrouted == 0
    assert report.upstream_unresolved == report.provenance_incomplete == 0

    connection = sqlite3.connect(db_path)
    try:
        rows = connection.execute(
            "SELECT file_path,upstream_url,upstream_url_status,source_commit,"
            "source_commit_committed_at,fetched_at FROM documents ORDER BY file_path"
        ).fetchall()
        snapshot = connection.execute(
            "SELECT source_commit,source_commit_committed_at,fetched_at,remote "
            "FROM source_snapshots"
        ).fetchone()
        decisions = dict(
            connection.execute(
                "SELECT file_path,decision FROM file_revisions ORDER BY file_path"
            ).fetchall()
        )
    finally:
        connection.close()

    assert {row[0] for row in rows} == corpus_git.document_paths
    for path, upstream_url, status, commit, committed_at, fetched_at in rows:
        assert upstream_url == (
            f"https://gitcode.com/openharmony/docs/blob/{corpus_git.commit}/{path}"
        )
        assert status == "resolved"
        assert commit == corpus_git.commit
        assert committed_at
        assert fetched_at == "2026-08-06T17:37:53+08:00"
    assert snapshot == (
        corpus_git.commit,
        snapshot[1],
        "2026-08-06T17:37:53+08:00",
        TARGET_REMOTE,
    )
    assert snapshot[1]
    assert all(decisions[path] == "included" for path in corpus_git.document_paths)
    assert decisions["en/application-dev/web/ignored.md"] == "excluded"
    assert decisions["zh-cn/application-dev/web/figures/ignored.png"] == "excluded"
    assert decisions["zh-cn/application-dev/web/ignored.txt"] == "excluded"

    with (work_root / "corpus_refresh_ingest_report.json").open(
        encoding="utf-8"
    ) as handle:
        run_report = json.load(handle)
    assert run_report["ok"] is True
    assert run_report["counts"]["documents"] == len(corpus_git.document_paths)


def test_refresh_rejects_a_count_mismatch(
    tmp_path,
    corpus_git,
    markdown_only,
):
    configs = _fixture_configs(
        tmp_path / "count-config",
        corpus_git,
        expected_documents=len(corpus_git.document_paths) + 1,
    )

    with pytest.raises(CorpusRefreshError) as captured:
        refresh_managed_candidate(
            configs,
            db_path=str(tmp_path / "count-candidate.db"),
            mirror_root=str(corpus_git.mirror_root),
            data_root=str(corpus_git.data_root),
            work_root=str(tmp_path / "count-work"),
        )

    assert captured.value.code == "strict_ingest_gate_failed"
    failures = captured.value.context["failures"]
    assert failures["included_document_count"] == len(corpus_git.document_paths)
    assert failures["parsed_document_count"] == len(corpus_git.document_paths)


def test_refresh_replaces_stale_search_artifacts(
    tmp_path,
    corpus_git,
    markdown_only,
):
    configs = _fixture_configs(tmp_path / "replacement-config", corpus_git)
    db_path = tmp_path / "replacement-candidate.db"
    refresh_managed_candidate(
        configs,
        db_path=str(db_path),
        mirror_root=str(corpus_git.mirror_root),
        data_root=str(corpus_git.data_root),
        work_root=str(tmp_path / "first-refresh-work"),
    )

    connection = sqlite3.connect(db_path)
    try:
        document_id, revision_id = connection.execute(
            "SELECT document_id,revision_id FROM documents ORDER BY document_id LIMIT 1"
        ).fetchone()
        connection.execute(
            "INSERT INTO chunks(chunk_id,document_id,revision_id,chunk_index,text,"
            "embed_text,content_hash,snapshot_url) VALUES (?,?,?,?,?,?,?,?)",
            (
                "stale-refresh-chunk",
                document_id,
                revision_id,
                999,
                "stale searchable text",
                "stale searchable text",
                "stale-content-hash",
                "/v1/chunks/stale-refresh-chunk",
            ),
        )
        connection.execute(
            "INSERT INTO chunks_fts(chunk_id,embed_text) VALUES (?,?)",
            ("stale-refresh-chunk", "stale searchable text"),
        )
        connection.execute(
            "INSERT INTO sections(section_id,document_id,revision_id,title,level) "
            "VALUES (?,?,?,?,?)",
            ("stale-refresh-section", document_id, revision_id, "stale", 9),
        )
        connection.execute(
            "INSERT INTO relations(relation_id,kind,source,target) VALUES (?,?,?,?)",
            (
                "stale-refresh-relation",
                "documented_by",
                "stale-refresh-chunk",
                "unrelated-target",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    report = refresh_managed_candidate(
        configs,
        db_path=str(db_path),
        mirror_root=str(corpus_git.mirror_root),
        data_root=str(corpus_git.data_root),
        work_root=str(tmp_path / "second-refresh-work"),
    )

    assert report.replaced_documents == len(corpus_git.document_paths)
    assert report.removed_chunks >= 1
    assert report.removed_sections >= 1
    assert report.removed_relations >= 1
    connection = sqlite3.connect(db_path)
    try:
        for table, key in (
            ("chunks", "chunk_id"),
            ("chunks_fts", "chunk_id"),
            ("sections", "section_id"),
            ("relations", "relation_id"),
        ):
            assert connection.execute(
                f"SELECT count(*) FROM {table} WHERE {key} LIKE 'stale-refresh-%'"
            ).fetchone() == (0,)
    finally:
        connection.close()


def test_refresh_rejects_a_same_count_path_digest_mismatch(
    tmp_path,
    corpus_git,
    markdown_only,
):
    configs = _fixture_configs(
        tmp_path / "digest-config",
        corpus_git,
        expected_digest="0" * 64,
    )

    with pytest.raises(CorpusRefreshError) as captured:
        refresh_managed_candidate(
            configs,
            db_path=str(tmp_path / "digest-candidate.db"),
            mirror_root=str(corpus_git.mirror_root),
            data_root=str(corpus_git.data_root),
            work_root=str(tmp_path / "digest-work"),
        )

    assert captured.value.code == "strict_ingest_gate_failed"
    assert captured.value.context["failures"] == {
        "included_document_paths_digest": 1
    }
