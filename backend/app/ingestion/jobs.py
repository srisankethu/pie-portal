"""Sync as a background job: start it, watch it, and never start two.

A pull reads every invoice and bill individually, so a real organization's
first sync takes minutes. Doing that inside the request meant the browser sat
on a spinner with no idea whether the work had started, stalled or died — and a
second click was answered with "Sync is in progress", which says nothing about
*which* sync, since when, or how it is going.

So the run is dispatched to the background and the ``SyncRun`` row becomes the
thing the UI reads. That row already existed as the audit record; it now also
carries the live state, which is why there is no second job table. One row per
pull, written when it is queued and updated as it goes:

    QUEUED -> RUNNING -> OK | PARTIAL | FAILED

Three things this has to get right, all of them ways a job model rots:

**A dead job must not block the next one.** A process killed mid-pull cannot
write its own failure. Without a heartbeat its row stays RUNNING forever and
every later sync is refused as a duplicate — the worst outcome, because it
looks like the feature working. ``heartbeat_at`` is touched as the work
proceeds; a run whose heartbeat has gone cold is reaped and the new sync
proceeds.

**A second click must not start a second pull.** Two concurrent pulls of the
same books would double-fetch every document and race on the same rows. The
guard returns the *existing* job so the UI can show it, rather than raising an
error the screen has to translate.

**The background thread gets its own session.** The request's session is closed
the moment the response is sent; the job would then be writing through a dead
connection.

A thread by default, and a durable message where a deployment asks for one.
This paragraph used to argue for the thread from "a single uvicorn process with
no Redis and no worker", which was never quite true — the image has shipped
``--workers 2`` throughout — and is no longer true at all: ``compose.yaml`` runs
a ``worker`` container, and ``SYNC_DISPATCH=queue`` sends the dispatch through
``queued_messages`` (see ``app/messaging`` and ``docs/caching-and-queue.md``).

What the thread *is* honest about is its limit: ``_start_lock`` below is not
distributed, so it guards this process and says so rather than implying a
guarantee it cannot make. The thing that made the guard's absence matter — two
scheduler threads both deciding a pull was due — is now held by a database
lease (``app/leases.py``), and the reaping and status model did not change.

**The other half of that guard is in the database, and the lock is a fast path
in front of it.** A lease settles which process *schedules*; it says nothing
about two clicks arriving on two workers at once. Two partial unique indexes on
``sync_runs`` (``models.SyncRun.__table_args__``) allow at most one active run
per connection *among the rows that name one*, and at most one active
all-companies run per organization. ``start_sync`` catches the losing insert and
hands back the run that won, which is the same answer the lock gives in-process
— a caller cannot tell which layer decided it. The lock stays because winning
in-process is cheaper than a refused INSERT, and because it keeps the common
case a plain read-then-write.

**What the indexes do not cover, stated because the paragraph above is about a
sentence that once overclaimed.** An all-companies run carries a NULL
``connection_id`` and therefore lives in the *other* index, so nothing at the
database level stops it being active at the same time as a per-connection run
for a company it is pulling. That cross-exclusion is ``_active_for_start``
alone, and ``_active_for_start`` is still a read followed by an insert — the
exact shape the indexes were added to remove, surviving in the one case they
cannot express. Two workers can still start an umbrella pull and a
single-company pull for a company inside it. The writes are idempotent, so the
cost is duplicated Zoho calls against that company's rate limit rather than
wrong data. Closing it needs a single active-slot key both kinds of run compete
for, which is a schema change and its own commit.
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable, Iterator, Optional

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..clock import aware as _aware, now as _now, today as _clock_today
from ..config import settings
from ..domain import models, spec
from ..observability import logs
from ..repositories import LISTED_NOTE, LISTED_UNTIL_NOTE

log = logging.getLogger("pie_portal.sync_jobs")

#: States a run is still going through. Anything else is terminal.
ACTIVE = ("QUEUED", "RUNNING")

#: How long a RUNNING row may go without a heartbeat before it is treated as
#: dead. Generous on purpose: a slow Zoho page is not a crash, and reaping a
#: live job would let a second pull race the first. The job touches its
#: heartbeat at every phase boundary, and phases are minutes at worst.
STALE_AFTER = timedelta(minutes=10)

#: Serialises the start-a-job decision within this process. See the module
#: docstring: this is not a cross-process lock and is not claimed to be.
_start_lock = threading.Lock()


def is_stale(run: models.SyncRun, *, now: Optional[datetime] = None) -> bool:
    """Has this active run stopped reporting for itself?"""
    if run.status not in ACTIVE:
        return False
    now = now or _now()
    last = _aware(run.heartbeat_at) or _aware(run.started_at) or now
    return (now - last) > STALE_AFTER


def active_run(session: Session, organization_id: str, *,
               connection_id: Optional[str] = None,
               any_connection: bool = True) -> Optional[models.SyncRun]:
    """The sync currently in flight, if any.

    Two questions, deliberately kept distinct because they have different right
    answers:

    **"Is anything running?"** — ``any_connection=True``, the default. What the
    Data screen asks, because a person watching a progress bar wants to see
    whatever is actually happening.

    **"Is *this connection* already running?"** — pass ``connection_id`` with
    ``any_connection=False``. What ``start_sync`` asks, and the reason this
    parameter exists: the check used to be organization-wide, so syncing one
    Zoho company silently handed back the other company's in-flight job instead
    of starting anything. Three connected companies could only ever be pulled
    one after another, and the second click looked like it had worked.

    Reaps a dead one as a side effect rather than reporting it as live: a row
    nobody is updating is not a job in progress, and treating it as one locks
    syncing out until somebody edits the database.
    """
    stmt = (select(models.SyncRun)
            .where(models.SyncRun.organization_id == organization_id,
                   models.SyncRun.status.in_(ACTIVE)))
    if not any_connection:
        stmt = stmt.where(models.SyncRun.connection_id == connection_id)
    row = session.scalars(
        stmt.order_by(models.SyncRun.started_at.desc()).limit(1)).first()
    if row is None:
        return None
    if is_stale(row):
        log.warning("reaping stale sync run %s (last heartbeat %s)",
                    row.sync_run_id, row.heartbeat_at)
        row.status = "FAILED"
        row.phase = None
        row.error = (
            "This sync stopped reporting and was assumed dead — usually the "
            "server restarted mid-pull. Anything it had already written was "
            "kept; running it again carries on from there.")
        row.finished_at = _now()
        session.flush()
        return None
    return row


def active_runs(session: Session, organization_id: str) -> list[models.SyncRun]:
    """Every sync in flight, one per connection.

    ``active_run`` answers "is anything running" with a single row, which is the
    right answer for a headline and the wrong one for a screen that lists
    connections. Three connected Zoho companies can pull at once — that is the
    whole point of scoping the start guard by connection — and a status endpoint
    that reports one of them makes the other two invisible. The screen then has
    no way to show two progress bars, and no way to tell which company the one
    it *can* see belongs to.

    Stale rows are reaped here too, through ``active_run``, so a dead job does
    not hold a connection's button hostage.
    """
    rows = session.scalars(
        select(models.SyncRun)
        .where(models.SyncRun.organization_id == organization_id,
               models.SyncRun.status.in_(ACTIVE))
        .order_by(models.SyncRun.started_at.desc())).all()
    live: dict[Optional[str], models.SyncRun] = {}
    for row in rows:
        if is_stale(row):
            # One reaper, in `active_run`, rather than a second copy of the
            # same three assignments that could drift from it.
            active_run(session, organization_id,
                       connection_id=row.connection_id, any_connection=False)
            continue
        # Newest first from the query, so the first row seen for a connection is
        # the one to report. A second would be a bug in the start guard, and
        # showing the older one would hide it.
        live.setdefault(row.connection_id, row)
    return list(live.values())


def last_finished_run(session: Session, organization_id: str) -> Optional[models.SyncRun]:
    """The most recent run that actually ended, whatever the outcome."""
    return session.scalars(
        select(models.SyncRun)
        .where(models.SyncRun.organization_id == organization_id,
               models.SyncRun.status.notin_(ACTIVE))
        .order_by(models.SyncRun.started_at.desc())
        .limit(1)).first()


def last_successful_run(session: Session, organization_id: str) -> Optional[models.SyncRun]:
    """The last one that finished cleanly — 'last successful sync' on screen.

    PARTIAL is excluded: it wrote rows, but it did not finish, and calling it
    the last successful sync would overstate what is actually held.
    """
    return session.scalars(
        select(models.SyncRun)
        .where(models.SyncRun.organization_id == organization_id,
               models.SyncRun.status == "OK")
        .order_by(models.SyncRun.started_at.desc())
        .limit(1)).first()


#: The entity counters a run keeps of rows it actually wrote. Named once
#: because two readers add them up, and a list that drifted between them would
#: make the same run report two different totals. All are non-nullable integer
#: columns, so this sums real values — no ``or 0`` hiding a missing one.
#:
#: Three columns are deliberately outside it. ``documents_fetched`` and
#: ``documents_resumed`` count what was *read* from the source, which is the
#: other side of the ledger and is reported separately; ``assignments`` counts
#: links drawn between rows already written, so adding it would count the same
#: pull twice.
RECORD_COUNTERS = ("customers", "products", "sales_txns", "cost_records",
                   "vendors", "stock_snapshots", "payments", "purchase_orders",
                   "sales_orders", "vendor_payments")


def records_written(run: models.SyncRun) -> int:
    """How many rows of read model this run wrote."""
    return sum(getattr(run, name) for name in RECORD_COUNTERS)


def unfinished_runs(session: Session, *,
                    organization_id: Optional[str] = None) -> list[models.SyncRun]:
    """Every run the table still calls active — **read-only, and unreaped**.

    ``active_run`` and ``active_runs`` answer the same question for the paths
    that need the *slot*: they mark a run that stopped reporting as FAILED,
    because a dead row must not lock the next sync out. This one does not, and
    the difference is deliberate rather than an oversight.

    A reporting endpoint is a GET that any manager may poll every thirty
    seconds. Reaping from there would mean an observability screen deciding
    somebody else's job had died and writing that verdict — a side effect the
    caller never asked for, on a read path, racing whichever worker actually
    owns the run. So this reads, and the caller splits live from stalled with
    ``is_stale``. Both are reported: a stalled run counted as active would
    overstate what is happening, and one dropped silently would understate it.

    ``organization_id`` omitted means every organization, which is what a
    deployment-wide capacity figure needs. Anything tenant-facing passes it.
    """
    stmt = select(models.SyncRun).where(models.SyncRun.status.in_(ACTIVE))
    if organization_id is not None:
        stmt = stmt.where(models.SyncRun.organization_id == organization_id)
    return list(session.scalars(stmt.order_by(models.SyncRun.started_at.desc())).all())


def runs_touching(session: Session, organization_id: str,
                  since: datetime) -> list[models.SyncRun]:
    """Runs of one organization that began *or ended* inside a window.

    Not keyed on ``started_at`` alone. ``finished_at`` alone would be worse —
    it is nullable, so a window built on it silently drops every run still
    going and every row a dead process left without an end time — but
    ``started_at`` alone loses the mirror case, and that one is the case an
    operator cares about most: a first-time backfill that begins Monday 09:00
    and fails Tuesday 14:00 is 30 hours old at Tuesday 15:00, so a
    started-in-the-last-24h window reports zero failures for the day it failed.

    The disjunction catches both. A long run still in flight, begun before the
    window, is deliberately absent from here and reported in the active block
    instead: it is current state, not something that happened in the window.
    """
    return list(session.scalars(
        select(models.SyncRun)
        .where(models.SyncRun.organization_id == organization_id,
               or_(models.SyncRun.started_at >= since,
                   models.SyncRun.finished_at >= since))
        .order_by(models.SyncRun.started_at.desc())).all())


def last_run(session: Session, organization_id: str, *,
             status: Optional[str] = None) -> Optional[models.SyncRun]:
    """The most recent run, optionally of one status. ``None`` if there is none.

    The anchor that lets a caller tell "nothing was due" from "nothing has
    happened for a week". A window count of zero is the same integer either
    way; the date of the last success is not.
    """
    stmt = (select(models.SyncRun)
            .where(models.SyncRun.organization_id == organization_id))
    if status is not None:
        stmt = stmt.where(models.SyncRun.status == status)
    return session.scalars(
        stmt.order_by(models.SyncRun.started_at.desc()).limit(1)).first()


# ── slicing a long pull into calendar windows ───────────────────────────────
#
# Two things this buys, and one it does not.
#
# **A denominator that is real.** Zoho does not say how many documents it will
# return until they have been paged through, so a percentage of documents would
# be invented. The number of months between the start date and today is known
# before the first call, so "month 7 of 18" is a fact. It is a measure of
# calendar coverage, not of remaining time — months are not equal in volume, and
# the screen says so rather than implying an ETA.
#
# **Far fewer calls.** The window is sent to Zoho as a list filter instead of
# being applied after the fact, so a slice asks for its own months rather than
# every source walking the company's entire ledger and discarding most of it.
#
# What it does not buy is atomicity. A pull that dies in month 12 has genuinely
# written months 1–11, which is the behaviour that already made a resumed sync
# cheap; slicing makes the boundary explicit rather than introducing it.

#: Windows longer than this are not worth the extra round trips.
MAX_WINDOWS = 60


def resolve_since(value: Optional[date]) -> date:
    """A concrete start date, always.

    ``since`` used to be allowed to stay None and the client filled it in with
    a rolling window at request time. Slicing needs a real lower bound before
    the first call — and a run row that records "rolling window" cannot later
    say which months it actually read.
    """
    return value or (_clock_today() - timedelta(days=settings.ZOHO_HISTORY_DAYS))


def _add_months(d: date, n: int) -> date:
    total = d.year * 12 + (d.month - 1) + n
    return date(total // 12, total % 12 + 1, 1)


def plan_windows(since: date, until: Optional[date] = None,
                 step_months: int = 1) -> list[tuple[date, date]]:
    """Split [since, until] into inclusive calendar slices, oldest first.

    Oldest first on purpose: a pull that is interrupted should leave the
    *history* in place and the recent end missing, because the recent end is
    what the next run will fetch anyway and what the detectors need last.

    Returns a single window when the range is short enough that slicing would
    cost more round trips than it saves.
    """
    until = until or _clock_today()
    if until < since:
        return [(since, since)]

    months = (until.year - since.year) * 12 + (until.month - since.month) + 1
    if months <= 1 or step_months <= 0:
        return [(since, until)]

    # Keep the number of slices sane on a very long history by widening them
    # rather than by refusing to slice at all.
    while months / step_months > MAX_WINDOWS:
        step_months += 1

    windows: list[tuple[date, date]] = []
    start = since
    while start <= until:
        boundary = _add_months(date(start.year, start.month, 1), step_months)
        end = min(boundary - timedelta(days=1), until)
        windows.append((start, end))
        start = end + timedelta(days=1)
    return windows


def persist_log(session: Session, run: models.SyncRun,
                run_log: Optional["logs.RunLog"] = None) -> int:
    """Write whatever this run has logged since the last call. Returns the count.

    Called at every phase boundary rather than once at the end, for the reason
    ``phase`` commits rather than flushes: a log nobody can read until the job
    is over is no use to somebody watching an hour-long pull to see whether it
    is still moving. Written through the caller's session so it lands on the
    same commit as the phase it belongs to.

    Best-effort, like ``_persist_skips`` and for the same reason: this is the
    account of a pull, and failing a pull that has written real trade in order
    to protect its diary would be the tail wagging the dog. A SAVEPOINT keeps
    a failure here from undoing the counters the caller has just written.

    ``run_log`` defaults to whatever this thread is capturing, so callers that
    never think about logging do the right thing and callers in a test can pass
    one explicitly.
    """
    run_log = run_log if run_log is not None else logs.current_run_log()
    if run_log is None:
        return 0
    pending = run_log.drain()
    if not pending:
        return 0
    try:
        with session.begin_nested():
            for offset, line in enumerate(pending):
                session.add(models.SyncRunLog(
                    organization_id=run.organization_id,
                    sync_run_id=run.sync_run_id,
                    seq=run_log.written + offset,
                    at=line.at,
                    level=line.level[:16],
                    logger=line.logger[:128],
                    message=line.message))
            session.flush()
        run_log.written += len(pending)
        return len(pending)
    except Exception:  # noqa: BLE001 — the pull's own rows matter more
        # Deliberately not `log.exception`: this thread's log handler would
        # capture that record into the very buffer that just failed to store,
        # and the next flush would try to write it again.
        #
        # The lines go back on the front of the buffer rather than being
        # dropped. This path is reached exactly when the session has been
        # poisoned by somebody else's failed write — which is when the lines
        # explaining that failure are worth the most — and `run_job` closes by
        # flushing what is left through a session of its own. `written` is not
        # advanced, so they keep the sequence numbers they were going to have.
        run_log.lines[:0] = pending
        return 0


def _persist_log_separately(sync_run_id: str, run_log: "logs.RunLog") -> None:
    """The last lines of a run, on a session of the run's own.

    The tail of a failed job — the traceback above all — is emitted *after* the
    final phase boundary, and often on a session that has just been rolled back
    or is otherwise unusable. So the closing write gets a fresh session rather
    than gambling on the state of the one the job was holding. This is the
    write that makes a failure legible, and it is the one most likely to be
    happening in a wreck.
    """
    from ..db import SessionLocal

    if not run_log.lines:
        return
    session = SessionLocal()
    try:
        run = session.get(models.SyncRun, sync_run_id)
        if run is None:
            return
        persist_log(session, run, run_log)
        session.commit()
    except Exception:  # noqa: BLE001
        log.exception("could not store the closing log lines of sync run %s",
                      sync_run_id)
    finally:
        session.close()


def _persist_skips(session: Session, run: models.SyncRun,
                   pulls: list[tuple[Optional[str], list[dict]]]) -> None:
    """Write every skipped row of this run, not a sample of them.

    ``run.skipped_sample`` keeps the first twenty for the status card to render
    without a second request. Twenty is a preview: a run reporting 1,304 skips
    persisted 20 and lost 1,284 when the process ended, so the one question
    worth asking — *which* rows, and what do they have in common — had no answer
    anywhere in the system. These rows are what make the list exportable, and an
    export is what makes it fixable.

    ``pulls`` is per connected company rather than the merged report, because
    the merge concatenates the lists and drops which book each came from. For a
    business running three legal entities that is the first thing to know about
    1,304 skips: one company's item master, or all three.

    Uncapped on purpose. A cap here is the same defect one order of magnitude
    up — the screen would report a complete export that silently was not one,
    and a partial reconciliation reads as a clean one. Rows are small and a run
    that skips enough of them to be a storage problem is a run whose skips are
    the most valuable thing it produced.

    Best-effort: this is the audit trail of a pull that has already written its
    rows, and failing the run over it would discard real imported trade to
    protect a report about what was not imported.
    """
    try:
        # A SAVEPOINT, so a failure here undoes these inserts and *only* these.
        # A plain rollback would discard the counters the caller has just
        # written onto the run row and not yet flushed — losing the audit trail
        # of a successful pull to protect the report about its skips.
        with session.begin_nested():
            # Idempotent for a re-run against the same row (a resumed job).
            session.query(models.SyncSkip).filter_by(
                sync_run_id=run.sync_run_id).delete(synchronize_session=False)
            _insert_skips(session, run, pulls)
        session.flush()
    except Exception:  # noqa: BLE001 — the pull's own rows matter more
        log.exception("could not persist the skipped rows for run %s",
                      run.sync_run_id)


def _insert_skips(session: Session, run: models.SyncRun,
                  pulls: list[tuple[Optional[str], list[dict]]]) -> None:
    """One ``SyncSkip`` per reported skip, numbered in the order they were met."""
    seq = 0
    for connection_id, skipped in pulls:
        for row in skipped:
            ctx = row.get("context") or {}
            session.add(models.SyncSkip(
                organization_id=run.organization_id,
                sync_run_id=run.sync_run_id,
                connection_id=connection_id,
                seq=seq,
                kind=str(row.get("kind") or "")[:32],
                ref=str(row.get("ref") or "")[:255],
                code=str(row.get("code") or "")[:64],
                detail=str(row.get("detail") or "")[:512],
                missing_id=_clip(ctx.get("missing_id"), 64),
                label=_clip(ctx.get("label"), 255),
                sku=_clip(ctx.get("sku"), 128),
                document=_clip(ctx.get("document"), 128),
                document_date=_clip(ctx.get("document_date"), 32),
                party=_clip(ctx.get("party"), 255),
                qty=_decimal(ctx.get("qty")),
                line_value=_decimal(ctx.get("line_value")),
                fix=str(ctx.get("fix")) if ctx.get("fix") else None,
            ))
            seq += 1


def _clip(value: object, length: int) -> Optional[str]:
    text = str(value).strip() if value not in (None, "") else ""
    return text[:length] or None


def _decimal(value: object) -> Optional[Decimal]:
    """A quantity or a line value as ``Decimal``, or nothing.

    Nothing rather than zero when the source did not say: a missing quantity and
    a quantity of zero are different facts, and an export that writes 0 for both
    invites somebody to reconcile against a number the document never carried.
    """
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _window_label(start: date, end: date) -> str:
    """What the slice is called on screen: 'Mar 2025', or a range if wider."""
    if (start.year, start.month) == (end.year, end.month):
        return start.strftime("%b %Y")
    return f"{start.strftime('%b %Y')} – {end.strftime('%b %Y')}"


# ── the work itself ─────────────────────────────────────────────────────────
#: Where a run records that it read the masters and the shelf, keyed by the
#: connection it read them for. On the run row rather than in a column of its
#: own: it is a fact about one pull, the run row is already the audit record of
#: a pull, and a column would be a migration for a cache marker.
CATALOGUE_READ_NOTE = "catalogue_read_at"


def catalogue_due(session: Session, organization_id: str,
                  connection_id: Optional[str], *, today: date,
                  full: bool, incremental: bool) -> bool:
    """Whether this pull should read the masters and the per-location shelf.

    They are the dominant cost of a sync and they are a **daily** reading. On a
    live book: 13 pages of customers, 76 of items, 13 of suppliers, then one
    `itemdetails` call per hundred items — about five minutes of listing and
    152 more calls against a pacer that allows ninety a minute. The documents
    that pull was actually asked for, one day of them, took thirty seconds.

    Nothing about that work is wasted the first time. It is wasted the *second*
    time in one day, because every row it writes is keyed and upserted by day:
    `StockSnapshot`, `StockLocationSnapshot`, and the master rows themselves,
    which are refreshed in place. A second sync at 15:00 spends twenty minutes
    rewriting what the 09:00 sync wrote.

    So: read them when this is a full sync (which re-reads everything by
    definition), when the listing is not incremental (the reconciliation pass,
    which is meant to be complete), or when no run has read them for this
    connection today. Otherwise go straight to the documents.

    What this does **not** defer: an item a document names and the master does
    not hold is still fetched by id, so no line goes unresolved for want of
    this pass. See `SyncService._resolve_product`.
    """
    if full or not incremental:
        return True
    rows = session.scalars(
        select(models.SyncRun)
        .where(models.SyncRun.organization_id == organization_id,
               models.SyncRun.status.in_(("OK", "PARTIAL")))
        .order_by(models.SyncRun.started_at.desc())
        .limit(_CATALOGUE_LOOKBACK)).all()
    stamp = today.isoformat()
    for row in rows:
        read = (row.notes or {}).get(CATALOGUE_READ_NOTE) or {}
        if isinstance(read, dict) and read.get(connection_id or "") == stamp:
            return False
    return True


#: Where a run records how each connected company's own pull ended, keyed by the
#: connection: ``{"status": OK | PARTIAL | FAILED, "error": str | None}``. A
#: company missing from it was not attempted. The newest run naming a connection
#: here is the last look at that company, whichever kind of run it was.
COMPANIES_NOTE = "companies"

#: How many recent runs to look back through for today's reading. A handful:
#: the question is "did *a* run do this today", and today's runs are the newest
#: rows there are. Deliberately not "every run today" — an organization pulling
#: three companies every hour would make that a growing scan for a boolean.
_CATALOGUE_LOOKBACK = 40


def _revive(session: Session, run: models.SyncRun) -> models.SyncRun:
    """Make the session usable again if a rejected write left it dead.

    A failed flush puts the transaction in a state where *every* later
    statement raises ``PendingRollbackError`` until somebody rolls back — and
    that includes reloading an expired attribute, which is how the block whose
    only job is to record the run died on ``run.sync_run_id``. An hour-long
    pull that had already imported every customer, item and invoice ended with
    no counters, no skips and no phase, because a derived signal would not fit
    in a column.

    Rolling back discards nothing that was not already lost: the last
    successful commit was the previous phase boundary, and everything after it
    is what the database has already refused. The run row is re-read because a
    rollback expires it.

    A no-op on a healthy session, which is why it is safe to call twice.
    """
    if session.is_active:
        return run
    log.warning("the sync session was left unusable by a refused write; rolling "
                "back so this run can still record what it did")
    session.rollback()
    return session.get(models.SyncRun, run.sync_run_id) or run


def execute_sync(session: Session, run: models.SyncRun, *,
                 since: Optional[date] = None, full: bool = False,
                 connection_id: Optional[str] = None,
                 analysis: bool = True, incremental: bool = True) -> dict:
    """Pull, detect, recompute, decide — the whole cycle, against one run row.

    Lifted out of the request handler unchanged in behaviour so that the
    background job and any scripted caller share one implementation. It updates
    the run as it goes, which is what makes the job observable at all.

    ``analysis=False`` stops after the pull. That is for a caller pulling
    several connections at once: every phase after the pull is scoped to
    the *organization*, not to the connection, so running them per-connection is
    both wasteful and wrong — see ``execute_analysis``. Such a caller runs them
    once, after every pull has landed. Nothing else should pass it.

    Never raises: a sync that fails must leave a row saying so, because a job
    that vanishes is indistinguishable from one that never started.
    """
    from ..seed import ensure_org_and_users
    from .sync import SyncReport, SyncService, get_source

    org = run.organization_id
    since = resolve_since(since)
    # Recorded on the row, so it says which window it read rather than
    # "rolling window" — which is unanswerable once the pull is over.
    run.since = since

    def phase(name: str) -> None:
        """Record what is happening, prove the job is alive, and end the write.
        A company erased while its pull was running stops here.

        ``commit``, not ``flush``, and the difference is the whole point twice
        over.

        A flush writes inside the open transaction, so no other connection can
        see it. The entire pull used to run in one transaction with a single
        commit at the very end, which meant the progress this function records
        was invisible until the sync was already over — the window counter sat
        at 0 for the whole run and then jumped to 18. The screen that polls for
        it was reading a number that could not move.

        The same single transaction is why a sync made the rest of the app
        unusable on SQLite. A large write spills its page cache, escalates to an
        EXCLUSIVE lock, and holds it until commit; in rollback-journal mode that
        blocks every reader, so requests — including ``/api/health`` — failed
        with "database is locked" for the duration. Committing at each phase
        boundary keeps the write windows short.

        Committing part-way also makes an interrupted pull behave the way this
        module already claimed it did: a run that dies in month 12 has genuinely
        written months 1–11. That was the documented design and was not true,
        because nothing had been committed.
        """
        log.info("phase: %s", name)
        run.phase = name
        run.heartbeat_at = _now()
        # The run's own log, written on the same commit as the phase it belongs
        # to — so somebody watching an hour-long pull can read what it is doing
        # rather than waiting for it to be over to find out.
        persist_log(session, run)
        session.commit()
        refuse_if_erased(session, org)

    run.status = "RUNNING"

    demo_removed: dict[str, int] = {}
    analysis_notes: dict = {}
    # Held so the `finally` can restate it after a rollback: rolling the session
    # back expires the run row, and the assignments made in `except` go with it.
    failure: Optional[BaseException] = None
    svc: Optional[SyncService] = None
    report = SyncReport(organization_id=org)   # placeholder until a source resolves
    # Every company's service, from the moment it exists, so the `finally` can
    # report what one had read when it was stopped. `finished` is the ones that
    # reached the end, and `failed` the ones that did not, with why.
    services: list[SyncService] = []
    finished: list[SyncService] = []
    failed: list[tuple[_Target, Exception]] = []

    def merged() -> SyncReport:
        total = SyncReport(organization_id=org)
        for s_ in services:
            total.merge(s_.report)
        return total

    try:
        phase("Starting")
        ensure_org_and_users(session)

        if settings.ZOHO_SOURCE == "api":
            # A real sync means a real Zoho account is linked — any demo/sample
            # rows and the decisions built from them must not go on sitting
            # alongside real data. Demo rows carry fixed ids no live sync ever
            # produces, so this never touches a real Zoho record. Best-effort:
            # a purge problem must not block the pull.
            try:
                from ..demo import purge_demo_seed
                demo_removed = purge_demo_seed(session, org)
            except Exception:  # noqa: BLE001
                log.exception("demo-data purge failed; continuing with the sync")

        phase("Connecting to the books")

        def source_for(start: date, end: Optional[date], conn: Optional[str]):
            """One source per window, each asking Zoho only for its own months."""
            kwargs = {"since": start}
            if conn:
                kwargs["connection_id"] = conn
            src = get_source(session, org, **kwargs)
            # Only the live client can be bounded above; the fixture source has
            # no window to speak of and is left alone.
            if end is not None and hasattr(src, "_until"):
                src._until = end
            return src

        # Which books this run covers. Naming a connection means that one;
        # naming none means *every enabled one*, which is what the button
        # labelled "Sync every company" has always claimed and never did.
        #
        # What it did instead: `get_zoho_credentials` with no connection falls
        # back to the organization's *first* enabled row, so a three-company
        # organization pulled one company and the other two stayed empty for
        # ever. The rows it wrote also carried no connection at all, and a row
        # with no connection belongs to no company — so the Company filter,
        # which builds its options from the rows, had nothing to offer and hid
        # itself. Two different reasons for the same symptom: one connector
        # visible in a product built for three.
        targets = _sync_targets(session, org, connection_id)
        several = len(targets) > 1

        # To the end of the business's own day. The server's is UTC, and until
        # 05:30 in India that is yesterday: an invoice raised this morning is
        # dated after the last window and is not listed.
        org_row = session.get(models.Organization, org)
        today = _clock_today(getattr(org_row, "timezone", None) or None)
        windows = plan_windows(since, today)
        # Per company, because that is what the progress counter is counting.
        run.windows_total = len(windows) * len(targets)
        run.windows_done = 0

        def pull(target: _Target) -> None:
            """One company's whole pull, start to finish."""
            nonlocal svc
            # Named in every phase line, so a pull that takes minutes says which
            # company it is on rather than reading the same six phases three
            # times over.
            book = f" · {target.label}" if several and target.label else ""

            # The connection this service writes on behalf of, so every row it
            # upserts says which connected company it came from. A NULL
            # connection resolves to no company at all, which is what left the
            # Stock and Customers screens able to name the connector ("Zoho")
            # and never the book.
            due = catalogue_due(session, org, target.connection_id,
                                today=today, full=full,
                                incremental=incremental)
            svc = SyncService(session, source_for(since, None, target.connection_id), org,
                              resume=not full, on_phase=phase,
                              connector=target.connector,
                              connection_id=target.connection_id,
                              incremental=incremental,
                              catalogue_due=due)
            services.append(svc)
            # Every company: the cursor a full re-read clears is this
            # connection's own, and one left standing would have its documents
            # skipped as already held.
            svc.begin()
            # Customers and items are the whole master list whatever the window,
            # so they are read once per company rather than once per slice.
            svc.run_reference()

            for start, end in windows:
                label = _window_label(start, end)
                svc.run_documents(source_for(start, end, target.connection_id),
                                  label=f"{label}{book}")
                run.windows_done += 1
                # Committed per window so a watcher sees the count move, and so
                # an interrupted pull records how far it actually got.
                phase(f"Read {label}{book}")

            # After the documents, because payments resolve to customers the
            # document pass may have created, and stock resolves to products.
            svc.run_supply()
            finished.append(svc)

        for target in targets:
            try:
                pull(target)
            except OrganizationErased:
                raise          # of the whole organization, not of one company
            except Exception as e:  # noqa: BLE001 — one company, not the run
                # The companies are separate books behind separate sign-ins, so
                # one that refuses says nothing about the next. A run aimed at
                # one company has no next, and fails the way it always has.
                failed.append((target, e))
                if not several:
                    raise
                log.exception("the pull of %s failed; carrying on with the "
                              "other companies", target.label or target.connection_id)
                run = _revive(session, run)
        if not finished:
            raise failed[0][1]

        # Assignments run per company, each against its own book. They used to
        # run once, on the last service, because customers were pooled across
        # the organization and one pass covered everybody — which also meant
        # one book's salesperson ids were looked up in another book's user
        # list, and every miss was reported as that company's problem. Now that
        # a service's customers are its own, the last service's pass would
        # cover only the last book; every service closes out its own.
        for svc_done in finished:
            svc_done.finish()

        report = merged()
        session.flush()

        if analysis:
            analysis_notes = execute_analysis(
                session, run, org,
                customer_ids=(report.touched_customer_ids or None),
                product_ids=(sorted(report.touched_product_ids) or None),
                timezone=svc.timezone() if svc else None, on_phase=phase)
        else:
            # Handed back so the caller that skipped the analysis can run it
            # once, for the union of everything its parallel pulls touched.
            analysis_notes = {
                "pull_only": True,
                "touched_customer_ids": sorted(report.touched_customer_ids or []),
                "touched_product_ids": sorted(report.touched_product_ids or []),
            }
        run.status = "PARTIAL" if failed else "OK"
    except Exception as e:  # noqa: BLE001 — a failed sync must be visible, not silent
        log.exception("sync failed")
        report = merged()
        failure = e
        # Before writing anything onto the row: a rejected flush leaves the
        # transaction unusable, and assignments made on it are discarded.
        run = _revive(session, run)
        run.status = "PARTIAL" if report.wrote_anything else "FAILED"
        run.error = f"{type(e).__name__}: {e}"[:1000]
    finally:
        # Again here, and not only in `except`, because a write can be refused
        # without an exception reaching this far — a stage that swallows its own
        # failure leaves the same unusable session behind, and everything below
        # this line would then raise on the first attribute it read.
        run = _revive(session, run)
        if failure is not None and not run.error:
            run.status = "PARTIAL" if report.wrote_anything else "FAILED"
            run.error = f"{type(failure).__name__}: {failure}"[:1000]
        if finished and failed:
            # Which company, because the remedy is that company's: the run's
            # own status says only that something was left unread.
            named = [f"{t.label or t.connection_id}: {type(e).__name__}: {e}"
                     for t, e in failed]
            run.error = "; ".join(
                named + ([run.error] if failure is not None else []))[:1000]
        # Counters come from the report either way: a run that wrote 336 sales
        # lines and then died wrote 336 sales lines, and saying zero would make
        # the database unreadable from its own audit trail.
        run.customers = report.customers
        run.products = report.products
        run.sales_txns = report.sales_txns
        run.cost_records = report.cost_records
        run.assignments = report.assignments
        run.vendors = report.vendors
        run.stock_snapshots = report.stock_snapshots
        run.payments = report.payments
        run.purchase_orders = report.purchase_orders
        run.sales_orders = report.sales_orders
        run.vendor_payments = report.vendor_payments
        run.documents_fetched = report.documents_fetched or getattr(
            svc.source if svc is not None else None, "documents_fetched", 0)
        run.documents_resumed = report.documents_resumed or getattr(
            svc.source if svc is not None else None, "documents_resumed", 0)
        # Whether this run was a backfill, and how much of one. A widened
        # window costs list calls over the months it had never covered; a run
        # that reports zero here read nothing it had not already read, which is
        # the difference between "the backfill worked" and "the backfill was a
        # no-op" — indistinguishable from the outside until now.
        #
        # Collected here and assigned once, at the end: written onto the row as
        # they are met, these were replaced by that last assignment, and the
        # daily reading below was taken on every sync for want of its own mark.
        notes: dict = {}
        if report.windows_listed_in_full:
            notes["windows_listed_in_full"] = report.windows_listed_in_full
        # Which companies' masters and shelf this run actually read, and on what
        # day — the fact the next sync reads to decide whether today's reading
        # has been taken. Per connection, because three connected companies are
        # three books and one of them being read says nothing about the others.
        # Only the pulls that ended: one cut short may have stopped inside the
        # item list. The business's day, which is what the shelf is dated by.
        read_today = {
            (s_done.connection_id or ""): today.isoformat()
            for s_done in finished if s_done.report.catalogue_read
        }
        if read_today:
            notes[CATALOGUE_READ_NOTE] = read_today
        run.skipped_count = len(report.skipped)
        run.skipped_sample = report.skipped[:20]
        # And the whole list, per company, in its own table — the sample above
        # is what the status card paints, not the record. A run that died still
        # writes the skips it had already met, for the reason the counters above
        # come from the report either way: a pull that skipped 300 rows and then
        # failed skipped 300 rows.
        pulls: list[tuple[Optional[str], list[dict]]] = [
            (s.connection_id, s.report.skipped) for s in services]
        _persist_skips(session, run, pulls)
        # Capped, but on *distinct problems* rather than on rows: forty things
        # to fix is a long afternoon, four hundred identical lines is one.
        #
        # A phase of the derived analysis that failed is one of those problems,
        # and it belongs on the same list rather than in a notes blob nobody
        # opens: a pull whose signals silently stopped being detected looks
        # exactly like a book with nothing to say about it.
        run.unresolved = (analysis_gaps(analysis_notes) + report.unresolved())[:40]
        run.phase = None
        run.finished_at = _now()
        run.heartbeat_at = _now()
        # Persisted rather than returned: the caller that asked for this sync
        # got its response minutes ago, so the row is what the screen reads.
        if any(demo_removed.values()):
            notes["demo_data_removed"] = demo_removed
        # Merged, not assigned over. The analysis phases used to write their own
        # summaries onto ``run.notes`` inside the try block and this block then
        # replaced the whole dict — so "state" and "opportunities" were built,
        # stored, and silently discarded before anything could read them. They
        # now come back as a return value, which is harder to drop by accident.
        notes.update(analysis_notes)
        # What the quote pull read, and what the date gate cost it.
        #
        # In ``notes`` rather than in a ``sync_runs`` column, which is the
        # convention the two most recent pulls set — credit notes and locations
        # added none — and a schema change per pull is not worth a number the
        # run report already carries.
        #
        # ``undated`` is the half that must not be silent. A quote whose ERP
        # status says accepted or declined but which carries no decision date is
        # stored unrecorded rather than as a dated-looking win or loss, and a
        # rule that discards evidence has to say how often it fires. Expected to
        # be zero; a number that climbs is a question for Zoho, not a reason to
        # relax the gate.
        if (report.quote_documents or report.quote_documents_undated
                or report.quote_documents_unreadable_view):
            notes["quotes"] = {
                "read": report.quote_documents,
                "lines": report.quote_document_lines,
                "undated_decisions": report.quote_documents_undated,
                # How often a read receipt could not be placed on the UTC
                # line. The document is kept and the stamp dropped — the
                # quote is worth more than the field — and a rule that
                # discards evidence has to say how often it fires, which is
                # the same argument ``undated_decisions`` above is here for.
                # It was counted on the report and never persisted, so
                # nobody could see it climb.
                "unreadable_view_stamps": report.quote_documents_unreadable_view,
            }
        # What the deletion sweep removed, by kind. It was appended to the
        # report and never persisted, so the one mitigation the sweep offers —
        # a retired quote leaves a person's loss reason dangling *and counted*
        # — counted into a value nobody could read afterwards. A number that
        # is only ever on an in-memory report is not a number anyone saw.
        if report.retired:
            by_kind: dict[str, int] = {}
            for row in report.retired:
                by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1
            notes["retired"] = by_kind
        # What this run read to the end, per connected company: the evidence the
        # next incremental listing needs before it may stop early. Only on a run
        # that finished. One cut short has committed its newest documents and
        # not the ones beneath them, and vouching for it is how a retry came to
        # report success having skipped everything the first attempt missed.
        if run.status == "OK":
            notes[LISTED_NOTE] = {
                (done.connection_id or ""): sorted(
                    kind for kind, whole in done.report.listings_finished.items()
                    if whole)
                for done in services}
            notes[LISTED_UNTIL_NOTE] = windows[-1][1].isoformat()
        # How each company's own pull ended. The run carries one status for all
        # of them, and that cannot say whose figures are the old ones.
        notes[COMPANIES_NOTE] = {
            **{(done.connection_id or ""): {"status": "OK", "error": None}
               for done in finished},
            **{(t.connection_id or ""): {
                "status": ("PARTIAL" if any(
                    s_.report.wrote_anything for s_ in services
                    if s_.connection_id == t.connection_id) else "FAILED"),
                "error": f"{type(e).__name__}: {e}"[:300]}
               for t, e in failed}}
        run.notes = notes
        # Everything logged since the last phase boundary, the traceback of a
        # failed run included. The caller commits; `run_job` writes anything
        # emitted after this on a session of its own, because a run that died
        # may have left this one unusable.
        persist_log(session, run)
        session.flush()

    return dict(run.notes or {})


