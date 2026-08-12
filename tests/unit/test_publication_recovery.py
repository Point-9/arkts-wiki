"""Publication snapshot preflight and post-commit crash recovery."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.manual import ManualDocumentService
from arkts_wiki.service.publication import PublicationService
from tests.unit.test_publication import BODY, _builder, _enqueue, _service


class SimulatedProcessCrash(BaseException):
    """Escape the worker's Exception handler like an abrupt process death."""


@pytest.fixture(scope="module")
def config():
    return ConfigBundle("config")


@pytest.fixture()
def authoring(tmp_path, config):
    path = str(tmp_path / "knowledge.db")
    store = SqliteKnowledgeStore(path)
    manual = ManualDocumentService(
        store, config.chunking.data, work_root=str(tmp_path / "work")
    )
    draft = manual.upload(
        space="internal",
        path="guides/publication-recovery.md",
        content=BODY.encode("utf-8"),
        metadata={
            "title": "人工发布恢复测试",
            "source_kind": "manual_internal",
            "author": "alice",
            "platforms": ["openharmony"],
            "api_levels": [18],
            "language": "zh-CN",
            "doc_type": "explanation",
            "authorization": "approved",
            "edited_at": "2026-08-11T09:00:00+08:00",
        },
        uploaded_by="alice",
    )
    manual.submit_for_review(draft.manual_document_id, actor="alice")
    try:
        yield {
            "path": path,
            "store": store,
            "manual": manual,
            "draft": draft,
            "work": str(tmp_path / "work"),
        }
    finally:
        store.close()


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _commit_registry_then_crash(control_db_path: str, calls: list[tuple[str, str]]):
    def activate(job, bundle_dir: str) -> None:
        release_id = str(job.candidate_release_id)
        calls.append((release_id, bundle_dir))
        manifest = json.loads(
            Path(bundle_dir, "manifest.json").read_text(encoding="utf-8")
        )
        now = "2026-08-11T10:00:00+00:00"
        with sqlite3.connect(control_db_path) as connection:
            connection.execute("UPDATE index_releases SET is_active=0")
            connection.execute(
                "INSERT INTO index_releases("
                "release_id,knowledge_digest,rules_fingerprint,manifest_path,"
                "quality_metrics_json,validation_passed,is_active,built_at,activated_at"
                ") VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    release_id,
                    manifest["knowledge_digest"],
                    job.rules_fingerprint,
                    os.path.join(bundle_dir, "manifest.json"),
                    json.dumps(manifest.get("validation_report") or {}),
                    1,
                    1,
                    manifest.get("built_at") or now,
                    now,
                ),
            )
        raise SimulatedProcessCrash("registry committed; process terminated")

    return activate


def _leave_committed_activation(authoring, config):
    calls: list[tuple[str, str]] = []
    service = _service(
        authoring,
        config,
        activate=_commit_registry_then_crash(authoring["path"], calls),
    )
    queued = _enqueue(service, authoring)

    with pytest.raises(SimulatedProcessCrash):
        service.run_job(queued.job_id, worker_id="worker-before-crash")

    activating = service.get_job(queued.job_id)
    assert activating.status == "activating"
    assert activating.candidate_release_id
    assert activating.staging_path
    assert os.path.isdir(activating.staging_path)
    assert calls == [
        (activating.candidate_release_id, activating.staging_path),
    ]
    return activating


def test_snapshot_disk_preflight_blocks_without_touching_baseline_or_old_release(
    authoring, config, monkeypatch
):
    activated = []
    service = _service(
        authoring,
        config,
        activate=lambda job, path: activated.append((job, path)),
    )
    queued = _enqueue(service, authoring)

    old_release = Path(authoring["work"], "releases", "rel-old")
    old_release.mkdir(parents=True)
    marker = old_release / "keep.txt"
    marker.write_text("active release remains intact", encoding="utf-8")
    baseline_before = _sha256(authoring["path"])
    baseline_size = os.path.getsize(authoring["path"])
    required = max(
        512 * 1024 * 1024,
        baseline_size * 2 + 128 * 1024 * 1024,
    )
    monkeypatch.setattr(
        "arkts_wiki.service.publication.shutil.disk_usage",
        lambda _path: SimpleNamespace(total=required, used=1, free=required - 1),
    )

    blocked = service.run_job(queued.job_id, worker_id="worker-low-disk")

    assert blocked.status == "blocked"
    assert blocked.error_code == "disk_space"
    assert blocked.retryable is True
    assert blocked.candidate_release_id is None
    assert activated == []
    assert os.path.isfile(authoring["path"])
    assert _sha256(authoring["path"]) == baseline_before
    assert marker.read_text(encoding="utf-8") == "active release remains intact"
    assert authoring["manual"].state(blocked.manual_document_id) == "in_review"


def test_recover_committed_activation_completes_without_second_runtime_swap(
    authoring, config
):
    activating = _leave_committed_activation(authoring, config)
    recovery_activations = []
    restarted = PublicationService(
        control_db_path=authoring["path"],
        baseline_db_path=authoring["path"],
        work_root=authoring["work"],
        manual_service=authoring["manual"],
        builder=_builder(config),
        activate=lambda job, path: recovery_activations.append((job, path)),
    )

    recovered = restarted.recover_committed_activations()

    assert len(recovered) == 1
    completed = recovered[0]
    assert completed.job_id == activating.job_id
    assert completed.status == "active"
    assert completed.candidate_release_id == activating.candidate_release_id
    assert completed.staging_path == activating.staging_path
    assert recovery_activations == []
    assert authoring["manual"].state(completed.manual_document_id) == "published"
    assert restarted._baseline_db_path == os.path.join(
        completed.staging_path, "knowledge.db"
    )
    with sqlite3.connect(authoring["path"]) as connection:
        active = connection.execute(
            "SELECT release_id FROM index_releases WHERE is_active=1"
        ).fetchall()
        publication = connection.execute(
            "SELECT status,candidate_release_id FROM manual_publications "
            "WHERE job_id=?",
            (completed.job_id,),
        ).fetchone()
    assert active == [(completed.candidate_release_id,)]
    assert publication == ("active", completed.candidate_release_id)
    assert restarted.recover_committed_activations() == []


def test_recovery_leaves_activating_job_untouched_when_registry_points_elsewhere(
    authoring, config
):
    activating = _leave_committed_activation(authoring, config)
    with sqlite3.connect(authoring["path"]) as connection:
        connection.execute(
            "UPDATE index_releases SET is_active=0 WHERE release_id=?",
            (activating.candidate_release_id,),
        )
        connection.execute(
            "INSERT INTO index_releases(release_id,validation_passed,is_active,built_at) "
            "VALUES ('rel-unrelated-active',1,1,'2026-08-11T10:01:00+00:00')"
        )

    recovery_activations = []
    restarted = PublicationService(
        control_db_path=authoring["path"],
        baseline_db_path=authoring["path"],
        work_root=authoring["work"],
        manual_service=authoring["manual"],
        builder=_builder(config),
        activate=lambda job, path: recovery_activations.append((job, path)),
    )

    assert restarted.recover_committed_activations() == []
    unchanged = restarted.get_job(activating.job_id)
    assert unchanged.status == "activating"
    assert unchanged.candidate_release_id == activating.candidate_release_id
    assert authoring["manual"].state(unchanged.manual_document_id) == "in_review"
    assert os.path.isdir(str(unchanged.staging_path))
    assert recovery_activations == []
