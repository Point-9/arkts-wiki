"""Cross-release consistency and crash-safety invariants for manual publication."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.manual import ManualDocumentRejected, ManualDocumentService
from arkts_wiki.service.publication import PublicationError, PublicationService
from tests.unit.test_publication import _builder

_RULES_FINGERPRINT = "rules-consistency"
_LEGACY_RELEASE = "rel-old"


def _body(title: str, marker: str) -> bytes:
    return (
        f"# {title}\n\n"
        "## Publication consistency\n\n"
        f"Unique retrieval marker: {marker}. "
        "A candidate release must retain every previously active manual document.\n\n"
        "## Recovery\n\n"
        "Registry commit and control-plane completion are separately recoverable.\n"
    ).encode()


def _metadata(title: str) -> dict[str, Any]:
    return {
        "title": title,
        "author": "alice",
        "platforms": ["openharmony"],
        "api_levels": [18],
        "language": "zh-CN",
        "doc_type": "explanation",
        "authorization": "approved",
        "edited_at": "2026-08-11T09:00:00+08:00",
    }


class RegistryActivator:
    """Small production-shaped registry commit used by publication tests."""

    def __init__(self, control_db_path: str) -> None:
        self.control_db_path = control_db_path
        self.calls: list[tuple[str, str, str]] = []

    def current_release(self) -> str | None:
        with sqlite3.connect(self.control_db_path) as connection:
            row = connection.execute(
                "SELECT release_id FROM index_releases WHERE is_active=1"
            ).fetchone()
        return None if row is None else str(row[0])

    def __call__(self, job, bundle_dir: str) -> None:
        release_id = str(job.candidate_release_id)
        manifest = json.loads(
            Path(bundle_dir, "manifest.json").read_text(encoding="utf-8")
        )
        with sqlite3.connect(self.control_db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE index_releases SET is_active=0")
            connection.execute(
                "INSERT INTO index_releases("
                "release_id,parent_release_id,knowledge_digest,rules_fingerprint,"
                "manifest_path,quality_metrics_json,validation_passed,is_active,"
                "built_at,activated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(release_id) DO UPDATE SET "
                "parent_release_id=excluded.parent_release_id,"
                "knowledge_digest=excluded.knowledge_digest,"
                "rules_fingerprint=excluded.rules_fingerprint,"
                "manifest_path=excluded.manifest_path,"
                "quality_metrics_json=excluded.quality_metrics_json,"
                "validation_passed=excluded.validation_passed,is_active=1,"
                "activated_at=excluded.activated_at",
                (
                    release_id,
                    job.parent_release_id,
                    manifest["knowledge_digest"],
                    job.rules_fingerprint,
                    os.path.join(bundle_dir, "manifest.json"),
                    json.dumps(manifest.get("validation_report") or {}),
                    1,
                    1,
                    manifest.get("built_at") or "2026-08-11T10:00:00+00:00",
                    "2026-08-11T10:00:00+00:00",
                ),
            )
            connection.commit()
        self.calls.append((release_id, job.parent_release_id, bundle_dir))


@pytest.fixture(scope="module")
def config() -> ConfigBundle:
    return ConfigBundle("config")


@pytest.fixture()
def environment_factory(tmp_path, config):
    stores: list[SqliteKnowledgeStore] = []

    def make(
        documents: list[tuple[str, str, str]],
        *,
        activate: Callable[[Any, str], None] | None | str = "registry",
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        root = tmp_path / f"environment-{len(stores)}"
        root.mkdir()
        db_path = str(root / "knowledge.db")
        work_root = str(root / "work")
        store = SqliteKnowledgeStore(db_path)
        stores.append(store)
        store.upsert(
            "index_releases",
            [
                {
                    "release_id": _LEGACY_RELEASE,
                    "validation_passed": 1,
                    "is_active": 1,
                    "built_at": "2026-08-11T08:00:00+00:00",
                    "activated_at": "2026-08-11T08:00:00+00:00",
                }
            ],
        )
        store.commit()
        manual = ManualDocumentService(store, config.chunking.data, work_root=work_root)
        drafts = []
        for path, title, marker in documents:
            draft = manual.upload(
                space="internal",
                path=path,
                content=_body(title, marker),
                metadata=_metadata(title),
                uploaded_by="alice",
            )
            manual.submit_for_review(draft.manual_document_id, actor="alice")
            drafts.append(draft)

        registry = RegistryActivator(db_path)
        callback = registry if activate == "registry" else activate
        service = PublicationService(
            control_db_path=db_path,
            baseline_db_path=db_path,
            work_root=work_root,
            manual_service=manual,
            builder=_builder(config),
            activate=callback,
            max_attempts=max_attempts,
        )
        manual.configure_publication(
            service,
            active_release=registry.current_release,
            rules_fingerprint=_RULES_FINGERPRINT,
        )
        return {
            "db_path": db_path,
            "work_root": work_root,
            "store": store,
            "manual": manual,
            "drafts": drafts,
            "registry": registry,
            "service": service,
        }

    yield make
    for store in reversed(stores):
        store.close()


def _enqueue(environment: dict[str, Any], index: int = 0):
    draft = environment["drafts"][index]
    parent = environment["registry"].current_release()
    assert parent is not None
    return environment["service"].request_publish(
        draft.manual_document_id,
        requested_by="reviewer",
        parent_release_id=parent,
        rules_fingerprint=_RULES_FINGERPRINT,
        authorization_decision="approved",
        authorization_basis="Internal original approved for the team Wiki",
    )


def test_blocked_retry_is_audited_and_reexecutes_gates(environment_factory):
    environment = environment_factory(
        [("guides/retry.md", "Retry gate", "retry-gate-unique")],
        activate=None,
    )
    service = environment["service"]
    queued = _enqueue(environment)

    first = service.run_job(queued.job_id, worker_id="worker-first")
    assert first.status == "blocked", (
        first.error_code,
        first.error_message,
        first.progress,
    )
    assert first.error_code == "activation_not_configured"
    assert first.retryable is True
    assert environment["manual"].state(first.manual_document_id) == "in_review"

    retried = service.retry(first.job_id, requested_by="admin")

    assert retried.status == "queued"
    assert retried.stage == "queued"
    retry_audits = environment["store"].fetch(
        "SELECT actor,action,related_run FROM audit_events "
        "WHERE action='manual_document.publication_retry_requested'"
    )
    assert retry_audits == [
        ("admin", "manual_document.publication_retry_requested", first.job_id)
    ]

    # Requeue never means approval-gate bypass: the job must execute validation and
    # activation checks again, and the unchanged missing activator blocks it again.
    second = service.run_job(retried.job_id, worker_id="worker-second")
    assert second.status == "blocked"
    assert second.error_code == "activation_not_configured"
    assert second.attempts == first.attempts + 1
    assert environment["manual"].state(second.manual_document_id) == "in_review"
    assert environment["registry"].current_release() == _LEGACY_RELEASE
    assert (
        environment["store"].fetch(
            "SELECT action FROM audit_events "
            "WHERE action='manual_document.publication_activated'"
        )
        == []
    )


@pytest.mark.parametrize(
    "error_code", ["baseline_parent_mismatch", "baseline_digest_mismatch"]
)
def test_repaired_baseline_blocks_have_an_audited_retry_path(
    environment_factory, error_code
):
    environment = environment_factory(
        [(f"guides/{error_code}.md", "Baseline repair", error_code)]
    )
    queued = _enqueue(environment)
    environment["service"].claim(queued.job_id, "worker-baseline-check")
    blocked = environment["service"]._block(
        queued.job_id,
        PublicationError(
            "snapshotting",
            error_code,
            "simulated external baseline inconsistency",
        ),
    )

    assert blocked.status == "blocked"
    assert blocked.retryable is True
    retried = environment["service"].retry(blocked.job_id, requested_by="admin")
    assert retried.status == "queued"
    assert retried.error_code is None
    assert environment["store"].fetch(
        "SELECT actor,action FROM audit_events "
        "WHERE related_run=? AND action='manual_document.publication_retry_requested'",
        (blocked.job_id,),
    ) == [("admin", "manual_document.publication_retry_requested")]


def test_explicit_blocked_retry_extends_exhausted_attempt_budget(environment_factory):
    environment = environment_factory(
        [("guides/retry-budget.md", "Retry budget", "retry-budget-unique")],
        activate=None,
        max_attempts=1,
    )
    service = environment["service"]
    first = service.run_job(_enqueue(environment).job_id, worker_id="worker-one")
    assert first.status == "blocked"
    assert first.attempts == first.max_attempts == 1

    second_queue = service.retry(first.job_id, requested_by="admin")
    assert second_queue.max_attempts == 2
    second = service.run_job(second_queue.job_id, worker_id="worker-two")
    assert second.status == "blocked"
    assert second.attempts == second.max_attempts == 2

    third_queue = service.retry(second.job_id, requested_by="admin")
    assert third_queue.status == "queued"
    assert third_queue.max_attempts == 3
    audits = environment["store"].fetch(
        "SELECT COUNT(*) FROM audit_events "
        "WHERE action='manual_document.publication_retry_requested'"
    )
    assert audits == [(2,)]


def test_committed_completion_recovers_without_second_activation(
    environment_factory, config, monkeypatch
):
    environment = environment_factory(
        [("guides/committed.md", "Committed recovery", "committed-unique")]
    )
    service = environment["service"]
    real_complete = service._complete
    completion_calls = 0

    def fail_first_completion(*args, **kwargs):
        nonlocal completion_calls
        completion_calls += 1
        if completion_calls == 1:
            raise sqlite3.OperationalError("simulated control-plane commit failure")
        return real_complete(*args, **kwargs)

    monkeypatch.setattr(service, "_complete", fail_first_completion)
    queued = _enqueue(environment)

    pending = service.run_job(queued.job_id, worker_id="worker-before-restart")

    assert pending.status == "activating", (
        pending.error_code,
        pending.error_message,
        pending.progress,
    )
    assert pending.stage == "committed"
    assert pending.error_code == "activation_completion_pending"
    assert pending.candidate_release_id
    assert environment["registry"].current_release() == pending.candidate_release_id
    assert len(environment["registry"].calls) == 1
    assert environment["manual"].state(pending.manual_document_id) == "in_review"

    recovery_activations: list[tuple[Any, str]] = []
    restarted = PublicationService(
        control_db_path=environment["db_path"],
        baseline_db_path=os.path.join(str(pending.staging_path), "knowledge.db"),
        work_root=environment["work_root"],
        manual_service=environment["manual"],
        builder=_builder(config),
        activate=lambda job, path: recovery_activations.append((job, path)),
    )
    environment["manual"].configure_publication(
        restarted,
        active_release=environment["registry"].current_release,
        rules_fingerprint=_RULES_FINGERPRINT,
    )

    recovered = restarted.recover_committed_activations()

    assert len(recovered) == 1
    assert recovered[0].job_id == pending.job_id
    assert recovered[0].status == "active"
    assert recovery_activations == []
    assert len(environment["registry"].calls) == 1
    assert environment["manual"].state(pending.manual_document_id) == "published"
    assert restarted.recover_committed_activations() == []


def test_queued_job_rebases_to_latest_parent_and_keeps_old_manual_searchable(
    environment_factory,
):
    environment = environment_factory(
        [
            ("guides/alpha.md", "Alpha manual", "alpha-unique"),
            ("guides/beta.md", "Beta manual", "beta-unique"),
        ]
    )
    service = environment["service"]
    alpha_job = _enqueue(environment, 0)
    beta_job = _enqueue(environment, 1)
    assert alpha_job.parent_release_id == _LEGACY_RELEASE
    assert beta_job.parent_release_id == _LEGACY_RELEASE

    alpha = service.run_job(alpha_job.job_id, worker_id="worker-alpha")
    assert alpha.status == "active", (
        alpha.error_code,
        alpha.error_message,
        alpha.progress,
    )
    assert alpha.candidate_release_id

    beta = service.run_job(beta_job.job_id, worker_id="worker-beta")

    assert beta.status == "active", (
        beta.error_code,
        beta.error_message,
        beta.progress,
    )
    assert beta.parent_release_id == alpha.candidate_release_id
    assert environment["registry"].calls[1][1] == alpha.candidate_release_id
    manifest = json.loads(
        Path(str(beta.staging_path), "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["parent_release_id"] == alpha.candidate_release_id

    alpha_draft, beta_draft = environment["drafts"]
    with sqlite3.connect(
        os.path.join(str(beta.staging_path), "knowledge.db")
    ) as candidate:
        members = set(
            candidate.execute(
                "SELECT document_id,revision_id FROM documents WHERE document_id IN (?,?)",
                (alpha_draft.document_id, beta_draft.document_id),
            ).fetchall()
        )
    assert members == {
        (alpha_draft.document_id, alpha_draft.revision_id),
        (beta_draft.document_id, beta_draft.revision_id),
    }

    # Alpha's control row still records the release that first activated it, while
    # membership in the newer Beta bundle is the proof that it remains searchable.
    assert service.is_active_member(alpha_draft.document_id, alpha_draft.revision_id)
    assert environment["manual"].is_searchable(alpha_draft.manual_document_id)
    alpha_detail = environment["manual"].detail(alpha_draft.manual_document_id)
    assert alpha_detail["active_release_id"] == alpha.candidate_release_id
    assert alpha_detail["retrieval_status"]["searchable"] is True


def test_running_job_fences_revision_upload_and_rejection_then_completes(
    environment_factory,
):
    environment = environment_factory(
        [("guides/fenced.md", "Fenced revision", "fenced-original")]
    )
    service = environment["service"]
    manual = environment["manual"]
    original = environment["drafts"][0]
    queued = _enqueue(environment)
    claimed = service.claim(queued.job_id, "worker-fenced")
    assert claimed.status == "snapshotting"
    revision_root = Path(environment["work_root"], "manual", "revisions")
    files_before = {
        path.relative_to(revision_root)
        for path in revision_root.rglob("*")
        if path.is_file()
    }

    with pytest.raises(ManualDocumentRejected) as upload_error:
        manual.upload(
            space="internal",
            path=original.file_path,
            content=_body("Fenced revision v2", "fenced-new-revision"),
            metadata=_metadata("Fenced revision v2"),
            uploaded_by="alice",
        )
    assert upload_error.value.code == "publication_in_progress"

    with pytest.raises(ManualDocumentRejected) as reject_error:
        manual.reject(
            original.manual_document_id,
            actor="reviewer",
            note="must wait for the running candidate",
        )
    assert reject_error.value.code == "publication_in_progress"
    unchanged = manual._load(original.manual_document_id)
    assert unchanged["revision_id"] == original.revision_id
    assert unchanged["state"] == "in_review"
    assert {
        path.relative_to(revision_root)
        for path in revision_root.rglob("*")
        if path.is_file()
    } == files_before

    completed = service.run_job(queued.job_id, worker_id="worker-fenced")

    assert completed.status == "active", (
        completed.error_code,
        completed.error_message,
        completed.progress,
    )
    assert completed.revision_id == original.revision_id
    assert manual.state(original.manual_document_id) == "published"
