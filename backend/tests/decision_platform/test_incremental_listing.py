"""Stop listing at what changed — and never let that look like a deletion.

``skip()`` already saved the *detail* call for a document that had not moved.
The rest of a nightly pull's bill was the listing itself: two years of history
is one list call per 200 documents, every night, almost all of it spent
discovering that nothing changed.

So a nightly listing sorts by modification time and stops at the newest stamp
already held. The danger that buys is precise and severe: the deletion sweep in
``SyncService`` decides what Zoho no longer has by subtracting what the listing
saw from what is held. A listing that stopped early saw almost nothing. If it
were allowed to report itself complete, the first nightly pull would delete the
entire unchanged book.

That is what most of this file is about.

The rest is the other way the same shortcut loses a document: stopping at a mark
nobody had earned. Holding the newest document is not evidence that anything
beneath it was read, and the last section runs whole syncs to say so.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import dbsupport
import pytest
from app import clock
from app.config import settings
from app.domain import models
from app.ingestion import jobs
from app.ingestion.zoho_client import (
    ZohoApiSource,
    ZohoCredentials,
    ZohoError,
    ZohoThrottleError,
)
from app.repositories import LISTED_NOTE, FinishedListing


def _source(rows: list[dict], detail: dict | None = None):
    """A source whose HTTP layer is replaced by a canned list page."""
    src = ZohoApiSource.__new__(ZohoApiSource)
    src._since = date(2024, 1, 1)
    src._until = None
    src.listed = {}
    src.listing_complete = set()
    src.truncated = set()
    src.documents_fetched = 0
    src.documents_resumed = 0
    src.modified_since = {}
    src._full_listing = False
    src.listings_short_circuited = 0
    src.calls = 0

    seen_params: list[dict] = []

    def fake_get(path, **params):
        seen_params.append({"path": path, **params})
        if "/" in path:                      # a detail call
            return {"invoice": detail or {"invoice_id": path.split("/")[-1]}}
        return {"invoices": rows, "page_context": {"has_more_page": False}}

    src._get = fake_get
    src._seen_params = seen_params
    return src


def _row(doc_id: str, modified: str, doc_date: str = "2025-06-01") -> dict:
    return {"invoice_id": doc_id, "date": doc_date, "status": "paid",
            "last_modified_time": modified}


def _documents(src):
    return list(src._documents("invoices", "invoices", "invoice", "invoice_id",
                               set(), skip=None))


# ── the saving ──────────────────────────────────────────────────────────────
def test_a_listing_stops_at_the_high_water_mark():
    src = _source([
        _row("new-2", "2026-08-07T10:00:00+0530"),
        _row("new-1", "2026-08-06T10:00:00+0530"),
        _row("old-9", "2026-01-01T10:00:00+0530"),   # at/below the mark
        _row("old-8", "2025-12-31T10:00:00+0530"),
    ])
    src.modified_since = {"invoice": "2026-01-01T10:00:00+0530"}

    got = _documents(src)

    assert [d["invoice_id"] for d in got] == ["new-2", "new-1"]
    assert src.listings_short_circuited == 1


def test_an_incremental_listing_sorts_by_modification_time():
    """Stopping early is only sound if the newest-modified came first."""
    src = _source([_row("a", "2026-08-07T10:00:00+0530")])
    src.modified_since = {"invoice": "2026-01-01T10:00:00+0530"}

    _documents(src)

    assert src._seen_params[0]["sort_column"] == "last_modified_time"
    assert src._seen_params[0]["sort_order"] == "D"


def test_without_a_mark_it_lists_the_whole_window_by_date():
    """The first ever pull has no floor, and must not invent one."""
    src = _source([_row("a", "2026-08-07T10:00:00+0530")])

    _documents(src)

    assert src._seen_params[0]["sort_column"] == "date"
    assert src.listings_short_circuited == 0


def test_each_kind_stops_at_its_own_mark():
    """One stamp for the whole pull would skip a kind that moved less recently."""
    src = _source([_row("a", "2026-05-01T10:00:00+0530")])
    src.modified_since = {"bill": "2026-08-01T10:00:00+0530"}   # not "invoice"

    got = _documents(src)

    # The bill mark must not apply to invoices, so nothing is short-circuited.
    assert [d["invoice_id"] for d in got] == ["a"]
    assert src.listings_short_circuited == 0


# ── the danger ──────────────────────────────────────────────────────────────
def test_a_listing_that_stopped_early_is_not_reported_complete():
    """The whole safety property. `listing_complete` is what authorises the
    deletion sweep, and an incremental listing has not seen the book."""
    src = _source([
        _row("new-1", "2026-08-07T10:00:00+0530"),
        _row("old-9", "2026-01-01T10:00:00+0530"),
    ])
    src.modified_since = {"invoice": "2026-01-01T10:00:00+0530"}

    _documents(src)

    assert "invoice" not in src.listing_complete


def test_a_listing_that_ran_to_the_end_is_reported_complete():
    """An incremental pull where everything genuinely changed saw everything,
    so the sweep may run — the flag tracks what happened, not the mode."""
    src = _source([
        _row("a", "2026-08-07T10:00:00+0530"),
        _row("b", "2026-08-06T10:00:00+0530"),
    ])
    src.modified_since = {"invoice": "2020-01-01T10:00:00+0530"}   # nothing is below

    _documents(src)

    assert "invoice" in src.listing_complete
    assert src.listings_short_circuited == 0


def test_a_reconciliation_pass_ignores_the_mark_entirely():
    """`--reconcile`. The only mode that can notice a deleted document."""
    src = _source([
        _row("new-1", "2026-08-07T10:00:00+0530"),
        _row("old-9", "2026-01-01T10:00:00+0530"),
    ])
    src.modified_since = {"invoice": "2026-01-01T10:00:00+0530"}
    src._full_listing = True

    got = _documents(src)

    assert [d["invoice_id"] for d in got] == ["new-1", "old-9"]
    assert "invoice" in src.listing_complete
    assert src._seen_params[0]["sort_column"] == "date"


# ── which mode the sync asks for ────────────────────────────────────────────
class _Repo:
    def __init__(self, marks, covered):
        self.marks = marks
        self.covered = covered

    def ingested_high_water(self, kind, listing=None):
        return self.marks.get(kind)

    def covered_since(self):
        return self.covered

    def finished_listing(self, start):
        """Every run in these tests that covered a window also finished it.
        What happens when one did not is the last section's subject."""
        now = datetime.now(timezone.utc)
        return FinishedListing(now, now, frozenset(
            ("invoice", "bill", "customerpayment")), date.max)


