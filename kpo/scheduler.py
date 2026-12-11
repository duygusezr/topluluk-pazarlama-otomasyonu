"""Recurring jobs. A DB lease lock keeps the same job from running twice (two processes,
overlapping runs, restart mid-run). Intervals are re-read from settings after every change."""
from __future__ import annotations

import logging
import os
import socket
import time
import json
import traceback
import uuid
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import pipeline
from .db import now_iso
from .notify import notify

log = logging.getLogger("kpo")
HOLDER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"

JOBS = {
    "discovery": (pipeline.discovery_run, "discovery_interval_hours"),
    "analysis": (pipeline.analysis_run, "analysis_interval_hours"),
    "queue": (pipeline.queue_run, "queue_interval_hours"),
    "engagement": (pipeline.engagement_run, "engagement_interval_hours"),
}


def acquire(db, job: str, ttl: float = 3600) -> bool:
    now = time.time()
    with db.tx() as c:
        row = c.execute("SELECT holder, expires_at FROM job_locks WHERE job=?", (job,)).fetchone()
        if row and row["expires_at"] > now and row["holder"] != HOLDER:
            return False
        c.execute("INSERT INTO job_locks(job, holder, expires_at) VALUES (?,?,?) ON CONFLICT(job) DO UPDATE SET "
                  "holder=excluded.holder, expires_at=excluded.expires_at", (job, HOLDER, now + ttl))
    return True


def release(db, job: str) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM job_locks WHERE job=? AND holder=?", (job, HOLDER))


def run_job(ctx: pipeline.Context, job: str) -> dict:
    fn = pipeline.report_run if job == "report" else JOBS[job][0]
    if not acquire(ctx.db, job):
        return {"skipped": "zaten çalışıyor"}
    with ctx.db.tx() as c:
        run_id = c.execute("INSERT INTO job_runs(job, started_at) VALUES (?,?)", (job, now_iso())).lastrowid
    status, detail = "ok", ""
    try:
        if ctx.settings.get("emergency_stop") and job in ("discovery", "queue"):
            result = {"skipped": "acil durdurma açık"}
        else:
            result = fn(ctx)
        detail = (json.dumps(result, ensure_ascii=False, default=str) if isinstance(result, dict)
                  else json.dumps({"result": str(result)[:500]}, ensure_ascii=False))[:2000]
        return result if isinstance(result, dict) else {"result": str(result)[:500]}
    except Exception as e:
        status, detail = "error", traceback.format_exc()[-2000:]
        notify(ctx.db, "failure", f"Görev '{job}' hata verdi: {e}", None, ctx.settings.all())
        return {"error": str(e)}
    finally:
        with ctx.db.tx() as c:
            c.execute("UPDATE job_runs SET finished_at=?, status=?, detail=? WHERE id=?",
                      (now_iso(), status, detail, run_id))
        release(ctx.db, job)


class Scheduler:
    def __init__(self, ctx: pipeline.Context):
        self.ctx = ctx
        self.sched = BackgroundScheduler(timezone=ctx.settings.get("timezone"),
                                         job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 3600})

    def start(self) -> None:
        # After the computer was off, approved posts that were due go out at the first queue run, a few minutes
        # after start (not an interval later); the guard still applies every limit, gap and work-hours rule.
        self.reschedule(first_queue_in=timedelta(minutes=3))
        self.sched.start()

    def reschedule(self, first_queue_in: timedelta | None = None) -> None:
        s = self.ctx.settings.all()
        for job, (_, key) in JOBS.items():
            extra = {}
            if job == "queue" and first_queue_in is not None:
                extra["next_run_time"] = datetime.now().astimezone() + first_queue_in
            self.sched.add_job(run_job, IntervalTrigger(hours=float(s[key])), args=[self.ctx, job], id=job,
                               replace_existing=True, **extra)
        self.sched.add_job(run_job, CronTrigger(hour=s["report_hour"], minute=55, timezone=s["timezone"]),
                           args=[self.ctx, "report"], id="report", replace_existing=True)

    def jobs(self) -> list[dict]:
        return [{"id": j.id, "next_run": j.next_run_time.isoformat() if j.next_run_time else None}
                for j in self.sched.get_jobs()]

    def shutdown(self) -> None:
        self.sched.shutdown(wait=False)
