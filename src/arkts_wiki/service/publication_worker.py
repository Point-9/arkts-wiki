"""Small serial worker for durable manual-document publication jobs.

The queue and the lease live in SQLite inside :class:`PublicationService`.  This
worker deliberately keeps no in-memory acknowledgement state: if the process
dies, the claimed job remains durable and can be reclaimed after its lease
expires.
"""

from __future__ import annotations

import os
import socket
import threading
from typing import Protocol

from .publication import PublicationJob

__all__ = ["PublicationRunner", "PublicationWorker", "default_worker_id"]


class PublicationRunner(Protocol):
    """The narrow interface needed by the worker."""

    def run_next(self, worker_id: str) -> PublicationJob | None: ...


def default_worker_id() -> str:
    """Return a process-unique, human-readable lease owner."""

    return f"{socket.gethostname()}:{os.getpid()}"


class PublicationWorker:
    """Run publication jobs one at a time.

    ``stop_event.wait`` is used for idle polling, so shutdown wakes promptly and
    tests do not need real sleeps.  Exceptions are intentionally allowed to
    escape.  ``PublicationService`` persists normal job failures itself; an
    unexpected process-level failure must leave the durable lease untouched so
    another worker can recover it after expiry.
    """

    def __init__(
        self,
        publication: PublicationRunner,
        *,
        worker_id: str | None = None,
        poll_interval: float = 2.0,
        stop_event: threading.Event | None = None,
    ) -> None:
        if poll_interval < 0:
            raise ValueError("poll_interval must not be negative")
        self._publication = publication
        self.worker_id = worker_id or default_worker_id()
        if not self.worker_id.strip():
            raise ValueError("worker_id must not be empty")
        self.poll_interval = float(poll_interval)
        self.stop_event = stop_event or threading.Event()

    def stop(self) -> None:
        """Request a graceful stop between jobs or while polling."""

        self.stop_event.set()

    def run_once(self) -> PublicationJob | None:
        """Claim and execute at most one durable job."""

        if self.stop_event.is_set():
            return None
        return self._publication.run_next(self.worker_id)

    def run(self) -> int:
        """Poll until stopped and return the number of processed jobs."""

        processed = 0
        while not self.stop_event.is_set():
            job = self.run_once()
            if job is not None:
                processed += 1
                continue
            if self.stop_event.wait(self.poll_interval):
                break
        return processed