#: The floor these tests run under. ``_source`` builds a window starting
#: 2024-01-01, so a connection covered from 2023 has already listed it — which
#: is the state every "nightly pull" test below is describing.
COVERED = date(2023, 1, 1)


def _svc(*, resume=True, incremental=True, marks=None, covered=COVERED):
    from app.ingestion.sync import SyncReport, SyncService

    svc = SyncService.__new__(SyncService)
    svc.resume = resume
    svc.incremental = incremental
    svc.repo = _Repo(marks or {}, covered)
    svc.source = None
    svc._relist = set()
    svc.report = SyncReport(organization_id="o")
    return svc


def test_a_nightly_pull_arms_every_kind_that_has_been_seen():
    svc = _svc(marks={"invoice": "2026-08-01", "bill": "2026-07-01"})
    src = _source([])

    marks = svc.arm_incremental_listing(src)

    assert marks == {"invoice": "2026-08-01", "bill": "2026-07-01"}
    assert src.modified_since == marks


def test_a_reconciliation_arms_nothing():
    """`incremental=False` is the weekly pass — it must list the whole book."""
    svc = _svc(incremental=False, marks={"invoice": "2026-08-01"})
    src = _source([])

    assert svc.arm_incremental_listing(src) == {}
    assert src.modified_since == {}


def test_a_rebuild_arms_nothing():
    """`resume=False` re-fetches everything; a floor would defeat it."""
    svc = _svc(resume=False, marks={"invoice": "2026-08-01"})
    src = _source([])

    assert svc.arm_incremental_listing(src) == {}


def test_a_kind_never_pulled_gets_no_mark():
    """No floor means "list everything", which is right for a first pull."""
    svc = _svc(marks={"invoice": "2026-08-01"})
    src = _source([])

    assert svc.arm_incremental_listing(src) == {"invoice": "2026-08-01"}
    assert "bill" not in src.modified_since


def test_a_row_with_no_stamp_never_stops_the_listing():
    """An unstamped row cannot be compared, and guessing would truncate the
    listing at the first oddity Zoho returned."""
    src = _source([
        _row("new-1", "2026-08-07T10:00:00+0530"),
        _row("odd", ""),
        _row("new-2", "2026-08-05T10:00:00+0530"),
    ])
    src.modified_since = {"invoice": "2026-01-01T10:00:00+0530"}

    got = _documents(src)

    assert [d["invoice_id"] for d in got] == ["new-1", "odd", "new-2"]


# ── the mark and the stamps are compared on the UTC line ────────────────────
#
# `mark_ingested` stores stamps rewritten to `YYYY-MM-DDTHH:MM:SSZ` and
# `ingested_high_water` maxes over only that shape, so the mark arrives in UTC
# dress while Zoho lists in the book's own offset. Compared raw, the two
# dialects order by their first differing character, not by time.


def test_the_short_circuit_compares_instants_not_strings():
    """The mark is 19:00 UTC. The stale row's raw stamp
    ``2026-07-02T00:30:00+0530`` is the *same instant* — lexicographically far
    above the mark, so a raw comparison would keep paying for the listing this
    exists to stop."""
    src = _source([
        _row("new", "2026-07-02T09:00:00+0530"),      # 03:30Z Jul 2 — after the mark
        _row("stale", "2026-07-02T00:30:00+0530"),    # 19:00Z Jul 1 — at the mark
        _row("older", "2026-07-01T10:00:00+0530"),
    ])
    src.modified_since = {"invoice": "2026-07-01T19:00:00Z"}

    got = _documents(src)

    assert [d["invoice_id"] for d in got] == ["new"]
    assert src.listings_short_circuited == 1