@contextmanager
def _isolated(session: Session, label: str, notes: dict) -> Iterator[None]:
    """Run one derived-analysis phase so a failure costs that phase and no more.

    Two things, and the codebase already believed it had both.

    **A SAVEPOINT.** ``execute_analysis`` called its phases "best-effort" and
    wrapped them in ``try/except``, which is not the same thing on a database
    that fails a whole transaction. When a row Postgres rejects is written here,
    the flush poisons the session; every later statement — including the
    ``finally`` that records how the pull went — raises ``PendingRollbackError``
    on a session nobody rolled back. An hour-long pull that had already imported
    every invoice ended as a crash with no counters, because a *derived* signal
    would not fit in a column.

    **A flush inside it.** The ``try`` caught nothing, because nothing failed
    inside it: ORM writes go out at the next commit, which is the *next phase*.
    So the exception was raised in the phase after the one that caused it, from
    a block with no handler. Flushing here forces the failure to happen where it
    can be attributed and rolled back.

    Reported, not swallowed. The pull's own rows are the expensive thing and are
    kept; the gap is named in ``notes`` and surfaces on the run as an unresolved
    item, because an analysis that quietly stops running looks exactly like an
    analysis with nothing to say.
    """
    try:
        with session.begin_nested():
            yield
            # Inside the SAVEPOINT deliberately: this is what makes the failure
            # land here rather than at the next phase's commit.
            session.flush()
    except Exception as exc:  # noqa: BLE001 — the pull's own rows matter more
        log.exception("%s failed; the pull itself is kept", label)
        notes.setdefault("analysis_failures", []).append({
            "phase": label,
            "error": f"{type(exc).__name__}: {exc}"[:500],
        })


