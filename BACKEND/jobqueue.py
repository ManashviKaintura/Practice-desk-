"""Job queue abstraction.

  inline : run synchronously (tests; deterministic)
  thread : small in-process worker pool (default for local dev, no Redis needed)
  celery : Redis + Celery workers (docker-compose / production)

All three call processor.run_job(); retry/backoff/yield is decided there and scheduled here.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from .config import get_settings
from .db import session_scope
from .logging_setup import get_logger
from .models import DocumentJob, DocStatus, Document, utcnow
from .processor import Outcome, run_job

log = get_logger("pd.queue")
_pool: ThreadPoolExecutor | None = None
_timers: set[threading.Timer] = set()


def _get_pool() -> ThreadPoolExecutor:
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=get_settings().worker_threads, thread_name_prefix="pd-worker")
    return _pool


def _run_and_reschedule(job_id: str) -> None:
    out: Outcome = run_job(job_id)
    if out.kind in ("retry", "yield"):
        enqueue(job_id, delay=out.delay)


def enqueue(job_id: str, delay: float = 0.0) -> None:
    s = get_settings()
    if s.queue_backend == "inline":
        while True:  # tests: skip real sleeping but keep bounded retry semantics
            out = run_job(job_id)
            if out.kind not in ("retry", "yield"):
                return
    elif s.queue_backend == "celery":
        from .celery_app import process_job
        process_job.apply_async(args=[job_id], countdown=delay)
    else:
        if delay > 0:
            t = threading.Timer(delay, lambda: (_timers.discard(t), _get_pool().submit(_run_and_reschedule, job_id)))
            t.daemon = True
            _timers.add(t)
            t.start()
        else:
            _get_pool().submit(_run_and_reschedule, job_id)


def recover_jobs(stale_seconds: int = 600) -> int:
    """After a crash/restart: requeue jobs that were QUEUED or left RUNNING."""
    n = 0
    with session_scope() as db:
        jobs = list(db.scalars(select(DocumentJob).where(DocumentJob.status.in_(["QUEUED", "RUNNING"]))))
        for j in jobs:
            if j.status == "RUNNING" and j.started_at and (utcnow() - j.started_at.replace(tzinfo=j.started_at.tzinfo or utcnow().tzinfo)).total_seconds() < stale_seconds \
                    and get_settings().queue_backend == "celery":
                continue
            j.status = "QUEUED"
            doc = db.get(Document, j.document_id)
            if doc and doc.status == DocStatus.PROCESSING:
                doc.status = DocStatus.QUEUED
            n += 1
        ids = [j.id for j in jobs]
    for jid in ids:
        enqueue(jid)
    if n:
        log.info(f"recovered {n} jobs")
    return n