def test_a_truly_newer_edit_is_not_skipped_for_wearing_another_offset():
    """The data-loss direction. Raw, ``…T18:00:00-0700`` compares below a
    ``…T19:00:00Z`` mark — hour 18 < 19 — but it is 01:00 UTC the *next day*.
    Stopping there would skip a real edit, and asking again never helps,
    because the mark only moves forward."""
    src = _source([
        _row("edited", "2026-07-01T18:00:00-0700"),   # 01:00Z Jul 2 — newer
    ])
    src.modified_since = {"invoice": "2026-07-01T19:00:00Z"}

    got = _documents(src)

    assert [d["invoice_id"] for d in got] == ["edited"]
    assert src.listings_short_circuited == 0


def test_an_unplaceable_stamp_never_stops_the_listing():
    """Extends the no-stamp rule above: a stamp that cannot be put on the UTC
    line cannot be compared to a mark that lives there, and guessing would
    truncate the listing at the first oddity Zoho returned."""
    src = _source([
        _row("new-1", "2026-08-07T10:00:00+0530"),
        _row("odd", "not-a-time"),
        _row("new-2", "2026-08-05T10:00:00+0530"),
    ])
    src.modified_since = {"invoice": "2026-01-01T10:00:00+0530"}

    got = _documents(src)

    assert [d["invoice_id"] for d in got] == ["new-1", "odd", "new-2"]


# ── the window the mark is allowed to speak for ─────────────────────────────
#
# The mark is `max(modified_at)` over everything held, with no notion of which
# window earned it. That is fine for a window already listed and catastrophic
# for one that has not been: an incremental listing sorts newest-modified first
# and stops at the mark, so every document in a newly-added *older* window is
# below it — older-modified precisely because it is older — and the listing
# stops on its first row. The run then reports success having fetched nothing,
# and asking again never helps, because the mark only moves forward.


def test_widening_the_window_backwards_lists_the_new_months_in_full():
    """The reported bug. Synced 2025 in January, want 2024 in August.

    Without this the backfill is a silent no-op: the operator picks an earlier
    date, the run goes green, and not one document arrives.
    """
    svc = _svc(marks={"invoice": "2026-08-01"}, covered=date(2025, 1, 1))
    src = _source([])
    src._since = date(2024, 1, 1)          # the window being added

    assert svc.arm_incremental_listing(src) == {}
    assert src.modified_since == {}
    # And it says so, rather than backfilling invisibly.
    assert svc.report.windows_listed_in_full == 1


def test_a_window_already_covered_keeps_the_short_circuit():
    """The saving this must not destroy. A widened pull re-lists only the new
    months; every month covered before still stops at the mark."""
    svc = _svc(marks={"invoice": "2026-08-01"}, covered=date(2025, 1, 1))
    src = _source([])
    src._since = date(2025, 6, 1)          # inside what has been covered

    assert svc.arm_incremental_listing(src) == {"invoice": "2026-08-01"}
    assert svc.report.windows_listed_in_full == 0


def test_the_window_that_starts_exactly_at_the_floor_is_covered():
    """The floor is the earliest date *listed*, not the first one not listed."""
    svc = _svc(marks={"invoice": "2026-08-01"}, covered=date(2025, 1, 1))
    src = _source([])
    src._since = date(2025, 1, 1)

    assert svc.arm_incremental_listing(src) == {"invoice": "2026-08-01"}


def test_a_connection_that_has_never_finished_a_run_covers_nothing():
    """Rows can say what was found; only a finished run can say where we
    looked. Until one has, every window is new."""
    svc = _svc(marks={"invoice": "2026-08-01"}, covered=None)
    src = _source([])

    assert svc.arm_incremental_listing(src) == {}
    assert svc.report.windows_listed_in_full == 1


def test_a_window_with_no_lower_bound_is_treated_as_uncovered():
    """Listing too much is a cost; listing too little is a hole. An
    uncomparable window takes the cost."""
    svc = _svc(marks={"invoice": "2026-08-01"}, covered=date(2020, 1, 1))
    src = _source([])
    src._since = None
    src._cutoff = lambda: None

    assert svc.arm_incremental_listing(src) == {}


