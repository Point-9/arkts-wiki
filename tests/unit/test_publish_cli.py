"""Standalone publication CLI must not consume jobs it cannot atomically activate."""

from __future__ import annotations

from argparse import Namespace

import pytest

from arkts_wiki.cli import publish
from arkts_wiki.errors import ConfigurationError


def test_run_without_activator_refuses_before_worker_claim(monkeypatch):
    class Publication:
        activation_configured = False

    class Store:
        closed = False

        def close(self) -> None:
            self.closed = True

    store = Store()
    monkeypatch.setattr(
        publish,
        "build_publication_service",
        lambda **_kwargs: (Publication(), store),
    )
    monkeypatch.setattr(
        publish,
        "PublicationWorker",
        lambda *_args, **_kwargs: pytest.fail("worker must not be constructed"),
    )
    args = Namespace(
        db="control.db",
        work="work",
        config="config",
        worker_id="standalone",
        poll_interval=0.0,
        once=True,
    )

    with pytest.raises(ConfigurationError, match="未装配 RuntimeRouter/registry"):
        publish._run(args)

    assert store.closed is True