def analysis_gaps(notes: dict) -> list[dict]:
    """Failed analysis phases, in the shape the run's unresolved list uses.

    So a gap in the derived half appears on the same screen as everything else
    that could not be completed, rather than only in a notes blob nobody opens.
    """
    return [
        {
            "kind": "analysis",
            "code": "ANALYSIS_PHASE_FAILED",
            "missing_id": None,
            "label": failure.get("phase"),
            "sku": None,
            "lines": 1,
            "value": 0.0,
            "first_seen": None,
            "last_seen": None,
            "examples": [],
            "fix": ("The pull itself completed and its rows are kept — this is "
                    "the derived analysis on top of them. It is rebuilt from "
                    "scratch on the next sync, so a one-off failure costs "
                    "nothing permanent. The detail here is what to send on if "
                    "it repeats: " + str(failure.get("error", ""))),
        }
        for failure in (notes.get("analysis_failures") or [])
    ]


def execute_analysis(session: Session, run: models.SyncRun, organization_id: str, *,
                     customer_ids: Optional[list[str]] = None,
                     product_ids: Optional[list[str]] = None,
                     timezone: Optional[str] = None,
                     on_phase: Optional[Callable[[str], None]] = None) -> dict:
    """Detect, recompute, project, decide — the organization-wide half of a cycle.

    Split out of ``execute_sync`` because of what it is scoped to. A pull
    belongs to one connected Zoho company; every one of the phases below
    belongs to the **organization**, and an organization can have several
    connections whose rows land in one read model and are analysed together
    (see ``models.ZohoConnection``). So running this once per connection is
    wrong twice over:

    * **It reads an incomplete book.** Syncing three companies one after another
      ran the detectors after the first, when two thirds of the period's trade
      had not been read yet. The third pass corrected it, so the end state was
      right and nobody noticed — but the first two passes emitted signals, built
      a business state, and spent real AI calls on decisions about a business
      that was two thirds missing.
    * **It cannot be parallelised.** Three pulls write disjoint rows, because
      every imported table is keyed on ``connection_id``. The phases here
      write ``signals``, ``customer_item_metrics``, ``business_states``,
      ``decisions`` and ``product_attribute_values``, which are keyed on the
      organization alone. Run them concurrently and they race each other for
      the same rows.

    Returns the note fragments for the run row rather than writing them onto it,
    so a caller running this once for several pulls decides where they land.

    Best-effort in every phase, deliberately: the pull is the expensive thing
    that cannot be redone cheaply, and a projection that fails to build must not
    fail a pull that succeeded. Four of them get that from ``_isolated``;
    the decoration and ``_run_attribution`` carry their own handler instead —
    the decoration because it commits at every batch boundary, and a ``commit``
    inside a SAVEPOINT is not one.
    """
    from ..decisions.service import DecisionService
    from ..signals.engine import run_detectors

    org = organization_id
    phase = on_phase or (lambda _name: None)
    notes: dict = {}

    # First, and it is the one phase here that reads none of the others. It is
    # derived from the item master the pull has just refreshed and from nothing
    # else: no detector reads an attribute and no phase below writes a product.
    # Running it here means a detector that fails does not also leave the
    # attribute store a sync behind the master it describes.
    phase("Decoding product attributes")
    # The touched set, the way `customer_ids` is already threaded into this
    # function — `SyncReport.touched_product_ids` is populated on both write
    # paths and unioned across parallel pulls by `merge`. Without it every
    # cycle re-decodes the whole master: measured at ~11s over 6,717 products,
    # so on a 15,000-item book it is tens of seconds of pack loading and
    # decoding per sync to rewrite rows that already say the same thing.
    #
    # None means everything, which is what a first run and a full re-sync both
    # want. The stale case this leaves is a pie-parser UPGRADE: rows decoded by
    # a superseded pack are not re-read by an incremental cycle. They are
    # identifiable rather than merely old — `decoder_version` is stamped on
    # every row for exactly that — and re-reading them is a full pass, which is
    # a decision for whoever ships the upgrade rather than something to do on
    # every sync.
    notes["attributes"] = _decorate_product_attributes(
        session, org, notes, product_ids=product_ids, phase=phase)

    phase("Detecting signals")
    detected: Optional[dict] = None
    with _isolated(session, "Detecting signals", notes):
        detected = run_detectors(session, org)
        run.signals_emitted = detected.get("signals_emitted", 0)

    # Customer × Item metrics are derived from what just landed, so they are
    # rebuilt here rather than on the next page load. The whole book, not the
    # customers the pull touched: every row is a trailing window ending on the
    # book's last sale, so one new sale moves all of them, and a customer who
    # stopped buying is by definition never touched. Only the findings about
    # customers whose figures the pull moved go to the decision queue.
    phase("Recomputing customer × item metrics")
    with _isolated(session, "Recomputing customer × item metrics", notes):
        from ..commercial.compute import recompute as recompute_commercial

        # And the other customers of the items it moved: a corrected bill
        # changes the margin of everybody who buys that item, and the bill
        # names none of them.
        moved = set(customer_ids or ())
        if moved and product_ids:
            moved.update(session.scalars(
                select(models.SalesTxn.customer_id).distinct().where(
                    models.SalesTxn.organization_id == org,
                    models.SalesTxn.product_id.in_(product_ids))))
        ci = recompute_commercial(session, org, signals_for=moved or None)
        run.signals_emitted += sum(ci.signals_by_type.values())
        notes["commercial"] = ci.to_dict()

    # Business state, folded from the events the pull recorded. After the
    # metrics, and inside one try with the queue built from it.
    phase("Building business state")
    with _isolated(session, "Building business state", notes):
        from ..commercial.policy import load_for_org
        from ..state.engine import build as build_state

        th = load_for_org(session, org)
        state = build_state(session, org, as_of=_clock_today(timezone),
                            thresholds_version=th.version)
        notes["state"] = state.to_dict()

        # Decisions folded straight out of that state — deterministic, no AI,
        # and inside the same try: a queue built from a state that failed to
        # build would describe a business as of nothing.
        from ..decisions.opportunities import generate_from_state

        opportunities = generate_from_state(session, org, thresholds=th)
        notes["opportunities"] = opportunities
        run.decisions_created += opportunities.get("created", 0)

    phase("Generating decisions")
    with _isolated(session, "Generating decisions", notes):
        generated = DecisionService(session, org).generate(detected)
        # Added to, not assigned: both producers write the `decisions` table and
        # the run row reports the cycle, not the phase. Assigning here discarded
        # every state decision the phase above had just counted, so a sync that
        # opened eleven and no signal decisions reported zero.
        run.decisions_created += generated.get("created", 0)

    phase("Measuring what PIE changed")
    notes["attribution"] = _run_attribution(session, org)
    # `phase` commits on the way *in*, which closes the previous phase rather
    # than this one — so without this the ledger rows would ride to whichever
    # commit the caller happens to make, holding a write transaction open past
    # the end of the work that produced them. §4 asks for a commit at the
    # boundary, and this is the boundary.
    session.commit()
    return notes


