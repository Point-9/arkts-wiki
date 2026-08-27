"""冻结证据 provenance 修复的隔离回归测试。

所有 Git mirror、snapshot、原文件和 SQLite 数据库都在 ``tmp_path``
生成；测试不会打开项目的 ``work/knowledge.db``。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

from arkts_wiki.cli.repair_provenance import main as repair_main
from arkts_wiki.knowledge.provenance_repair import (
    ProvenanceRepairError,
    inspect_provenance_repair,
    repair_provenance,
)
from arkts_wiki.knowledge.store import SqliteKnowledgeStore

GIT_REPO = "official/demo/docs"
FILE_REPO = "official/spec/1.0"
GIT_SNAPSHOT = "demo__snapshot"
FILE_SNAPSHOT = "spec__snapshot"
COMMITTED_AT = "2026-01-02T03:04:05+00:00"
FETCHED_AT = "2026-01-03T04:05:06+00:00"
RELEASE_URL = "https://gitee.com/openharmony/demo/releases/tag/spec-1.0"
PDF_NAME = "ArkTS 规范.pdf"


def _run(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    completed = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return completed.stdout.strip()


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _manifest_digest(rows: list[dict[str, object]]) -> str:
    digest = hashlib.sha256()
    for row in rows:
        if row["decision"] == "included":
            digest.update(f"{row['path']}\0{row['blob_oid']}\n".encode())
    return digest.hexdigest()


def _write_snapshot(root: Path, payload: dict, rows: list[dict[str, object]]) -> None:
    directory = root / payload["snapshot_id"]
    directory.mkdir(parents=True)
    (directory / "snapshot.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (directory / "files.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


@pytest.fixture()
def repair_fixture(tmp_path: Path) -> dict[str, Path | str]:
    git_work = tmp_path / "git-work"
    git_work.mkdir()
    _run("git", "init", "--initial-branch=main", cwd=git_work)
    _run("git", "config", "user.name", "Fixture", cwd=git_work)
    _run("git", "config", "user.email", "fixture@example.invalid", cwd=git_work)
    (git_work / "guide.md").write_text("# Guide\n\n正文\n", encoding="utf-8")
    _run("git", "add", "guide.md", cwd=git_work)
    commit_env = dict(os.environ)
    commit_env.update(
        {"GIT_AUTHOR_DATE": COMMITTED_AT, "GIT_COMMITTER_DATE": COMMITTED_AT}
    )
    _run("git", "commit", "-m", "fixture", cwd=git_work, env=commit_env)
    commit = _run("git", "rev-parse", "HEAD", cwd=git_work)
    blob_oid = _run("git", "rev-parse", "HEAD:guide.md", cwd=git_work)

    mirrors = tmp_path / "mirrors"
    mirror = mirrors.joinpath(*GIT_REPO.split("/")).with_suffix(".git")
    mirror.parent.mkdir(parents=True)
    _run("git", "clone", "--bare", str(git_work), str(mirror))
    _run(
        "git",
        "config",
        "remote.origin.url",
        "https://gitee.com/example/docs.git",
        cwd=mirror,
    )

    data_root = tmp_path / "data"
    pdf_root = data_root.joinpath(*FILE_REPO.split("/"))
    pdf_root.mkdir(parents=True)
    pdf_bytes = b"%PDF-1.4\nfixture\n%%EOF\n"
    (pdf_root / PDF_NAME).write_bytes(pdf_bytes)
    pdf_sha = _sha256(pdf_bytes)

    config = {
        "schema_version": 1,
        "set_id": "provenance-fixture",
        "git_sources": [{"id": "demo", "repo_path": GIT_REPO}],
        "file_sources": [
            {
                "id": "spec",
                "root_path": FILE_REPO,
                "source_kind": "file_external",
                "upstream_url": RELEASE_URL,
                "upstream_url_status": "resolved",
                "release_assets": {PDF_NAME: pdf_sha},
            }
        ],
    }
    config_path = tmp_path / "sources.json"
    config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

    snapshots = tmp_path / "snapshots"
    git_rows = [
        {
            "path": "guide.md",
            "decision": "included",
            "blob_oid": blob_oid,
            "size": 16,
        }
    ]
    git_digest = _manifest_digest(git_rows)
    _write_snapshot(
        snapshots,
        {
            "schema_version": 1,
            "snapshot_id": GIT_SNAPSHOT,
            "source_id": "demo",
            "repo_path": GIT_REPO,
            "source_kind": "git",
            "commit": commit,
            "content_digest": git_digest,
            "included_manifest_digest": git_digest,
            "source_commit_committed_at": COMMITTED_AT,
            "created_at": FETCHED_AT,
            "counts": {"included": 1},
        },
        git_rows,
    )
    file_rows = [
        {
            "path": PDF_NAME,
            "decision": "included",
            "blob_oid": pdf_sha,
            "size": len(pdf_bytes),
        }
    ]
    file_digest = _manifest_digest(file_rows)
    _write_snapshot(
        snapshots,
        {
            "schema_version": 1,
            "snapshot_id": FILE_SNAPSHOT,
            "source_id": "spec",
            "repo_path": FILE_REPO,
            "source_kind": "file",
            "commit": None,
            "source_commit_committed_at": None,
            "content_digest": file_digest,
            "included_manifest_digest": file_digest,
            "created_at": FETCHED_AT,
            "counts": {"included": 1},
        },
        file_rows,
    )

    db_path = tmp_path / "knowledge.db"
    with SqliteKnowledgeStore(str(db_path), create=True) as store:
        store.upsert(
            "source_snapshots",
            [
                {
                    "snapshot_id": GIT_SNAPSHOT,
                    "source_id": "demo",
                    "repo_path": GIT_REPO,
                    "source_kind": "git",
                },
                {
                    "snapshot_id": FILE_SNAPSHOT,
                    "source_id": "spec",
                    "repo_path": FILE_REPO,
                    "source_kind": "file",
                },
            ],
        )
        store.upsert(
            "documents",
            [
                {
                    "document_id": "doc-git",
                    "revision_id": "rev-git",
                    "repo_path": GIT_REPO,
                    "file_path": "guide.md",
                    "title": "Guide",
                    "raw_hash": "raw-git",
                    "normalized_hash": "normalized-git",
                    "snapshot_url": "/documents/doc-git",
                    "upstream_url_status": "missing",
                },
                {
                    "document_id": "doc-file",
                    "revision_id": "rev-file",
                    "repo_path": FILE_REPO,
                    "file_path": PDF_NAME,
                    "title": "Specification",
                    "raw_hash": "raw-file",
                    "normalized_hash": "normalized-file",
                    "snapshot_url": "/documents/doc-file",
                    "upstream_url_status": "pending_admin",
                },
            ],
        )
        store.upsert(
            "chunks",
            [
                {
                    "chunk_id": "chunk-git",
                    "document_id": "doc-git",
                    "revision_id": "rev-git",
                    "text": "不得改写的正文",
                    "embed_text": "不得改写的正文 + context",
                    "content_hash": "chunk-content",
                    "snapshot_url": "/chunks/chunk-git",
                }
            ],
        )
        store.upsert(
            "symbols",
            [
                {
                    "symbol_id": "symbol-git",
                    "repo_path": GIT_REPO,
                    "file_path": "guide.md",
                    "name": "GuideSymbol",
                    "qualified_name": "demo.GuideSymbol",
                    "signature": "GuideSymbol(): void",
                    "description": "符号正文",
                    "snapshot_url": "/symbols/symbol-git",
                }
            ],
        )
        store.commit()

    return {
        "db": db_path,
        "config": config_path,
        "snapshots": snapshots,
        "mirrors": mirrors,
        "data": data_root,
        "backup": tmp_path / "backups",
        "commit": commit,
        "pdf_sha": pdf_sha,
        "pdf": pdf_root / PDF_NAME,
    }


def _kwargs(fixture: dict[str, Path | str]) -> dict[str, str]:
    return {
        "sources_path": str(fixture["config"]),
        "snapshots_root": str(fixture["snapshots"]),
        "mirrors_root": str(fixture["mirrors"]),
        "data_root": str(fixture["data"]),
    }


def _file_hash(path: Path) -> str:
    return _sha256(path.read_bytes())


def test_default_cli_and_inspection_are_read_only(
    repair_fixture: dict[str, Path | str], capsys: pytest.CaptureFixture[str]
) -> None:
    db = Path(repair_fixture["db"])
    before = _file_hash(db)
    report = inspect_provenance_repair(str(db), **_kwargs(repair_fixture))
    assert report.dry_run is True
    assert report.required is True
    assert report.applied is False
    assert _file_hash(db) == before

    result = repair_main(
        [
            "--db",
            str(db),
            "--sources",
            str(repair_fixture["config"]),
            "--snapshots",
            str(repair_fixture["snapshots"]),
            "--mirrors",
            str(repair_fixture["mirrors"]),
            "--data-root",
            str(repair_fixture["data"]),
            "--backup-dir",
            str(repair_fixture["backup"]),
        ]
    )
    assert result == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert _file_hash(db) == before
    assert not Path(repair_fixture["backup"]).exists()


def test_apply_is_audited_content_preserving_and_idempotent(
    repair_fixture: dict[str, Path | str],
) -> None:
    db = str(repair_fixture["db"])
    before = (
        sqlite3.connect(db)
        .execute(
            "SELECT document_id,revision_id,title,raw_hash,normalized_hash,snapshot_url "
            "FROM documents ORDER BY document_id"
        )
        .fetchall()
    )
    first = repair_provenance(
        db,
        **_kwargs(repair_fixture),
        backup_dir=str(repair_fixture["backup"]),
        actor="admin:test",
    )
    assert first.applied is True
    assert Path(first.backup_path or "").is_file()
    assert first.immutable_digest_before == first.immutable_digest_after

    connection = sqlite3.connect(db)
    try:
        after = connection.execute(
            "SELECT document_id,revision_id,title,raw_hash,normalized_hash,snapshot_url "
            "FROM documents ORDER BY document_id"
        ).fetchall()
        assert after == before
        assert connection.execute(
            "SELECT text,embed_text,content_hash FROM chunks WHERE chunk_id='chunk-git'"
        ).fetchone() == (
            "不得改写的正文",
            "不得改写的正文 + context",
            "chunk-content",
        )
        git = connection.execute(
            "SELECT snapshot_id,upstream_url,source_commit,fetched_at "
            "FROM documents WHERE document_id='doc-git'"
        ).fetchone()
        assert git == (
            GIT_SNAPSHOT,
            f"https://gitee.com/example/docs/blob/{repair_fixture['commit']}/guide.md",
            repair_fixture["commit"],
            FETCHED_AT,
        )
        external = connection.execute(
            "SELECT snapshot_id,upstream_url,source_commit,fetched_at "
            "FROM documents WHERE document_id='doc-file'"
        ).fetchone()
        encoded_name = quote(PDF_NAME, safe="@._-~")
        assert external == (
            FILE_SNAPSHOT,
            "https://gitee.com/openharmony/demo/releases/download/spec-1.0/"
            + encoded_name,
            None,
            FETCHED_AT,
        )
        assert connection.execute(
            "SELECT source_kind,remote FROM source_snapshots WHERE snapshot_id=?",
            (FILE_SNAPSHOT,),
        ).fetchone() == ("file_external", RELEASE_URL)
        audit = connection.execute(
            "SELECT action,after_json FROM audit_events"
        ).fetchone()
        assert audit[0] == "knowledge.provenance_repaired"
        assert json.loads(audit[1])["verified_file_assets_sha256"]["spec"] == {
            PDF_NAME: repair_fixture["pdf_sha"]
        }
    finally:
        connection.close()

    backups_before = list(Path(repair_fixture["backup"]).glob("*.db"))
    second = repair_provenance(
        db,
        **_kwargs(repair_fixture),
        backup_dir=str(repair_fixture["backup"]),
        actor="admin:test",
    )
    assert second.required is False
    assert second.applied is False
    assert second.backup_path is None
    assert list(Path(repair_fixture["backup"]).glob("*.db")) == backups_before
    with sqlite3.connect(db) as connection:
        assert (
            connection.execute("SELECT count(*) FROM audit_events").fetchone()[0] == 1
        )


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("conflict", "provenance_conflict"),
        ("unknown", "unknown_external_source"),
        ("asset_bytes", "file_asset_content_conflict"),
    ],
)
def test_unknown_or_conflicting_facts_are_rejected_without_writes(
    repair_fixture: dict[str, Path | str], mutation: str, expected_code: str
) -> None:
    db = Path(repair_fixture["db"])
    if mutation == "conflict":
        with sqlite3.connect(db) as connection:
            connection.execute(
                "UPDATE documents SET source_commit='deadbeef' WHERE document_id='doc-git'"
            )
    elif mutation == "unknown":
        with sqlite3.connect(db) as connection:
            connection.execute(
                "INSERT INTO documents(document_id,revision_id,repo_path,file_path,title,"
                "snapshot_url) VALUES ('doc-unknown','rev-unknown','official/unknown',"
                "'unknown.md','Unknown','/documents/doc-unknown')"
            )
    else:
        Path(repair_fixture["pdf"]).write_bytes(b"tampered")
    before = _file_hash(db)

    with pytest.raises(ProvenanceRepairError) as captured:
        inspect_provenance_repair(str(db), **_kwargs(repair_fixture))
    assert captured.value.code == expected_code
    assert _file_hash(db) == before
    with sqlite3.connect(db) as connection:
        assert (
            connection.execute("SELECT count(*) FROM audit_events").fetchone()[0] == 0
        )
