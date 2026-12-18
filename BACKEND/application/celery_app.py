"""Celery entry point (used by docker-compose worker). Windows dev: run with `--pool=solo`."""
from celery import Celery
from celery.signals import worker_process_init

from .config import get_settings
from .db import create_all, get_engine, init_engine
from .logging_setup import setup_logging

s = get_settings()
celery = Celery("practicedesk", broker=s.redis_url, backend=s.redis_url)
celery.conf.update(task_acks_late=True, worker_prefetch_multiplier=1, task_reject_on_worker_lost=True,
                   task_time_limit=900)
setup_logging()
create_all()
get_engine().dispose()  # never let forked children inherit the parent's open connections


@worker_process_init.connect
def _fresh_db_connections(**_):
    """Each prefork child builds its own engine/pool (sharing a libpq connection across fork corrupts it)."""
    init_engine()


@celery.task(name="practicedesk.process_job")
def process_job(job_id: str):
    from .processor import run_job
    out = run_job(job_id)
    if out.kind in ("retry", "yield"):  # bounded: attempt counter lives in the DB, capped by max_retries
        process_job.apply_async(args=[job_id], countdown=out.delay)
    return out.kind