def _decorate_product_attributes(session: Session, org: str, notes: dict, *,
                                 product_ids: Optional[list[str]],
                                 phase: Callable[[str], None]) -> dict:
    """Make Phase 1's attribute store current for this organization.

    Here, in the organization-wide half, rather than in ``execute_sync``, for
    this function's own two reasons: the store is keyed on the organization
    alone, so three connected companies pulled in parallel would decorate the
    same rows three times over and race each other doing it — and the products
    every one of those pulls wrote have all landed by the time this runs.

    **Its own ``try``/``except`` rather than ``_isolated``.** The batches commit
    as they go, which is the point of batching them, and a ``commit`` inside a
    SAVEPOINT ends the transaction that savepoint belongs to. The failure is
    reported the way ``_isolated`` reports one, so a decoration that stopped
    running lands on the run's unresolved list rather than only in a notes blob
    nobody opens.

    Never raises, for ``execute_sync``'s reason: the pull is the expensive thing
    and it has already landed. A pie-parser that will not load must not turn a
    sync that imported every invoice into a FAILED row.
    """
    from ..attributes import attribute_coverage, decorate_organization

    def batch_committed(done: int, total: int) -> None:
        # Through `phase`, so a batch boundary is a commit *and* a heartbeat.
        # A 15,000-item master takes tens of seconds to decorate; a run that
        # stops reporting for ten minutes is reaped as dead, and a batch that
        # nobody could read until the end would be the invisible progress the
        # `phase` docstring above is about.
        phase(f"Decoding product attributes ({done:,} of {total:,})")

    try:
        # The organization layer, named rather than defaulted. ``decode_names``
        # requires a rule set and has none of its own, because decoding one
        # export through another's grammars reports that rule set's coverage of
        # this file. What is being decoded here is the organization's *material
        # master* as the ERP holds it, which is exactly what the org layer in
        # PIE_PACK is written against — not an uploaded price list, each of
        # which carries its own decoding config on ``company_corpora``.
        report = decorate_organization(session, org, product_ids=product_ids,
                                       on_batch=batch_committed,
                                       rule_set=settings.PIE_PACK)
        coverage = attribute_coverage(session, org)
    except Exception as exc:  # noqa: BLE001 — the pull's own rows matter more
        log.exception("attribute decoration failed for %s; the store is unchanged "
                      "from whichever batch last committed", org)
        # Before anything else: a refused flush leaves the session unusable, and
        # every statement after this one — including the `finally` that records
        # how the pull went — would raise PendingRollbackError instead.
        session.rollback()
        notes.setdefault("analysis_failures", []).append({
            "phase": "Decoding product attributes",
            "error": f"{type(exc).__name__}: {exc}"[:500],
        })
        return {"failed": f"{type(exc).__name__}: {exc}"[:500]}

    out: dict = {
        "products_considered": report.products_considered,
        "names_decoded": report.names_decoded,
        "catalogue_records_read": report.catalogue_records_read,
        "catalogue_links_unresolved": report.catalogue_links_unresolved,
        "rows_created": report.written.created,
        "rows_superseded": report.written.superseded,
        "rows_unchanged": report.written.unchanged,
        "rows_retracted": report.written.retracted,
        # The exit criterion decision 002 judges Phase 1 on, on the run that
        # produced it. No band and no verdict — see `attributes.coverage`.
        "products_total": coverage.products_total,
        "products_with_any_attribute": coverage.products_with_any_attribute,
        "coverage_rate": coverage.coverage_rate,
        "live_values": coverage.live_values,
        "by_source_kind": dict(coverage.by_source_kind),
        # A total rather than the breakdown: `report.refusals` is keyed on a
        # tuple and this is a JSON column. The per-field list is what
        # `python -m app.attributes` prints, and a number that climbs here is
        # the reason to go and run it.
        "field_extractions_refused": sum(report.refusals.values()),
    }
    # The two UNKNOWNs, and only when there is one. A source that could not be
    # asked wrote nothing and retracted nothing, so its zero above is not a
    # finding — and a reader who bands it as one has read a deployment fault as
    # a Phase 1 regression.
    if report.decoded_name_unavailable:
        out["decoded_name_unavailable"] = report.decoded_name_unavailable
    if report.catalogue_unavailable:
        out["catalogue_unavailable"] = report.catalogue_unavailable
    return out


