"""Reply scheduler (Bug 1 fix): automatic reply generation, in-process.

Before this module, replies only happened when someone called
POST /api/v1/letters/process-due by hand — the App never calls it and
the backend had no timer, so a user who wrote a letter simply never
got a reply. This scheduler runs inside the same uvicorn process (the
Docker deployment is a single container, no host cron, no new service,
no new dependency):

- a daemon thread, started from the FastAPI lifespan in app/main.py;
- first pass immediately at startup, so a fresh deploy clears the
  backlog of already-due in-transit letters (including ones that have
  been waiting for days);
- then one pass every PENPAL_REPLY_INTERVAL_SECONDS (default 60),
  and wake() can pull a pass forward — the account's first letter
  is due within ~1 minute, so the send path wakes the scheduler
  instead of waiting for the next interval,
  sequential passes only — a slow pass is never run
  concurrently with the next one.

Each pass calls replies.process_all_due_replies (every device with a
due letter) and evolution.process_consolidation_pending (retrying
queued memory-consolidation jobs; its counts ride along in the pass
result as ``consolidation_pending`` and its failures never kill the
pass), logs the outcome, and records it in the scheduler_runs
table (counts only — see database.record_scheduler_run — surfaced in
the admin dashboard aggregates). A letter is only marked replied when
the LLM actually generated and stored a reply: with no LLM configured
the letter stays queued (llm_unavailable, counted, retried next pass);
an LLM error leaves the letter in_transit and the next pass retries
it. Nothing here ever fabricates a reply, and a failed pass never
silently drops a letter.

`process_fn` is injectable (tests / the thread both use it) so the
pass logic is testable without an LLM or a running thread.
"""
import logging
import os
import threading
from datetime import datetime, timezone

from . import database, embeddings, evolution
from .replies import _idle_generation_budget, process_all_due_replies

logger = logging.getLogger("penpal.scheduler")

DEFAULT_INTERVAL_SECONDS = 60
# Pending consolidation jobs reprocessed per pass (bounded so a
# large queue cannot starve reply generation; attempts are capped
# inside evolution.process_consolidation_pending).
CONSOLIDATION_PENDING_LIMIT = 20


def interval_seconds() -> int:
    """Pass interval in seconds; env override for tests / ops."""
    try:
        value = int(os.environ.get(
            "PENPAL_REPLY_INTERVAL_SECONDS", str(DEFAULT_INTERVAL_SECONDS)
        ))
    except ValueError:
        return DEFAULT_INTERVAL_SECONDS
    return max(1, value)


def run_scheduled_pass(day: str | None = None, process_fn=None) -> dict:
    """Run one scheduler pass synchronously and record it.

    Returns the aggregated result plus the persisted run's id and
    timestamps. Never raises for a per-device failure (those are
    counted); a top-level failure (e.g. the DB query itself) is
    recorded with `error` and re-raised nowhere — the thread logs it
    and carries on to the next pass.
    """
    started_at = datetime.now(timezone.utc).isoformat()
    error = None
    budget = None
    try:
        # One shared idle generation-call budget for the whole
        # pass: reply generation AND memory consolidation
        # (inline + pending) count against the same cap.
        budget = (_idle_generation_budget()
                  if process_fn is None else None)
        extra = ({"generation_budget": budget}
                 if process_fn is None else {})
        result = process_all_due_replies(
            day=day, process_fn=process_fn, **extra)
    except Exception as e:  # noqa: BLE001 — a pass must not kill the scheduler
        logger.exception("penpal scheduler pass failed")
        error = str(e)[:500]
        result = {
            "day": day or datetime.now(timezone.utc).date().isoformat(),
            "devices": 0, "processed": 0, "replied": 0, "queued": 0,
            "failed": 0, "llm_unavailable": False, "error_counts": {},
            "details": [],
        }
    # Wallet 1B: reclaim orphan reservations each pass.
    try:
        from . import usage_ledger as _usage_ledger
        result["usage_reservations_reclaimed"] = \
            _usage_ledger.reclaim_expired()
    except Exception:
        logger.exception("usage reservation reclaim failed")
    # Drain the interaction outbox every pass: persona advancement
    # for exchanges whose reply committed before a crash/restart.
    try:
        result["interaction_events"] = \
            evolution.process_interaction_events(call_budget=budget)
    except Exception:
        logger.exception("interaction outbox drain failed")
        result["interaction_events"] = {"error": "drain_failed"}
    # Drain the consolidation_pending queue every pass: jobs whose
    # structured output failed validation / publish are retried
    # here instead of waiting for a future letter. A failure in
    # this step is counted in the result and never kills the pass.
    try:
        result["consolidation_pending"] = \
            evolution.process_consolidation_pending(
                limit=CONSOLIDATION_PENDING_LIMIT,
                call_budget=budget)
    except Exception as e:  # noqa: BLE001 — must not kill the pass
        logger.exception("consolidation pending processing failed")
        result["consolidation_pending"] = {
            "processed": 0, "resolved": 0, "failed": 0, "skipped": 0,
            "memories_added": 0, "error": str(e)[:500],
        }
    # Batch 4: embedding backfill + anchor refresh every pass,
    # bounded; failures counted, never kill the pass, and reply
    # generation above never waits on embeddings.
    try:
        result["embedding_backfill"] = \
            embeddings.process_embedding_backfill()
    except Exception as e:  # noqa: BLE001
        logger.exception("embedding backfill failed")
        result["embedding_backfill"] = {"error": str(e)[:500]}
    try:
        result["anchors"] = database.refresh_all_anchors()
    except Exception as e:  # noqa: BLE001
        logger.exception("anchor refresh failed")
        result["anchors"] = {"error": str(e)[:500]}
    # Safety net for deletion_pending memories whose blocking
    # source recovered through a path with no deletion event:
    # re-evaluate every pass (idempotent, one scan when empty).
    try:
        result["deletion_pending_restored"] = len(
            database.reevaluate_deletion_pending_memories())
    except Exception as e:  # noqa: BLE001 — must not kill the pass
        logger.exception("deletion_pending re-evaluation failed")
        result["deletion_pending_restored"] = 0
        result["deletion_pending_error"] = str(e)[:500]
    finished_at = datetime.now(timezone.utc).isoformat()
    record = database.record_scheduler_run({
        "started_at": started_at,
        "finished_at": finished_at,
        "day": result["day"],
        "devices": result["devices"],
        "processed": result["processed"],
        "replied": result["replied"],
        "queued": result["queued"],
        "failed": result["failed"],
        "llm_unavailable": result["llm_unavailable"],
        "error_counts": result["error_counts"],
        "error": error,
    })
    logger.info(
        "penpal scheduler pass: day=%s devices=%s processed=%s replied=%s "
        "queued=%s failed=%s llm_unavailable=%s errors=%s "
        "consolidation_pending=%s run_id=%s",
        result["day"], result["devices"], result["processed"],
        result["replied"], result["queued"], result["failed"],
        result["llm_unavailable"], result["error_counts"],
        result.get("consolidation_pending"), record["id"],
    )
    return {**result, "run_id": record["id"], "started_at": started_at,
            "finished_at": finished_at, "error": error}


