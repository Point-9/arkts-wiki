from __future__ import annotations

import threading

import pytest

from arkts_wiki.errors import ConfigurationError
from arkts_wiki.service.contracts import CONTRACT_VERSION
from arkts_wiki.service.runtime import RuntimeBundle, RuntimeRouter


class _Capabilities:
    def __init__(self, release_id: str) -> None:
        self.index_release_id = release_id


class _Search:
    def __init__(self, release_id: str) -> None:
        self.capabilities = _Capabilities(release_id)


class _Closer:
    def __init__(self) -> None:
        self.calls = 0

    def close(self) -> None:
        self.calls += 1


def _bundle(release_id: str) -> tuple[RuntimeBundle, _Closer]:
    closer = _Closer()
    return (
        RuntimeBundle(
            release_id=release_id,
            search=_Search(release_id),
            library=object(),
            extra_closers=(closer,),
        ),
        closer,
    )


def test_activation_never_changes_an_existing_lease():
    old, old_closer = _bundle("rel-old")
    new, _ = _bundle("rel-new")
    router = RuntimeRouter(old)
    entered = threading.Event()
    release = threading.Event()
    observed: list[str] = []

    def request() -> None:
        with router.lease() as leased:
            observed.append(leased.release_id)
            entered.set()
            release.wait(2)
            observed.append(leased.release_id)

    thread = threading.Thread(target=request)
    thread.start()
    assert entered.wait(2)
    router.activate(new, commit_registry=lambda: None)
    assert old_closer.calls == 0
    with router.lease() as leased:
        assert leased.release_id == "rel-new"
    release.set()
    thread.join(2)
    assert observed == ["rel-old", "rel-old"]
    assert router.wait_for_retired(2)
    assert old_closer.calls == 1


def test_registry_failure_restores_old_bundle_and_closes_candidate():
    old, old_closer = _bundle("rel-old")
    new, new_closer = _bundle("rel-new")
    router = RuntimeRouter(old)
    rolled_back: list[bool] = []

    with pytest.raises(RuntimeError, match="commit failed"):
        router.activate(
            new,
            commit_registry=lambda: (_ for _ in ()).throw(RuntimeError("commit failed")),
            rollback_registry=lambda: rolled_back.append(True),
        )

    assert router.release_id == "rel-old"
    assert rolled_back == [True]
    assert old_closer.calls == 0
    assert new_closer.calls == 1


def test_bundle_rejects_mixed_release_capabilities():
    bundle = RuntimeBundle(
        release_id="rel-a", search=_Search("rel-b"), library=object()
    )
    with pytest.raises(Exception, match="能力声明属于 rel-b"):
        bundle.self_check()


def test_bundle_rejects_mismatched_search_contract():
    bundle = RuntimeBundle(
        release_id="rel-a",
        search=_Search("rel-a"),
        library=object(),
        manifest={
            "release_id": "rel-a",
            "validation_passed": True,
            "search_contract_version": "search-contract-old",
        },
    )
    with pytest.raises(ConfigurationError, match="搜索响应契约"):
        bundle.self_check()


def test_bundle_accepts_legacy_manifest_without_search_contract():
    bundle = RuntimeBundle(
        release_id="rel-legacy",
        search=_Search("rel-legacy"),
        library=object(),
        manifest={"release_id": "rel-legacy", "validation_passed": True},
    )
    bundle.self_check()


def test_bundle_accepts_current_search_contract():
    bundle = RuntimeBundle(
        release_id="rel-current",
        search=_Search("rel-current"),
        library=object(),
        manifest={
            "release_id": "rel-current",
            "validation_passed": True,
            "search_contract_version": CONTRACT_VERSION,
        },
    )
    bundle.self_check()


def test_shutdown_waits_for_last_lease_before_closing():
    bundle, closer = _bundle("rel-a")
    router = RuntimeRouter(bundle)
    context = router.lease()
    context.__enter__()
    router.close()
    assert closer.calls == 0
    context.__exit__(None, None, None)
    assert router.wait_for_retired(2)
    assert closer.calls == 1