def _run_attribution(session: Session, org: str) -> dict:
    """Turn the quote evidence this run refreshed into ledger rows.

    Last phase on purpose: it reads ``QuoteDecision`` and ``QuoteOutcome``, and
    an outcome that arrived in this pull should be classified in this run rather
    than waiting a day for the next one.

    Best-effort, like the demo purge above. A detection problem must not fail a
    sync that has already written the customers, invoices and metrics — the
    ledger is derived state and the next run rebuilds it from the same evidence.
    The failure is logged and named in the notes rather than swallowed, because
    a report that silently stops being updated is the absence-of-evidence
    failure this whole module exists to avoid.

    Also recomputes the trial baseline. ``capture_baseline`` runs once at first
    connect, before any sync has happened, so the 90 days before the trial
    started held no rows and the "before" half of the comparison was empty —
    always, not merely usually, which made the central evaluation claim
    unproducible. Here the history has been pulled, so the same window can
    finally be measured. It is derived state and rewriting it is what it is for.
    """
    from ..attribution import detectors, ledger
    from ..attribution import evaluator as attribution_evaluator

    out: dict = {}
    try:
        results = detectors.run_all(session, org)
        drafts = [d for result in results.values() for d in result.events]
        _, created = ledger.record_all(session, org, drafts)
        # A full run over the whole window, so anything POTENTIAL that this run
        # did not re-find is an opportunity that has closed — most often a quote
        # the customer declined. Only correct because the run above is unscoped;
        # doing this after a windowed run would retire live rows outside it.
        retired = ledger.supersede_closed_opportunities(
            session, org, [d.event_key for d in drafts],
            detectors.facts_read(results))
        out = {"events_recorded": created,
               "opportunities_closed": retired,
               "gaps": detectors.skip_summary(results)}

        trial = attribution_evaluator.current_trial(session, org)
        if trial is not None:
            attribution_evaluator.capture_baseline(session, org, trial)
            out["baseline_recomputed"] = True
    except Exception as exc:  # noqa: BLE001
        log.exception("attribution failed for %s; the ledger is unchanged", org)
        out = {"failed": str(exc)}
    return out