class ReplyScheduler:
    """Daemon-thread driver: first pass at once, then every interval."""

    def __init__(self, interval: int | None = None, process_fn=None):
        self.interval = interval if interval is not None else interval_seconds()
        self.process_fn = process_fn
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> "ReplyScheduler":
        if self.running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="penpal-reply-scheduler", daemon=True,
        )
        self._thread.start()
        return self

    def _loop(self) -> None:
        # First pass immediately: a fresh deploy clears the backlog of
        # already-due letters instead of making them wait another hour.
        while not self._stop.is_set():
            try:
                run_scheduled_pass(process_fn=self.process_fn)
            except Exception:  # noqa: BLE001 — run_scheduled_pass already logs; never die
                logger.exception("penpal scheduler pass raised unexpectedly")
            # Wait the interval, but wake promptly on stop()/wake().
            self._wake.wait(self.interval)
            self._wake.clear()

    def wake(self, delay_seconds: float = 0.0) -> None:
        """Pull the next pass forward (account-first letter due in
        ~30s must not wait out the interval)."""
        if delay_seconds > 0:
            timer = threading.Timer(delay_seconds, self._wake.set)
            timer.daemon = True
            timer.start()
        else:
            self._wake.set()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=timeout)


_scheduler: ReplyScheduler | None = None
_scheduler_lock = threading.Lock()


def start_scheduler(interval: int | None = None, process_fn=None) -> ReplyScheduler:
    """Start (or return) the process-wide scheduler. Idempotent: a
    second call while it is running returns the running instance."""
    global _scheduler
    with _scheduler_lock:
        if _scheduler is not None and _scheduler.running:
            return _scheduler
        _scheduler = ReplyScheduler(interval=interval, process_fn=process_fn)
        _scheduler.start()
        logger.info("penpal reply scheduler started (interval=%ss)", _scheduler.interval)
        return _scheduler


def stop_scheduler() -> None:
    global _scheduler
    with _scheduler_lock:
        scheduler, _scheduler = _scheduler, None
    if scheduler is not None:
        scheduler.stop()


def scheduler_status() -> dict:
    """Health/dashboard view: running state, interval, last pass."""
    summary = database.scheduler_summary()
    last = summary.get("last_run") or {}
    return {
        "running": _scheduler.running if _scheduler is not None else False,
        "interval_seconds": _scheduler.interval if _scheduler is not None else interval_seconds(),
        "runs": summary.get("runs", 0),
        "last_run_at": last.get("finished_at"),
        "last_run": last or None,
    }


def wake_scheduler(delay_seconds: float = 0.0) -> None:
    """Wake the running scheduler (no-op when not running, e.g.
    tests / one-shot passes)."""
    with _scheduler_lock:
        sched = _scheduler
    if sched is not None and sched.running:
        sched.wake(delay_seconds)
