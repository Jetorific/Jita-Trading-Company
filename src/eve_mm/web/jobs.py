"""Background job manager for long-running web operations.

Scans / paper trades / backtests can take a while (ESI fetches, large region
dumps). Rather than blocking an HTTP request, the web API submits these as
background jobs and the browser polls for results. This module is a minimal,
thread-safe job runner.

Jobs are held in memory only — this is a dashboard aid, not a durable queue.
`max_workers` caps concurrency (ESI rate limits make heavy parallelism
counterproductive anyway).
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("eve_mm.web.jobs")


@dataclass
class Job:
    """A single background job."""
    id: str
    kind: str                       # "scan" | "paper" | "backtest" | ...
    status: str = "pending"         # pending | running | done | error
    result: Any = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class JobManager:
    """Runs callables in background threads and tracks their status."""

    def __init__(self, max_workers: int = 4):
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(max_workers)

    def submit(self, kind: str, fn: Callable[[], Any]) -> str:
        """Schedule `fn()` to run in the background. Returns the job id."""
        job = Job(id=uuid.uuid4().hex[:12], kind=kind)
        with self._lock:
            self._jobs[job.id] = job
        threading.Thread(target=self._run, args=(job, fn), daemon=True).start()
        return job.id

    def _run(self, job: Job, fn: Callable[[], Any]) -> None:
        with self._slots:
            job.status = "running"
            try:
                job.result = fn()
                job.status = "done"
            except Exception as e:  # noqa: BLE001 - capture any failure into the job
                log.exception("job %s (%s) failed", job.id, job.kind)
                job.error = f"{type(e).__name__}: {e}"
                job.status = "error"
            finally:
                job.finished_at = time.time()

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self, limit: int = 50) -> list[Job]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
            return jobs[:limit]