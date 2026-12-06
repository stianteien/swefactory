"""Background loop: launches queued runs, reaps finished/hung containers."""
import logging
import os
import threading
import time
from datetime import timedelta

from sqlalchemy import func, select

from . import workflow
from .db import SessionLocal
from .models import Event, Project, StageRun, Ticket, is_paused, now
from .runner import make_runner

log = logging.getLogger("orchestrator")
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT_RUNS", "2"))


STALL_MARGIN = 60  # the worker kills a silent run itself at idle_timeout; this only backstops a wedged worker


def _fail(db, run, msg):
    workflow.infra_failure(db, run, msg)  # all failures seen here are infrastructure ones: retried automatically


def tick(runner):
    with SessionLocal() as db:
        for t in db.scalars(select(Ticket).where(Ticket.state == "queued")):
            if not workflow.open_blocker(db, t):
                workflow.start_ticket(db, t)
        running = db.scalars(select(StageRun).where(StageRun.status == "running")).all()
        for run in running:
            w = workflow.of_ticket(db, db.get(Ticket, run.ticket_id))
            cfg = w.by_name[run.stage]
            state = runner.status(run.container_id) if run.container_id else "missing"
            if state == "running":
                if now() - run.started_at > timedelta(seconds=cfg.get("timeout_seconds", 1800)):
                    runner.remove(run.container_id, force=True)
                    _fail(db, run, "Timed out")
                    continue
                idle = w.idle_timeout(cfg)
                last = db.scalar(select(func.max(Event.ts)).where(Event.run_id == run.id)) or run.started_at
                if idle and now() - max(last, run.started_at) > timedelta(seconds=idle + STALL_MARGIN):
                    runner.remove(run.container_id, force=True)
                    _fail(db, run, f"Stalled: no activity for over {idle}s")
            else:
                db.refresh(run)  # the worker may have posted its result just now
                if run.status == "running":
                    tail = runner.logs(run.container_id) if state == "exited" else ""
                    _fail(db, run, f"Worker exited without reporting a result.\n{tail}"[-2000:])
                if state != "missing":
                    runner.remove(run.container_id)
        # Reap containers of runs that already reported (the worker exits right after posting its result)
        for run in db.scalars(
            select(StageRun).where(StageRun.container_id.is_not(None), StageRun.status != "running")
        ).all():
            if runner.status(run.container_id) != "running":
                runner.remove(run.container_id)
                run.container_id = None
        free = 0 if is_paused(db) else MAX_CONCURRENT - len([r for r in running if r.status == "running"])
        if free > 0:
            queued = db.scalars(
                select(StageRun).where(StageRun.status == "queued").order_by(StageRun.id).limit(free)
            ).all()
            for run in queued:
                try:
                    t = db.get(Ticket, run.ticket_id)
                    cfg = workflow.of_ticket(db, t).by_name[run.stage]
                    p = db.get(Project, t.project_id) if t.project_id else None
                    # The GitHub token only goes to stages that work on the repo: agents may install third-party packages
                    wants_repo = workflow.of_ticket(db, t).uses_repo or cfg.get("needs_repo")
                    env = {"TARGET_REPO": p.repo, "GITHUB_TOKEN": p.token} if wants_repo and p and p.repo and p.token else {}
                    if cfg.get("search") and os.environ.get("SEARXNG_URL"):  # stages that may search the web
                        env["SEARXNG_URL"] = os.environ["SEARXNG_URL"]
                    run.container_id = runner.start(run.id, run.token, cfg.get("timeout_seconds", 1800), env)
                    run.status, run.started_at = "running", now()
                except Exception as e:  # noqa: BLE001
                    log.exception("start failed")
                    _fail(db, run, f"Could not start worker: {e}")
        db.commit()


def loop():
    runner = make_runner()
    while True:
        try:
            tick(runner)
        except Exception:  # noqa: BLE001
            log.exception("tick failed")
        time.sleep(2)


def start():
    threading.Thread(target=loop, daemon=True, name="orchestrator").start()
