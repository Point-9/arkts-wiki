from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

from arkts_wiki.cli import publish
from arkts_wiki.errors import ConfigurationError
from arkts_wiki.service.publication_worker import PublicationWorker


@dataclass
class _Job:
    job_id: str


class _Runner:
    def __init__(self, jobs=()) -> None:
        self.jobs = list(jobs)
        self.calls: list[str] = []

    def run_next(self, worker_id: str):
        self.calls.append(worker_id)
        return self.jobs.pop(0) if self.jobs else None


class _StoppingEvent:
    def __init__(self) -> None:
        self.stopped = False
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return self.stopped

    def set(self) -> None:
        self.stopped = True

    def wait(self, interval: float) -> bool:
        self.waits.append(interval)
        self.stopped = True
        return True


def test_run_once_delegates_exactly_one_durable_job():
    runner = _Runner([_Job("one"), _Job("two")])
    worker = PublicationWorker(runner, worker_id="worker-a")

    assert worker.run_once().job_id == "one"
    assert runner.calls == ["worker-a"]
    assert [job.job_id for job in runner.jobs] == ["two"]


def test_idle_poll_waits_on_injected_stop_event():
    runner = _Runner()
    stop = _StoppingEvent()
    worker = PublicationWorker(
        runner, worker_id="worker-a", poll_interval=0.25, stop_event=stop
    )

    assert worker.run() == 0
    assert runner.calls == ["worker-a"]
    assert stop.waits == [0.25]


def test_unexpected_crash_is_not_acknowledged_or_retried_in_memory():
    class CrashingRunner:
        calls = 0

        def run_next(self, worker_id: str):
            self.calls += 1
            raise RuntimeError("process-level failure")

    runner = CrashingRunner()
    worker = PublicationWorker(runner, worker_id="worker-a")

    with pytest.raises(RuntimeError, match="process-level failure"):
        worker.run()
    assert runner.calls == 1


def _status_db(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE publication_jobs("
            "job_id TEXT PRIMARY KEY,manual_document_id TEXT,status TEXT,"
            "retryable INTEGER,progress_json TEXT,created_at TEXT)"
        )
        connection.executemany(
            "INSERT INTO publication_jobs VALUES (?,?,?,?,?,?)",
            [
                ("job-new", "manual-a", "blocked", 0, '{"step":"gate"}', "2"),
                ("job-old", "manual-a", "failed", 1, "{}", "1"),
                ("job-other", "manual-b", "active", 0, "{}", "3"),
            ],
        )


def test_status_filters_by_job_and_manual_id(tmp_path, capsys):
    db = tmp_path / "control.db"
    _status_db(db)

    assert publish.main(["--db", str(db), "status", "--job", "job-new"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 1
    assert payload["jobs"][0]["status"] == "blocked"
    assert payload["jobs"][0]["progress"] == {"step": "gate"}
    assert payload["jobs"][0]["retryable"] is False

    assert (
        publish.main(["--db", str(db), "status", "--manual-id", "manual-a"])
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [job["job_id"] for job in payload["jobs"]] == ["job-new", "job-old"]


def test_status_unknown_exact_job_has_distinct_exit_code(tmp_path, capsys):
    db = tmp_path / "control.db"
    _status_db(db)

    assert publish.main(["--db", str(db), "status", "--job", "missing"]) == 4
    assert json.loads(capsys.readouterr().out) == {"jobs": [], "count": 0}


def test_active_embedder_refuses_missing_vector_assets(tmp_path, monkeypatch):
    directory = tmp_path / "releases" / "rel-parent"
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(
        json.dumps({"embedding_profile": {"embedding_model": "test/model"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(publish, "has_vector_assets", lambda _directory: False)

    with pytest.raises(ConfigurationError, match="require_vectors=True"):
        publish._active_embedder(str(tmp_path), "rel-parent")


def test_active_embedder_uses_frozen_parent_profile(tmp_path, monkeypatch):
    directory = tmp_path / "releases" / "rel-parent"
    directory.mkdir(parents=True)
    profile = {"embedding_model": "test/model", "dimension": 4, "input_chars": 64}
    (directory / "manifest.json").write_text(
        json.dumps({"embedding_profile": profile}), encoding="utf-8"
    )
    monkeypatch.setattr(publish, "has_vector_assets", lambda _directory: True)
    sentinel = object()
    seen = []

    def fake_load(value):
        seen.append(value)
        return sentinel

    monkeypatch.setattr(publish, "load_embedder", fake_load)

    assert publish._active_embedder(str(tmp_path), "rel-parent") is sentinel
    assert seen == [profile]