# ── dispatch ────────────────────────────────────────────────────────────────
def run_job(sync_run_id: str, since: date, full: bool,
            connection_id: Optional[str], *, analysis: bool = True,
            incremental: bool = True) -> None:
    """Run the job on its own session, because the request's is already closed.

    Public because ``start_all`` submits it to a thread pool of its own rather
    than to ``thread_dispatch``: it has to *wait* for the pulls, and a detached
    daemon thread cannot be waited on.
    """
    from ..db import SessionLocal

    session = SessionLocal()
    # Everything this thread logs from here on belongs to this run, and is
    # stored with it. A pull runs for an hour in a background thread; before
    # this, the only account of what it did was process stdout, which is why a
    # failed run could say "see the server log" to somebody who has a browser
    # and no shell.
    with logs.capture(sync_run_id) as run_log:
        try:
            run = session.get(models.SyncRun, sync_run_id)
            if run is None:            # deleted between queueing and starting
                return
            log.info("sync run %s starting: organization=%s connection=%s "
                     "since=%s full=%s analysis=%s incremental=%s",
                     sync_run_id, run.organization_id, connection_id or "every "
                     "enabled connection", since, full, analysis, incremental)
            execute_sync(session, run, since=since, full=full,
                         connection_id=connection_id, analysis=analysis,
                         incremental=incremental)
            session.commit()
            log.info("sync run %s finished with status %s", sync_run_id, run.status)
        except Exception:  # noqa: BLE001
            log.exception("sync job %s crashed outside its own handler", sync_run_id)
            session.rollback()
            # Leave a readable row rather than one stuck at RUNNING until it is
            # reaped ten minutes later.
            try:
                run = session.get(models.SyncRun, sync_run_id)
                if run is not None and run.status in ACTIVE:
                    run.status = "FAILED"
                    run.phase = None
                    run.error = ("The sync job stopped unexpectedly. Its log is "
                                 "kept with this run — open it for the phase it "
                                 "reached and the traceback.")
                    run.finished_at = _now()
                    session.commit()
            except Exception:  # noqa: BLE001
                log.exception("could not record the crash of sync job %s",
                              sync_run_id)
        finally:
            session.close()
            # Last, and on its own session: the tail of a failed job is emitted
            # after the final phase boundary, on a session that may have just
            # been rolled back. It is also the part worth reading.
            _persist_log_separately(sync_run_id, run_log)


