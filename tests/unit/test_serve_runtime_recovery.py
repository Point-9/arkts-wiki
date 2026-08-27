from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from arkts_wiki.cli import serve as serve_cli
from arkts_wiki.cli.serve import _preflight_release, _select_boot_release
from arkts_wiki.errors import ConfigurationError
from arkts_wiki.knowledge.store import SqliteKnowledgeStore


def _write_json(path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _control_db_with_open_gap(tmp_path, note: str) -> str:
    db_path = str(tmp_path / "control.db")
    with SqliteKnowledgeStore(db_path) as store:
        store.upsert(
            "source_gaps",
            [
                {
                    "gap_id": "gap-managed-runtime",
                    "user_facing_note": note,
                    "status": "open",
                    "opened_at": "2026-08-11T00:00:00+08:00",
                }
            ],
        )
        store.commit()
    return db_path


def _empty_runtime_db(path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE documents(document_id TEXT PRIMARY KEY)")


def _assert_runtime_has_no_source_gaps(path) -> None:
    with sqlite3.connect(path) as connection:
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='source_gaps'"
        ).fetchall()
    assert tables == []


def test_initial_managed_runtime_injects_gap_notices_from_control_db(
    tmp_path, monkeypatch
):
    note = "managed 正式投影不携带控制表"
    control_db = _control_db_with_open_gap(tmp_path, note)
    work = tmp_path / "work"
    runtime_db = work / "releases" / "rel-managed" / "knowledge.db"
    _empty_runtime_db(runtime_db)
    _assert_runtime_has_no_source_gaps(runtime_db)

    captured: dict = {}

    class SearchOpened(RuntimeError):
        pass

    def stop_after_search_open(**kwargs):
        captured.update(kwargs)
        raise SearchOpened

    monkeypatch.setenv(
        "ARKTS_WIKI_ADMIN_PASSWORD_HASH", "$arkts-scrypt$test-placeholder"
    )
    monkeypatch.setattr(serve_cli, "ConfigBundle", lambda _path: object())
    monkeypatch.setattr(
        serve_cli,
        "_select_boot_release",
        lambda *_args, **_kwargs: "rel-managed",
    )
    monkeypatch.setattr(serve_cli, "open_search_service", stop_after_search_open)

    with pytest.raises(SearchOpened):
        serve_cli.build_app(control_db, str(work), "unused")

    assert captured["db_path"] == str(runtime_db.resolve())
    assert captured["release_id"] == "rel-managed"
    assert captured["gap_notices"] == (note,)


def test_candidate_runtime_injects_gap_notices_from_control_db(
    tmp_path, monkeypatch
):
    note = "候选 RuntimeBundle 复用控制库缺口提示"
    control_db = _control_db_with_open_gap(tmp_path, note)
    work = tmp_path / "work"
    bundle = work / "releases" / "rel-candidate"
    runtime_db = bundle / "knowledge.db"
    _empty_runtime_db(runtime_db)
    _assert_runtime_has_no_source_gaps(runtime_db)
    _write_json(
        bundle / "manifest.json",
        {"release_id": "rel-candidate", "validation_passed": True},
    )

    captured: dict = {}

    class SearchOpened(RuntimeError):
        pass

    def stop_after_search_open(**kwargs):
        captured.update(kwargs)
        raise SearchOpened

    monkeypatch.setattr(serve_cli, "open_search_service", stop_after_search_open)

    with pytest.raises(SearchOpened):
        serve_cli._open_runtime_bundle(
            object(),
            str(work),
            str(bundle),
            "rel-candidate",
            control_db_path=control_db,
            with_ai=False,
        )

    assert captured["db_path"] == str(runtime_db)
    assert captured["release_id"] == "rel-candidate"
    assert captured["gap_notices"] == (note,)


def test_startup_recovers_parent_when_active_managed_bundle_is_incomplete(tmp_path):
    work = tmp_path / "work"
    old_dir = work / "releases" / "rel-old"
    bad_dir = work / "releases" / "rel-bad"
    _write_json(
        old_dir / "manifest.json",
        {"release_id": "rel-old", "validation_passed": False},
    )
    _write_json(
        bad_dir / "manifest.json",
        {
            "release_id": "rel-bad",
            "publication_job_id": "job-bad",
            "knowledge_db": "knowledge.db",
            "validation_passed": True,
            "build_ok": True,
            "quality_ok": True,
            "publishable": True,
            "assets": {
                "knowledge.db": {
                    "path": "knowledge.db",
                    "size": 10,
                    "sha256": "missing",
                }
            },
        },
    )
    db_path = str(tmp_path / "control.db")
    with SqliteKnowledgeStore(db_path) as store:
        store.upsert(
            "index_releases",
            [
                {"release_id": "rel-old", "is_active": 0, "validation_passed": 0},
                {
                    "release_id": "rel-bad",
                    "parent_release_id": "rel-old",
                    "is_active": 1,
                    "validation_passed": 1,
                },
            ],
        )
        store.commit()

    selected = _select_boot_release(db_path, str(work), explicit_release=None)
    assert selected == "rel-old"
    with SqliteKnowledgeStore(db_path, create=False) as store:
        assert store.fetch(
            "SELECT release_id FROM index_releases WHERE is_active=1"
        ) == [("rel-old",)]
        assert store.fetch(
            "SELECT action FROM audit_events WHERE object_id='rel-old'"
        ) == [("release.recovered",)]


def test_explicit_incomplete_release_is_rejected_without_pointer_fallback(tmp_path):
    directory = tmp_path / "work" / "releases" / "rel-bad"
    _write_json(
        directory / "manifest.json",
        {
            "release_id": "rel-bad",
            "publication_job_id": "job-bad",
            "validation_passed": True,
            "build_ok": True,
            "quality_ok": True,
            "publishable": True,
            "assets": {},
        },
    )
    with pytest.raises(ConfigurationError, match="knowledge.db"):
        _preflight_release(str(tmp_path / "work"), "rel-bad")


def test_complete_managed_bundle_passes_checksum_preflight(tmp_path):
    directory = tmp_path / "work" / "releases" / "rel-good"
    directory.mkdir(parents=True)
    data = b"consistent knowledge snapshot"
    (directory / "knowledge.db").write_bytes(data)
    _write_json(
        directory / "manifest.json",
        {
            "release_id": "rel-good",
            "publication_job_id": "job-good",
            "knowledge_db": "knowledge.db",
            "validation_passed": True,
            "build_ok": True,
            "quality_ok": True,
            "publishable": True,
            "assets": {
                "knowledge.db": {
                    "path": "knowledge.db",
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            },
        },
    )
    _preflight_release(str(tmp_path / "work"), "rel-good")
