from __future__ import annotations

import json
from types import SimpleNamespace

from arkts_wiki.cli import evaluate as evaluate_cli
from arkts_wiki.knowledge.store import SqliteKnowledgeStore


def _control_db(tmp_path, *, active_release: str, gap_notice: str) -> str:
    path = str(tmp_path / "control.db")
    with SqliteKnowledgeStore(path) as store:
        store.upsert(
            "index_releases",
            [
                {
                    "release_id": active_release,
                    "validation_passed": 1,
                    "is_active": 1,
                }
            ],
        )
        store.upsert(
            "source_gaps",
            [
                {
                    "gap_id": "gap-evaluate-control-boundary",
                    "user_facing_note": gap_notice,
                    "status": "open",
                    "opened_at": "2026-08-12T00:00:00+08:00",
                }
            ],
        )
        store.commit()
    return path


def _empty_report() -> dict:
    metrics = {
        "hit_at_1": None,
        "hit_at_3": None,
        "hit_at_5": None,
        "mrr": None,
        "source_traceable_rate": None,
    }
    return {
        "results": [],
        "per_set": {"runtime-boundary": dict(metrics)},
        "overall": dict(metrics),
    }


def test_evaluate_uses_active_managed_runtime_and_control_gap_notices(
    tmp_path, monkeypatch
):
    # The release value is deliberately derived from the test directory so the
    # assertion cannot accidentally pass because the CLI contains a fixed release.
    release_id = f"rel-{tmp_path.name}"
    gap_notice = "缺口提示只存在于控制库"
    control_db = _control_db(tmp_path, active_release=release_id, gap_notice=gap_notice)
    work = tmp_path / "work"
    runtime_db = work / "releases" / release_id / "knowledge.db"
    runtime_db.parent.mkdir(parents=True)
    runtime_db.write_bytes(b"managed runtime placeholder")
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    (eval_dir / "runtime.jsonl").write_text("{}\n", encoding="utf-8")
    output = tmp_path / "output"

    configs = SimpleNamespace(
        rules_fingerprint="rules-test",
        governance=SimpleNamespace(data={}),
        manifest_versions=lambda: {"retrieval": "test"},
    )
    case = SimpleNamespace(
        set_id="runtime-boundary", set_version="runtime-boundary-1.0.0"
    )
    service = SimpleNamespace(retrieval_profiles={"runtime": "managed"})
    opened: list[dict] = []
    evidence_paths: list[str] = []

    class Backend:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

        def release_info(self) -> dict:
            return {"index_release_id": release_id}

    backends: list[Backend] = []

    def open_search_service(**kwargs):
        opened.append(kwargs)
        backend = Backend()
        backends.append(backend)
        return service, backend

    def evidence_lookup(path: str):
        evidence_paths.append(path)
        return lambda _hit: ""

    monkeypatch.setattr(evaluate_cli, "ConfigBundle", lambda _path: configs)
    monkeypatch.setattr(evaluate_cli.evaluation, "load_cases", lambda _path: [case])
    monkeypatch.setattr(evaluate_cli, "open_search_service", open_search_service)
    monkeypatch.setattr(
        evaluate_cli.evaluation, "sqlite_evidence_lookup", evidence_lookup
    )
    monkeypatch.setattr(
        evaluate_cli.evaluation,
        "replay",
        lambda *_args, **_kwargs: _empty_report(),
    )

    assert (
        evaluate_cli.main(
            [
                "--db",
                control_db,
                "--work",
                str(work),
                "--eval-dir",
                str(eval_dir),
                "--out",
                str(output),
                "--compare-rerank",
            ]
        )
        == 0
    )

    assert len(opened) == 2
    assert all(call["db_path"] == str(runtime_db.resolve()) for call in opened)
    assert all(call["release_id"] == release_id for call in opened)
    assert all(call["gap_notices"] == (gap_notice,) for call in opened)
    assert evidence_paths == [str(runtime_db.resolve())]
    assert all(backend.closed for backend in backends)

    reports = list(output.glob("*/eval_report.json"))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    assert report["bound_release"] == {
        "index_release_id": release_id,
        "db_path": str(runtime_db.resolve()),
        "control_db_path": str((tmp_path / "control.db").resolve()),
        "runtime_db_path": str(runtime_db.resolve()),
        "rules_fingerprint": "rules-test",
        "rule_versions": {"retrieval": "test"},
    }


def test_explicit_release_selects_its_managed_db_over_active_release(tmp_path):
    active_release = f"rel-active-{tmp_path.name}"
    explicit_release = f"rel-explicit-{tmp_path.name}"
    control_db = _control_db(
        tmp_path,
        active_release=active_release,
        gap_notice="control-only notice",
    )
    work = tmp_path / "work"
    runtime_db = work / "releases" / explicit_release / "knowledge.db"
    runtime_db.parent.mkdir(parents=True)
    runtime_db.write_bytes(b"explicit managed runtime")

    binding = evaluate_cli._resolve_runtime_binding(
        control_db_path=control_db,
        work_root=str(work),
        release_id=explicit_release,
    )

    assert binding.release_id == explicit_release
    assert binding.control_db_path == str((tmp_path / "control.db").resolve())
    assert binding.runtime_db_path == str(runtime_db.resolve())


def test_legacy_release_without_managed_db_uses_control_db(tmp_path):
    release_id = f"rel-legacy-{tmp_path.name}"
    control_db = _control_db(
        tmp_path, active_release=release_id, gap_notice="legacy gap"
    )

    binding = evaluate_cli._resolve_runtime_binding(
        control_db_path=control_db,
        work_root=str(tmp_path / "work"),
        release_id=None,
    )

    assert binding.release_id == release_id
    assert binding.runtime_db_path == str((tmp_path / "control.db").resolve())