def thread_dispatch(sync_run_id: str, since: date, full: bool,
                    connection_id: Optional[str]) -> None:
    threading.Thread(
        target=run_job, args=(sync_run_id, since, full, connection_id),
        name=f"sync-{sync_run_id[:8]}", daemon=True).start()


#: The queue topic this module owns. Registered below, at import, because the
#: registry is populated by side effect and a worker that never imported this
#: module would claim the message and fail it as an unknown topic.
SYNC_TOPIC = "sync.run"


def _run_queued_sync(payload: dict) -> None:
    """The worker's side of :func:`queue_dispatch` — same job, same session
    discipline, reached from a message rather than from a thread."""
    run_job(payload["sync_run_id"],
            date.fromisoformat(payload["since"]),
            bool(payload.get("full", False)),
            payload.get("connection_id"))


def register_topics() -> None:
    """Bind ``sync.run`` to the function above.

    Called at import, so the natural path needs nothing; and called again by
    ``messaging.worker.load_handlers``, because an import side effect does not
    re-run for a module that is already imported — a worker started after
    something cleared the registry would otherwise claim sync messages and fail
    them as an unknown topic.

    ``replace=True`` for the same reason: re-registering *this* function is not
    the mistake the registry's duplicate guard exists to catch, which is two
    different handlers for one topic and so one job that silently never runs.
    """
    from ..messaging.handlers import register

    register(SYNC_TOPIC, _run_queued_sync, replace=True)


register_topics()


def queue_dispatch(sync_run_id: str, since: date, full: bool,
                   connection_id: Optional[str]) -> None:
    """Commit the request to run this job, and let a worker pick it up.

    The difference from ``thread_dispatch`` is what survives the process. A
    thread dies with its uvicorn: a run that was QUEUED when the container was
    replaced is never done, and ten minutes later ``is_stale`` reaps its row —
    correctly, and the work is gone. A message is a committed row, so the next
    process (or another one, right now) claims it and runs it.

    Its own session, for the same reason ``run_job`` opens one: the request's
    session belongs to a response that is already on its way out.

    ``start_sync`` has committed the run row before calling this, so there is a
    window where the row exists and the message does not. That is the failure
    the reaper already handles — a QUEUED run nobody is working on goes stale
    and stops blocking the next sync — rather than a new one.
    """
    from ..db import SessionLocal
    from ..messaging import enqueue

    session = SessionLocal()
    try:
        run = session.get(models.SyncRun, sync_run_id)
        enqueue(session, SYNC_TOPIC,
                {"sync_run_id": sync_run_id, "since": since.isoformat(),
                 "full": bool(full), "connection_id": connection_id},
                organization_id=run.organization_id if run is not None else None,
                # The run row is already one-per-connection; keying on it means
                # a retry of this dispatch cannot produce two messages for one
                # run.
                dedupe_key=f"{SYNC_TOPIC}:{sync_run_id}")
        session.commit()
    except Exception:  # noqa: BLE001 — a dispatch failure must be readable
        session.rollback()
        log.exception("could not queue sync run %s", sync_run_id)
        raise
    finally:
        session.close()


Dispatch = Callable[[str, date, bool, Optional[str]], None]


def default_dispatch() -> "Dispatch":
    """How this deployment dispatches background work — see
    ``settings.SYNC_DISPATCH``.

    Resolved per call rather than captured at import, so that a test which
    replaces ``thread_dispatch`` (the seam that runs a job inline) still gets
    its replacement, and so switching the setting does not need a restart to
    be observable in a test.
    """
    if settings.queue_dispatch:
        return queue_dispatch
    return thread_dispatch


@dataclass(frozen=True)
class _Target:
    """One connected company a run will read, and what to call it on screen."""
    connection_id: Optional[str]
    label: str
    #: Which system this book is read from — the connection row's own
    #: discriminator, carried explicitly because the alternative is a caller
    #: that omits it and silently takes a default: a pull that labels its rows
    #: with the wrong connector has them adopted into that connector's id
    #: space by ``repositories._for_upsert``, and no test in the tree would
    #: notice. The default exists only for the connectionless legacy pull,
    #: which is Zoho by definition (it reads the ``ZOHO_*`` environment).
    connector: str = "zoho"


def _sync_targets(session: Session, organization_id: str,
                  connection_id: Optional[str]) -> list[_Target]:
    """The books one run covers: the named connection, or every enabled one.

    The third case is the one that keeps the old behaviour intact rather than
    breaking a single-company deployment: an organization with no connection
    rows at all is either running against the fixture source in development or
    against the legacy environment-variable credentials, and both want exactly
    one unattributed pass — which is what an empty list of connections has
    always produced.
    """
    from .connections import get_connection, list_connections

    def target(conn) -> _Target:
        return _Target(conn.connection_id,
                       conn.label or conn.zoho_organization_id or "",
                       connector=getattr(conn, "connector", None) or "zoho")

    if connection_id is not None:
        try:
            return [target(get_connection(session, organization_id, connection_id))]
        except Exception:  # noqa: BLE001 — a label is never a reason to refuse a pull
            return [_Target(connection_id, "")]

    rows = list_connections(session, organization_id, enabled_only=True)
    if rows:
        return [target(r) for r in rows]
    return [_Target(None, "")]


def _active_for_start(session: Session, organization_id: str,
                      connection_id: Optional[str]) -> Optional[models.SyncRun]:
    """The run that would overlap this one, if there is one.

    One place, called twice: once before the insert and once after the database
    refuses it. Two spellings of "is anything blocking this start?" would drift,
    and the second one — the one only a lost race reaches — is the copy nobody
    would notice going wrong.

    This connection's job, not the organization's. Two connected Zoho companies
    are two independent pulls against two different APIs, and there is no reason
    one should wait for the other — they were serialised only because this check
    did not look at which connection was running.

    Still one per connection: clicking Sync twice on the same company should
    show the job already in flight, not start a second pull that fights it for
    the same rows.
    """
    existing = active_run(session, organization_id,
                          connection_id=connection_id, any_connection=False)
    if existing is not None:
        return existing
    # An all-companies run covers this connection too, now that it really reads
    # every one of them rather than only the first. Two jobs writing the same
    # rows from the same API is idempotent, but it is twice the Zoho calls and a
    # progress display that cannot say which job the counter belongs to — so the
    # overlap is refused from *both* sides. It used to be refused from one: the
    # umbrella's own guard is keyed on a NULL connection and a single-company
    # pull never carries one, so an all-companies run started straight past a
    # company already pulling.
    #
    # This is also the half the unique indexes cannot express. A partial unique
    # index says "at most one row in this group"; it has no way to say "and none
    # in *that* group either". The database holds the per-connection and
    # umbrella guarantees; this cross-exclusion stays here.
    if connection_id is None:
        # Every pull in flight rather than the newest one. `active_run` reads a
        # single row, so a dead newest row is reaped to None while the live pull
        # behind it goes unseen — and this is the question where any live pull
        # at all is an overlap.
        live = active_runs(session, organization_id)
        return live[0] if live else None
    return active_run(session, organization_id,
                      connection_id=None, any_connection=False)


class OrganizationErased(RuntimeError):
    """This company was erased. Its books are not read again."""


def refuse_if_erased(session: Session, organization_id: str) -> None:
    from ..trust import keys

    if keys.is_destroyed(session, organization_id):
        raise OrganizationErased(
            "This company's data was erased, so its books are not synced any "
            "more. Reading them again would bring back the names the erasure "
            "removed.")