# ── what history is actually held ───────────────────────────────────────────
def test_coverage_reads_finished_runs_only(tmp_path):
    """"Last synced 2 hours ago" does not answer "what history do I have".

    A nightly pull can run for a year and still cover only the window the first
    run asked for, so coverage is reported separately — and only a run that
    finished may contribute it. A run that died in window three of twenty
    covered three months, and reconstructing which three from ``windows_done``
    would be a second thing to keep in step with the loop that increments it.
    Forgetting a partial run costs a re-listing and never loses a document.
    """
    from datetime import datetime, timezone

    from sqlalchemy.orm import sessionmaker

    from app.domain import models
    from app.repositories import ReadModelRepository

    engine = dbsupport.fresh_engine()
    s = sessionmaker(bind=engine, future=True)()

    def _run(since, status):
        s.add(models.SyncRun(organization_id="o", connection_id="c1",
                             source="api", status=status, since=since,
                             started_at=datetime.now(timezone.utc)))

    _run(date(2025, 1, 1), "OK")
    _run(date(2023, 1, 1), "FAILED")     # asked for more, never delivered it
    _run(date(2024, 1, 1), "OK")
    s.commit()

    repo = ReadModelRepository(s, "o", connection_id="c1")
    # The earliest window a run actually finished — not the earliest requested.
    assert repo.covered_since() == date(2024, 1, 1)

    # And a connection of its own has its own floor: one company's history
    # says nothing about another's.
    assert ReadModelRepository(s, "o", connection_id="c2").covered_since() is None
    s.close()


# ── whose look the mark is allowed to stand on ──────────────────────────────
#
# Everything above checks the parts. These run whole syncs through
# ``jobs.execute_sync`` and the real ``ZohoApiSource``, because the losses they
# pin lived *between* the parts: each piece did what its docstring said, the run
# reported OK, and a document never arrived. Only ``_get`` is replaced, by a
# book that answers a listing the way Zoho does — filtered by document date,
# sorted as asked, in pages.

ORG = "org_listing"
CONN = "conn_sls"
OTHER = "conn_ups"

#: The day a pull reads up to, which is the business's and not the server's.
TODAY = clock.today()
THIS_MONTH = TODAY.replace(day=1)
LAST_MONTH = (THIS_MONTH - timedelta(days=1)).replace(day=1)

#: kind -> (path, list key, detail key, id field)
_SHAPE = {
    "invoice": ("invoices", "invoices", "invoice", "invoice_id"),
    "bill": ("bills", "bills", "bill", "bill_id"),
    "customerpayment": ("customerpayments", "customerpayments", "payment",
                        "payment_id"),
}