def start_sync(session: Session, organization_id: str, *,
               since: Optional[date] = None,
               full: bool = False, connection_id: Optional[str] = None,
               triggered_by: Optional[str] = None,
               dispatch: Optional[Dispatch] = None) -> tuple[models.SyncRun, bool]:
    """Queue a sync, or hand back the one already running.

    Returns ``(run, started)``. ``started`` is False when an existing job was
    returned — the caller shows *that* job rather than reporting a conflict,
    because "a sync is already running" is only useful alongside which one and
    since when.

    ``dispatch`` is injectable so the job can be run inline. That keeps the
    asynchronous path testable without a sleep-and-hope loop, and lets a
    scripted caller (a cron, a CLI) block on the work it just asked for.
    """
    refuse_if_erased(session, organization_id)
    with _start_lock:
        existing = _active_for_start(session, organization_id, connection_id)
        if existing is not None:
            return existing, False

        since = resolve_since(since)
        # The read above and the insert below are two statements, and the lock
        # holding them together is process-local. On the other worker the same
        # two statements interleave, both reads say "nothing running", and both
        # inserts land — which is why the real guard is the partial unique
        # index on ``sync_runs`` (see ``models.SyncRun.__table_args__``). Losing
        # to it is an ordinary outcome, not an error: it is the same race the
        # lock wins in-process, decided one layer down, and the caller must not
        # be able to tell which layer decided it.
        for attempt in range(3):
            run = models.SyncRun(
                organization_id=organization_id, source=settings.ZOHO_SOURCE,
                status="QUEUED", started_at=_now(), heartbeat_at=_now(),
                phase="Queued", triggered_by=triggered_by, since=since,
                connection_id=connection_id,
                # Stamped here, at QUEUED, and nowhere else. The stamp says
                # which ingestion contract this run's rows were written under,
                # and the writing starts as soon as the job is dispatched — so
                # a run that dies in its third phase must carry it just as much
                # as one that reaches OK. Stamping at completion would leave
                # exactly the failed runs, the ones somebody is reading this
                # table to understand, saying nothing about the contract they
                # wrote under.
                spec_version=spec.spec_version())
            session.add(run)
            # Committed before dispatch so the worker's own session can see the
            # row, and so a crash between here and the thread start still
            # leaves a queued job the reaper can resolve.
            try:
                session.commit()
                break
            except IntegrityError:
                # The other worker's row committed first. The failed commit has
                # already rolled the transaction back at the database; this is
                # the session catching up with that, and it discards nothing the
                # commit above had not already lost. (``start_sync`` commits the
                # caller's session either way, so it is not a place to hold
                # unrelated pending work.)
                session.rollback()
                existing = _active_for_start(session, organization_id,
                                             connection_id)
                if existing is not None:
                    return existing, False
                # Refused, yet nothing is running: the winner reached a terminal
                # status between the refusal and this read, so the index will
                # accept a row now. Insert again rather than reporting either an
                # error or a run that does not exist — the caller asked for a
                # sync and no sync is happening.
                if attempt == 2:
                    # Three refusals with no visible winner is not a
                    # concurrency outcome — a pull takes minutes, so nothing can
                    # legitimately start and finish three times inside this
                    # loop. Something is wrong with the index or the rows, and
                    # saying so beats inventing a run to hand back.
                    raise

    (dispatch or default_dispatch())(run.sync_run_id, since, full, connection_id)
    # An inline dispatcher has just finished the work through a different
    # session, so this one is holding a QUEUED copy of a row that is now
    # finished. Harmless for the threaded path, where the row really is queued.
    session.expire_all()
    return run, True


def start_all(session: Session, organization_id: str, *,
              since: Optional[date] = None, full: bool = False,
              triggered_by: Optional[str] = None,
              max_workers: Optional[int] = None,
              incremental: bool = True) -> dict:
    """Pull every enabled connection at once, then analyse the organization once.

    **Fan out, then fan in.** The pulls are independent — Zoho meters its API
    per company, each pull holds its own client and so its own pacer, and every
    imported table is keyed on ``connection_id`` so three pulls write disjoint
    rows. Three companies that took three hours end to end take about as long as
    the slowest one.

    The phases *after* the pull are not independent and must not be run per
    connection; ``execute_analysis`` says why at length. They run once here,
    against the union of what every pull touched, on the last run to finish —
    which is also the run the Data screen shows first, so the numbers land where
    somebody will look for them.

    Blocks until the whole cycle is done, because the caller is a cron or a CLI
    that needs an exit code. The Data screen's own button still uses
    ``start_sync`` per connection and returns immediately.
    """
    from ..seed import ensure_org_and_users
    from ..trust.keys import ensure_key
    from . import connections as connections_mod

    conns = connections_mod.list_connections(session, organization_id,
                                             enabled_only=True)
    if not conns:
        return {"organization_id": organization_id, "connections": 0,
                "runs": [], "analysed": False,
                "detail": "No enabled Zoho connection to pull from."}

    # Whatever the organization shares, made to exist once, here, before anything
    # is dispatched. Each pull would otherwise create it on first use, and three
    # pulls starting together all find it absent and all insert it — which is a
    # unique-constraint violation that takes down two of the three.
    #
    # ``ensure_key`` is safe on its own now, and this still belongs here: doing
    # setup once in the orchestrator is the same rule the analysis follows, and
    # it keeps the pulls to work that is genuinely per-connection.
    ensure_org_and_users(session)
    ensure_key(session, organization_id)
    session.commit()

    run_ids: list[str] = []
    already_running: list[str] = []
    with ThreadPoolExecutor(max_workers=max_workers or len(conns),
                            thread_name_prefix="sync-all") as pool:
        futures = []

        def dispatch(sync_run_id: str, since_: date, full_: bool,
                     connection_id: Optional[str]) -> None:
            # analysis=False: the organization-wide half is this function's job,
            # once, below — not each pull's.
            futures.append(pool.submit(run_job, sync_run_id, since_, full_,
                                       connection_id, analysis=False,
                                       incremental=incremental))

        for conn in conns:
            run, started = start_sync(
                session, organization_id, since=since, full=full,
                connection_id=conn.connection_id, triggered_by=triggered_by,
                dispatch=dispatch)
            run_ids.append(run.sync_run_id)
            if not started:
                # Someone else is already pulling this company. Its rows will
                # land, so the analysis below still needs to wait for it — but
                # this call did not start it and must not claim to have.
                already_running.append(conn.connection_id)
        # Leaving the block joins every pull. `result()` re-raises anything the
        # pool itself failed on; run_job handles its own errors onto the row.
        for future in futures:
            future.result()

    # The worker sessions wrote these rows; this one is still holding the QUEUED
    # copies it created.
    session.expire_all()
    rows = list(session.scalars(
        select(models.SyncRun).where(models.SyncRun.sync_run_id.in_(run_ids))))

    # The union of what the pulls moved, so the analysis raises findings about
    # those customers. An empty union would mean everybody, so it is passed as
    # None only when genuinely nothing was touched.
    touched: set[str] = set()
    touched_products: set[str] = set()
    for row in rows:
        touched.update((row.notes or {}).get("touched_customer_ids") or [])
        touched_products.update((row.notes or {}).get("touched_product_ids") or [])

    landed = [r for r in rows if r.status in ("OK", "PARTIAL")]
    result = {
        "organization_id": organization_id,
        "connections": len(conns),
        "already_running": already_running,
        "runs": [{"sync_run_id": r.sync_run_id, "connection_id": r.connection_id,
                  "status": r.status, "error": r.error,
                  "documents_fetched": r.documents_fetched,
                  "documents_resumed": r.documents_resumed} for r in rows],
        "analysed": False,
    }
    if not landed:
        # Nothing was read, so there is nothing new to analyse. Detecting over
        # an unchanged read model would emit the same signals against a fresh
        # timestamp and spend AI calls restating them.
        result["detail"] = "Every pull failed; the organization was not analysed."
        return result

    host = max(landed, key=lambda r: _aware(r.finished_at) or _aware(r.started_at))
    org_row = session.get(models.Organization, organization_id)

    def phase(name: str) -> None:
        host.phase = name
        host.heartbeat_at = _now()
        session.commit()

    # Re-activating a finished run, so the organization-wide analysis has a row
    # to narrate through, is now subject to ``uq_sync_run_active_connection``: a
    # fresh pull for this same connection can start in the gap between the last
    # pull committing and this line, and then the database is right to refuse —
    # that connection really does have a newer active run.
    #
    # Flushed here, alone, rather than left for the first ``phase()`` commit
    # inside ``execute_analysis`` to discover. There the IntegrityError lands
    # inside the ``except``/``finally`` below, whose own commit then fails on the
    # rolled-back session and raises PendingRollbackError out of ``start_all`` —
    # so pulls that all succeeded would be reported as a crash.
    host.status = "RUNNING"
    try:
        session.flush()
    except IntegrityError:
        # A newer pull owns this connection's active slot. Analyse anyway — the
        # read model is written and analysing it is what this call is for — but
        # leave the run terminal instead of fighting for the slot. ``phase``
        # still moves, so the log keeps its narration, and the screen shows the
        # newer pull as the active one, which is what is actually true.
        session.rollback()
        host = session.get(models.SyncRun, host.sync_run_id)
        log.info("analysis run %s left terminal: a newer pull holds the active "
                 "slot for connection %s", host.sync_run_id, host.connection_id)
    try:
        notes = execute_analysis(
            session, host, organization_id,
            customer_ids=sorted(touched) or None,
            product_ids=sorted(touched_products) or None,
            timezone=(getattr(org_row, "timezone", None) or None), on_phase=phase)
        host.status = "OK" if host.error is None else "PARTIAL"
    except Exception as e:  # noqa: BLE001 — the pulls succeeded; say so
        log.exception("organization-wide analysis failed after %d pulls", len(landed))
        notes = {}
        host.status = "PARTIAL"
        host.error = f"Pull succeeded; analysis failed. {type(e).__name__}: {e}"[:1000]
    finally:
        merged = {k: v for k, v in (host.notes or {}).items() if k != "pull_only"}
        merged.pop("touched_customer_ids", None)
        merged.pop("touched_product_ids", None)
        host.notes = {**merged, **notes}
        host.phase = None
        host.finished_at = _now()
        host.heartbeat_at = _now()
        session.commit()

    result["analysed"] = True
    result["analysis_run_id"] = host.sync_run_id
    result["signals_emitted"] = host.signals_emitted
    result["decisions_created"] = host.decisions_created
    return result