def _ago(hours: float) -> str:
    """A modification stamp in the dress Zoho writes, relative to now."""
    ist = timezone(timedelta(hours=5, minutes=30))
    return (datetime.now(ist) - timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%S%z")


class _Book:
    """One Zoho company, as its API answers for it."""

    def __init__(self):
        self.docs = {path: {} for path, *_ in _SHAPE.values()}
        self.lists: list[dict] = []
        self.details: list[str] = []
        #: Detail calls still allowed before the daily limit is reached.
        self.allowance: float = float("inf")
        #: Called with (path, params) after a listing has been answered.
        self.after_listing = None
        #: Who the contact list names, and who the supplier list does.
        self.customers, self.vendors = ["c1"], ["v1"]
        #: What a detail reply says differently from the list row it came from.
        self.detail_says: dict = {}
        #: path -> exception, for a stage this book refuses outright.
        self.refuses: dict = {}

    def put(self, kind: str, doc_id: str, day: date, modified: str,
            amount: int = 1000) -> None:
        path, _, _, id_field = _SHAPE[kind]
        self.docs[path][doc_id] = {
            id_field: doc_id, "date": day.isoformat(), "status": "sent",
            "last_modified_time": modified, "customer_id": "c1",
            "vendor_id": "v1", "total": amount, "balance": amount,
            "amount": amount, "currency_code": "INR",
            "line_items": [{"line_item_id": "1", "item_id": "i1",
                            "quantity": 1, "rate": amount,
                            "item_total": amount}]}

    def get(self, path, **params):
        if path in self.refuses:
            raise self.refuses[path]
        if path == "contacts":
            named = {"customer": self.customers, "vendor": self.vendors}.get(
                params.get("contact_type"), [])
            return {"contacts": [{"contact_id": c, "contact_name": f"Acme {c}",
                                  "status": "active"} for c in named]}
        if path == "items":
            return {"items": [{"item_id": "i1", "name": "CNMG 120408",
                               "unit": "pcs", "status": "active"}]}
        head, _, doc_id = path.partition("/")
        shape = next((s for s in _SHAPE.values() if s[0] == head), None)
        if shape is None:
            return {}
        _, list_key, detail_key, _ = shape
        if doc_id:
            if self.allowance <= 0:
                raise ZohoThrottleError(f"Zoho rate limited the pull at {path}")
            self.allowance -= 1
            self.details.append(path)
            return {detail_key: {**self.docs[head][doc_id], **self.detail_says}}
        self.lists.append({"path": path, **params})
        rows = [r for r in self.docs[head].values()
                if r["date"] >= params["date_start"]
                and (not params.get("date_end") or r["date"] <= params["date_end"])]
        rows.sort(key=lambda r: r[params["sort_column"]], reverse=True)
        first = (params["page"] - 1) * params["per_page"]
        page = [{k: v for k, v in r.items() if k != "line_items"}
                for r in rows[first:first + params["per_page"]]]
        if self.after_listing is not None:
            self.after_listing(path, params)
        return {list_key: page, "page_context": {
            "has_more_page": first + params["per_page"] < len(rows)}}


class _BookSource(ZohoApiSource):
    def __init__(self, book: _Book, since: date) -> None:
        super().__init__(since=since, credentials=ZohoCredentials(
            organization_id="6001", client_id="c", client_secret="s",
            refresh_token="r"))
        self._book = book

    def _get(self, path, **params):
        return self._book.get(path, **params)


class _Desk:
    """An organization with connected books, and a way to press Sync."""

    def __init__(self, session, books: dict):
        self.s, self.books = session, books

    def sync(self, connection_id=CONN, *, since=LAST_MONTH, full=False,
             incremental=True) -> models.SyncRun:
        run = models.SyncRun(organization_id=ORG, source="api", status="QUEUED",
                             since=since, connection_id=connection_id,
                             started_at=datetime.now(timezone.utc))
        self.s.add(run)
        self.s.commit()
        jobs.execute_sync(self.s, run, since=since, full=full,
                          connection_id=connection_id, analysis=False,
                          incremental=incremental)
        self.s.commit()
        return run

    def a_day_passes(self) -> None:
        """Everything recorded so far happened yesterday.

        The rows are moved rather than the clock: what is under test compares
        this server's record of its own runs with the ERP's stamps, and a
        patched clock would have to reach both.
        """
        day = timedelta(days=1)
        for run in self.s.query(models.SyncRun):
            run.started_at -= day
            run.finished_at = run.finished_at and run.finished_at - day
            run.heartbeat_at = run.heartbeat_at and run.heartbeat_at - day
        for row in self.s.query(models.IngestedDocument):
            row.fetched_at -= day
        self.s.commit()

    def held(self, kind: str, connection_id=CONN) -> dict[str, str]:
        """``{document id: the stamp it was read at}``, for one company."""
        return {r.doc_id: r.modified_at for r in self.s.query(
            models.IngestedDocument).filter_by(
                organization_id=ORG, doc_type=kind, connection_id=connection_id)}


def _utc(stamp: str) -> str:
    from app.clock import utc_stamp
    return utc_stamp(stamp)


@pytest.fixture()
def desk(session, monkeypatch):
    books = {CONN: _Book(), OTHER: _Book()}
    session.add(models.Organization(organization_id=ORG, name="SLS",
                                    currency="INR", config={}))
    session.flush()
    session.add(models.ZohoConnection(connection_id=CONN, organization_id=ORG,
                                      connector="zoho", label="SLS",
                                      enabled=True, zoho_organization_id="6001"))
    session.commit()
    monkeypatch.setattr(
        "app.ingestion.sync.get_source",
        lambda s, org, since=None, connection_id=None, **kw:
            _BookSource(books[connection_id], since))
    return _Desk(session, books)


@pytest.mark.parametrize("kind", ["invoice", "bill"])
def test_an_edit_to_an_old_month_does_not_hide_a_new_document(desk, kind):
    """A payment lands on last month's invoice at noon; a new one was raised
    this morning. Windows are read oldest first, so the edit used to raise the
    mark above the new document before its own month was listed — and because
    the mark only moves forward, no later run ever went back for it."""
    book = desk.books[CONN]
    book.put(kind, "old", LAST_MONTH, _ago(48))
    assert desk.sync().status == "OK"
    desk.a_day_passes()

    book.put(kind, "new", TODAY, _ago(5), amount=90000)
    book.put(kind, "old", LAST_MONTH, _ago(1))           # the later edit

    assert desk.sync().status == "OK"
    assert set(desk.held(kind)) == {"old", "new"}


@pytest.mark.parametrize("ahead", [timedelta(0), timedelta(minutes=5)],
                         ids=["clocks agree", "this server runs fast"])
def test_an_edit_made_while_the_run_was_reading_is_seen_by_the_next_one(desk, ahead):
    """The same loss, one run later. Last month's listing is already answered
    when somebody edits an invoice in it, and the run goes on to fetch a newer
    one from this month. It ends holding a stamp newer than an edit it never
    saw, so what it may vouch for ends where it began.

    Where it began is read off this server's clock and the edit off the ERP's.
    With this one five minutes ahead the edit is stamped *before* the run it
    happened during, which is what the margin on the comparison is for."""
    book = desk.books[CONN]
    book.put("invoice", "old", LAST_MONTH, _ago(48))
    desk.sync()
    desk.a_day_passes()

    fast = ahead.total_seconds() / 3600
    edited, raised = _ago(fast - 0.01), _ago(fast - 0.02)

    def meanwhile(path, params):
        if path == "invoices" and params["date_end"] < THIS_MONTH.isoformat():
            book.after_listing = None
            book.put("invoice", "old", LAST_MONTH, edited, amount=0)
            book.put("invoice", "new", TODAY, raised)

    book.after_listing = meanwhile
    desk.sync()
    assert desk.held("invoice")["new"] == _utc(raised), "the run read past the edit"

    desk.sync()
    assert desk.held("invoice")["old"] == _utc(edited)


@pytest.mark.parametrize("kind", ["invoice", "bill", "customerpayment"])
def test_the_retry_after_a_run_was_cut_short_reads_what_it_missed(desk, kind):
    """Newest first means a rate limit leaves the newest documents held and the
    ones under them unread. The run says it will resume from where it stopped;
    the retry stopped at the newest one held, reported OK, and read nothing.

    Payments are here though they never lost any: their listing has no
    short-circuit to stop early at, and the day it gains one this is what holds
    it to the same rule."""
    book = desk.books[CONN]
    book.put(kind, "old", LAST_MONTH, _ago(48))
    desk.sync()
    desk.a_day_passes()

    for n in range(6):
        book.put(kind, f"new-{n}", TODAY, _ago(2 + n))
    book.allowance = 2
    cut_short = desk.sync()
    assert cut_short.status == "PARTIAL"
    assert len(desk.held(kind)) == 3, "it kept what it had read"

    book.allowance = float("inf")
    assert desk.sync().status == "OK"
    assert set(desk.held(kind)) == {"old", *(f"new-{n}" for n in range(6))}


def test_a_run_its_process_died_under_vouches_for_nothing(desk):
    """No exception handler runs when a container is replaced, so the row is
    left saying RUNNING with its documents committed. Whatever it goes on to be
    called, it never said it finished."""
    book = desk.books[CONN]
    book.put("invoice", "old", LAST_MONTH, _ago(48))
    desk.sync()
    desk.a_day_passes()

    book.put("invoice", "last-month", LAST_MONTH, _ago(1))
    book.put("invoice", "this-month", TODAY, _ago(3))

    def killed(path, params):
        if path == "invoices" and params["date_start"] >= THIS_MONTH.isoformat():
            raise SystemExit

    # Last month is read whole and committed; the kill lands in this month's.
    book.after_listing = killed
    with pytest.raises(SystemExit):
        desk.sync()
    desk.s.rollback()
    book.after_listing = None
    assert set(desk.held("invoice")) == {"old", "last-month"}
    dead = desk.s.query(models.SyncRun).order_by(
        models.SyncRun.started_at.desc()).first()
    assert dead.status == "RUNNING" and LISTED_NOTE not in (dead.notes or {})
    dead.heartbeat_at = dead.started_at = (
        datetime.now(timezone.utc) - jobs.STALE_AFTER * 2)
    desk.s.commit()
    assert jobs.active_run(desk.s, ORG) is None, "reaped"

    assert desk.sync().status == "OK"
    assert set(desk.held("invoice")) == {"old", "last-month", "this-month"}


def test_a_shorter_pull_does_not_vouch_for_months_it_never_read(desk):
    """Somebody pulls just this month. That run finished, and it says nothing
    about last month, where an edit has been waiting since before it began."""
    book = desk.books[CONN]
    book.put("invoice", "old", LAST_MONTH, _ago(72))
    desk.sync()
    desk.a_day_passes()

    edited = _ago(20)
    book.put("invoice", "old", LAST_MONTH, edited, amount=0)
    book.put("invoice", "new", TODAY, _ago(10))
    assert desk.sync(since=THIS_MONTH).status == "OK"
    assert desk.held("invoice")["old"] != _utc(edited), "out of that window"

    desk.sync()
    assert desk.held("invoice")["old"] == _utc(edited)


def test_a_full_re_read_that_died_is_finished_by_the_next_pull(desk):
    """A full pull clears the cursor and starts again. Cut short, it leaves the
    documents it did not reach unread *and* unremembered, and an earlier run's
    say-so must not carry the retry past them: re-reading them was the point."""
    book = desk.books[CONN]
    for n in range(5):
        book.put("invoice", f"i{n}", LAST_MONTH, _ago(48 + n))
    desk.sync()
    desk.a_day_passes()

    book.allowance = 2
    assert desk.sync(full=True).status == "PARTIAL"
    assert len(desk.held("invoice")) == 2

    book.allowance = float("inf")
    book.details.clear()
    assert desk.sync().status == "OK"
    assert len(desk.held("invoice")) == 5
    assert len(book.details) == 3, "and only those: the two it did read are kept"


def test_a_listing_cut_off_at_the_page_cap_vouches_for_nothing(desk, monkeypatch):
    """The cap ends a listing the way the last page does, and the run is OK. The
    log line tells somebody to raise ``ZOHO_MAX_PAGES``; doing so has to help."""
    monkeypatch.setattr(settings, "ZOHO_PAGE_SIZE", 2)
    monkeypatch.setattr(settings, "ZOHO_MAX_PAGES", 1)
    book = desk.books[CONN]
    for n in range(5):
        book.put("invoice", f"i{n}", LAST_MONTH, _ago(48 + n))
    assert desk.sync().status == "OK"
    assert len(desk.held("invoice")) == 2
    desk.a_day_passes()

    monkeypatch.setattr(settings, "ZOHO_MAX_PAGES", 50)
    desk.sync()
    assert len(desk.held("invoice")) == 5


def test_a_stage_that_failed_is_not_vouched_for_by_the_run_around_it(desk):
    """A supply stage's failure is swallowed so it cannot take the documents
    down with it, and the run ends OK. That OK is not the stage's."""
    book = desk.books[CONN]
    book.refuses["customerpayments"] = ZohoError("Zoho said no")
    run = desk.sync()

    assert run.status == "OK"
    assert run.notes[LISTED_NOTE] == {CONN: ["bill", "invoice"]}


# ── documents that could not settle ─────────────────────────────────────────
def test_a_post_dated_invoice_arrives_when_its_date_does(desk, monkeypatch):
    """Raised today, dated next week. No listing asks past today, and by next
    week its stamp is older than plenty this connection holds, so a listing
    that stops at the newest of those never gets down to it."""
    book = desk.books[CONN]
    book.put("invoice", "now", TODAY, _ago(1))
    book.put("invoice", "post-dated", TODAY + timedelta(days=5), _ago(5))
    desk.sync()
    assert set(desk.held("invoice")) == {"now"}

    monkeypatch.setattr(jobs, "_clock_today",
                        lambda tz=None: TODAY + timedelta(days=10))
    assert desk.sync().status == "OK"
    assert set(desk.held("invoice")) == {"now", "post-dated"}
    assert book.details == ["invoices/now", "invoices/post-dated"], (
        "the month was listed whole, and what is held not fetched again")


@pytest.mark.parametrize("zone, last_day", [("Asia/Kolkata", date(2026, 8, 10)),
                                            ("America/Chicago", date(2026, 8, 9))])
def test_a_pull_reads_up_to_the_business_s_day_not_the_server_s(
        desk, monkeypatch, zone, last_day):
    """20:00 UTC on the 9th is 01:30 on the 10th in Mumbai, and an invoice
    raised there that night is dated the 10th."""
    desk.s.get(models.Organization, ORG).timezone = zone
    desk.s.commit()
    monkeypatch.setattr(clock, "now", lambda: datetime(
        2026, 8, 9, 20, 0, tzinfo=timezone.utc))

    desk.sync(since=date(2026, 8, 1))

    assert {c["date_end"] for c in desk.books[CONN].lists
            if c["path"] == "invoices"} == {last_day.isoformat()}


@pytest.mark.parametrize("kind", ["invoice", "bill"])
def test_a_document_is_read_again_once_its_party_is_on_file(desk, kind):
    """The parties are listed first, so one created while the pull runs is on a
    document and not in the list. The sale was left out, the invoice marked as
    read, and no later pull asked for it again."""
    book = desk.books[CONN]
    party = {"invoice": "customer_id", "bill": "vendor_id"}[kind]
    book.put(kind, "new", TODAY, _ago(20), amount=90000)
    book.docs[_SHAPE[kind][0]]["new"][party] = "c9"
    book.put(kind, "later", TODAY, _ago(18))
    desk.sync()
    table = {"invoice": models.InvoiceDoc, "bill": models.BillDoc}[kind]

    def named(ref):
        return getattr(desk.s.query(table).filter_by(external_ref=ref).one(), party)

    assert named("later") and named("new") is None
    desk.a_day_passes()

    book.details.clear()
    desk.sync()
    assert book.details == [], "still nobody's: it costs nothing to go on waiting"

    book.customers.append("c9")
    book.vendors.append("c9")
    desk.sync()
    assert named("new")
    assert book.details == [f"{_SHAPE[kind][0]}/new"]
    if kind == "invoice":
        assert {t.external_ref for t in desk.s.query(models.SalesTxn)} == {
            "new:1", "later:1"}

    desk.a_day_passes()
    book.lists.clear()
    desk.sync()
    assert {c["sort_column"] for c in book.lists
            if c["path"] == _SHAPE[kind][0]} == {"last_modified_time"}


@pytest.mark.parametrize("kind", ["invoice", "bill"])
def test_a_document_of_free_text_lines_is_read_once(desk, kind):
    """Rent and freight. The header is money owed and is kept; with no line
    that names an item there is nothing else to read, this time or the next."""
    book = desk.books[CONN]
    book.put(kind, "rent", TODAY, _ago(20))
    del book.docs[_SHAPE[kind][0]]["rent"]["line_items"][0]["item_id"]
    desk.sync()
    assert "rent" in desk.held(kind)

    book.details.clear()
    desk.sync(incremental=False)
    assert book.details == []


def test_a_payment_is_not_fetched_again_for_a_stamp_its_detail_words_differently(desk):
    """The next pull compares the list's stamp, so the list's is the one kept.
    `_documents` learnt this for invoices and bills."""
    book = desk.books[CONN]
    book.put("customerpayment", "p1", TODAY, _ago(20))
    book.detail_says = {"last_modified_time": _ago(19)}
    desk.sync()
    assert book.details == ["customerpayments/p1"]

    book.details.clear()
    desk.sync()
    assert book.details == []


# ── all companies at once ───────────────────────────────────────────────────
@pytest.fixture()
def two_companies(desk):
    desk.s.add(models.ZohoConnection(connection_id=OTHER, organization_id=ORG,
                                     connector="zoho", label="UPS",
                                     enabled=True, zoho_organization_id="6002"))
    desk.s.commit()
    for conn in (CONN, OTHER):
        desk.books[conn].put("invoice", "old", LAST_MONTH, _ago(48))
        assert desk.sync(conn).status == "OK"
    desk.a_day_passes()
    return desk


def test_an_all_companies_run_cut_short_does_not_hide_documents(two_companies):
    """The scheduled run covers every company on one row that names none of
    them. Cut short inside the second, it has still moved that company's
    newest document — and that company's own last pull still says OK."""
    desk = two_companies
    for n in range(4):
        desk.books[OTHER].put("invoice", f"new-{n}", TODAY, _ago(2 + n))
    desk.books[OTHER].allowance = 1
    assert desk.sync(None).status == "PARTIAL"
    assert len(desk.held("invoice", OTHER)) == 2

    desk.books[OTHER].allowance = float("inf")
    assert desk.sync(OTHER).status == "OK"
    assert len(desk.held("invoice", OTHER)) == 5


def test_an_all_companies_run_vouches_for_each_company_it_read(two_companies):
    """It carries no connection of its own, so it names them. Without that the
    mark would stay at each company's last pull of its own, and every scheduled
    run after it would list a little more than the one before."""
    desk = two_companies
    desk.books[OTHER].put("invoice", "seen", TODAY, _ago(3))
    run = desk.sync(None)
    assert set(run.notes[LISTED_NOTE]) == {CONN, OTHER}
    assert "seen" in desk.held("invoice", OTHER)

    run = desk.sync(OTHER)
    assert run.documents_resumed == 0, "stopped at it, not listed past and skipped"


def test_a_book_only_ever_pulled_with_the_others_is_still_listed_whole(desk):
    """Unchanged, and on purpose. Nothing has ever pulled this company by
    itself, so nothing else would go looking for what was deleted in it: an
    all-companies run that listed it whole every time is how it found out."""
    book = desk.books[CONN]
    for ref in ("kept", "deleted"):
        book.put("invoice", ref, LAST_MONTH, _ago(48))
    desk.sync(None)
    desk.a_day_passes()

    del book.docs["invoices"]["deleted"]
    run = desk.sync(None)
    assert run.notes["retired"] == {"invoice": 1}
    assert set(desk.held("invoice")) == {"kept"}


def test_one_companys_finished_run_says_nothing_about_another(two_companies):
    desk = two_companies
    desk.books[OTHER].put("invoice", "a", TODAY, _ago(3))
    desk.books[OTHER].put("invoice", "b", TODAY, _ago(2))
    desk.books[OTHER].allowance = 1
    assert desk.sync(OTHER).status == "PARTIAL"
    assert desk.sync(CONN).status == "OK"          # later, and somebody else's

    desk.books[OTHER].allowance = float("inf")
    desk.sync(OTHER)
    assert set(desk.held("invoice", OTHER)) == {"old", "a", "b"}


# ── the book this has already happened to ───────────────────────────────────
def test_the_first_pull_under_this_rule_recovers_what_the_old_one_lost(desk):
    """A run from before the rule says OK and names nothing it listed. It is not
    believed: the next pull lists every window whole, once, and the documents
    that had fallen under the mark are found. The cost is list calls — nothing
    already held is fetched again — and the pull after it is incremental."""
    book = desk.books[CONN]
    book.put("invoice", "held", LAST_MONTH, _ago(30))
    before = desk.sync()
    before.notes = {k: v for k, v in before.notes.items() if k != LISTED_NOTE}
    desk.a_day_passes()
    # Under the newest stamp held, in a month already covered, and not held.
    book.put("invoice", "lost", LAST_MONTH, _ago(40))
    book.lists.clear()
    book.details.clear()

    assert desk.sync().status == "OK"
    assert set(desk.held("invoice")) == {"held", "lost"}
    assert book.details == ["invoices/lost"]

    desk.a_day_passes()
    book.lists.clear()
    desk.sync()
    assert {c["sort_column"] for c in book.lists if c["path"] == "invoices"} == {
        "last_modified_time"}, "back to stopping at the mark"


# ── and the saving all of it exists beside ──────────────────────────────────
def test_a_quiet_night_still_costs_one_list_call_per_window(desk, monkeypatch):
    """What must not be spent to buy the above. Twenty documents a kind, two to
    a page: listing the book whole is ten pages, and a night on which nothing
    moved reads the first page of each month and stops."""
    monkeypatch.setattr(settings, "ZOHO_PAGE_SIZE", 2)
    book = desk.books[CONN]
    for n in range(20):
        for kind in ("invoice", "bill"):
            book.put(kind, f"d{n}", LAST_MONTH, _ago(48 + n))
    desk.sync()
    windows = len(jobs.plan_windows(LAST_MONTH))

    for _ in range(3):
        desk.a_day_passes()
        book.lists.clear()
        book.details.clear()
        assert desk.sync().status == "OK"
        for path in ("invoices", "bills"):
            assert len([c for c in book.lists if c["path"] == path]) == windows
        assert book.details == []
