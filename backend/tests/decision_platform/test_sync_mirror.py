"""A sync leaves PIE a mirror of the source.

Until this existed a sync only ever added. An invoice deleted in Zoho, or
voided there, stayed in PIE forever — still counting as revenue, still counting
as a receivable, still feeding the decisions built on both.

Retiring on absence is the one thing a sync does that can destroy real history,
so most of this file is about the cases where it must **not** fire. The guards
matter more than the feature.
"""
from __future__ import annotations

from datetime import date, timedelta

from app.domain import models
from app.ingestion.sync import SyncService
from app.state.events import EventLog

ORG = "org_mirror"
TODAY = date.today()


def _day(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


class _Source:
    """A source that reports whichever invoices it is told to, and tracks what
    its listing saw — the same contract `ZohoApiSource` fulfils."""

    def __init__(self, invoices, *, complete=True, since=None, quotes=None):
        self._invoices = invoices
        self._quotes = quotes
        self._complete = complete
        self.listed: dict[str, set[str]] = {}
        self.listing_complete: set[str] = set()
        self._since = since or (TODAY - timedelta(days=365))
        self._until = None

    def list_contacts(self):
        return [{"contact_id": "c1", "contact_name": "Acme", "status": "active"}]

    def list_items(self):
        return [{"item_id": "i1", "name": "Insert", "unit": "pcs",
                 "status": "active", "purchase_rate": "100"}]

    def list_vendors(self):
        return []

    def list_users(self):
        return []

    def list_bills(self, skip=None):
        return []

    def list_sales_orders(self):
        return []

    def list_purchase_orders(self):
        return []

    def list_invoices(self, skip=None):
        seen = self.listed.setdefault("invoice", set())
        for inv in self._invoices:
            seen.add(inv["invoice_id"])
            yield inv
        if self._complete:
            self.listing_complete.add("invoice")

    def list_quotes(self, skip=None):
        """The same contract for quotes — declared only when this source was
        given some, so the sync's ``hasattr`` probe still finds nothing on the
        invoice-only fixtures above."""
        seen = self.listed.setdefault("quote", set())
        for q in self._quotes or []:
            seen.add(q["estimate_id"])
            if skip is not None and skip(q["estimate_id"],
                                         str(q.get("last_modified_time") or "")):
                yield {**q, "line_items": []}
                continue
            yield q
        if self._complete:
            self.listing_complete.add("quote")


def _invoice(ref: str, days_ago: int, total="5000"):
    return {"invoice_id": ref, "invoice_number": f"INV-{ref}", "customer_id": "c1",
            "date": _day(days_ago), "status": "sent", "total": total,
            "balance": total, "due_date": _day(days_ago - 30),
            "last_modified_time": f"stamp-{ref}",
            "line_items": [{"line_item_id": "l1", "item_id": "i1",
                            "quantity": 10, "rate": "500", "item_total": total}]}


def _quote(ref: str, days_ago: int, total="9000", lines=True):
    return {"estimate_id": ref, "estimate_number": f"EST-{ref}",
            "customer_id": "c1", "customer_name": "Acme",
            "date": _day(days_ago), "status": "sent", "total": total,
            "last_modified_time": f"stamp-{ref}",
            "line_items": ([{"line_item_id": "l1", "item_id": "i1",
                             "quantity": 10, "rate": "900",
                             "item_total": total}] if lines else [])}


def _sync(session, source) -> SyncService:
    svc = SyncService(session, source, ORG)
    svc.run()
    session.commit()
    return svc


def _sync_as(session, source, connection_id: str) -> SyncService:
    """The same pull, on behalf of one connected company."""
    svc = SyncService(session, source, ORG, connector="zoho",
                      connection_id=connection_id)
    svc.run()
    session.commit()
    return svc


def _refs(session, model) -> set[str]:
    return {r.external_ref for r in session.query(model).filter_by(
        organization_id=ORG).all()}


# ── the feature ─────────────────────────────────────────────────────────────
def test_a_quote_deleted_in_the_source_is_removed_and_its_lines_with_it(session):
    """A quote voided or deleted in the ERP used to stay on this book for
    ever: counting in every win rate, and sitting on the Unanswered worklist
    as a question nobody could answer, because the sweep only ever covered
    invoices and bills."""
    _sync(session, _Source([], quotes=[_quote("A", 10), _quote("B", 12)]))
    assert _refs(session, models.QuoteDoc) == {"A", "B"}
    assert {r.quote_ref for r in session.query(models.ErpQuoteLine)} == {"A", "B"}

    svc = _sync(session, _Source([], quotes=[_quote("A", 10)]))
    assert _refs(session, models.QuoteDoc) == {"A"}
    assert {r.quote_ref for r in session.query(models.ErpQuoteLine)} == {"A"}
    assert {r["ref"] for r in svc.report.retired} == {"B"}


def test_a_retired_quote_keeps_the_outcome_a_person_recorded_about_it(session):
    """The one thing a sync may never delete.

    ``quote_outcomes`` holds why a quote was lost and who took it — a fact a
    person entered, not something derived from the source — so the pointer is
    left dangling and the retirement is counted instead. Deleting it would be
    a re-sync destroying what somebody typed, which is the property
    ``_sync_quote_documents`` keeps by never opening that table at all.
    """
    from app.commercial import quote_service
    from app.domain.enums import QuoteLossReason, QuoteOutcomeStatus

    _sync(session, _Source([], quotes=[_quote("A", 10)]))
    quote_service.set_outcome(
        session, ORG, quote_document_ref="A", status=QuoteOutcomeStatus.LOST,
        loss_reason=QuoteLossReason.PRICE, lost_to="Sandvik",
        customer_ref="Acme")
    session.commit()

    _sync(session, _Source([], quotes=[]))
    assert _refs(session, models.QuoteDoc) == set()
    row = session.query(models.QuoteOutcome).one()
    assert (row.quote_document_ref, row.status, row.lost_to) == ("A", "LOST", "Sandvik")


def test_a_quote_the_source_holds_no_lines_for_is_not_re_fetched_for_ever(session):
    """The cursor used to be written only for a quote that came back *with*
    lines, so a header somebody raised and never filled in was never marked
    as held and paid its detail call again on every run."""
    _sync(session, _Source([], quotes=[_quote("A", 10, lines=False)]))
    held = {r.doc_id for r in session.query(models.IngestedDocument).filter_by(
        organization_id=ORG, doc_type="quote")}
    assert held == {"A"}, "a lineless quote is still a quote this book holds"


def test_a_quotes_only_pull_counts_as_having_written_something(session):
    """``wrote_anything`` decides whether a run reads PARTIAL or FAILED. It
    listed ten kinds and not quotes, so a pull that read several hundred
    quotes and nothing else was reported as having written nothing."""
    svc = _sync(session, _Source([], quotes=[_quote("A", 10)]))
    assert svc.report.quote_documents == 1
    assert svc.report.wrote_anything is True


def test_an_invoice_deleted_in_zoho_is_removed_from_pie(session):
    _sync(session, _Source([_invoice("A", 10), _invoice("B", 20)]))
    assert _refs(session, models.InvoiceDoc) == {"A", "B"}

    # B is gone from Zoho on the next pull.
    svc = _sync(session, _Source([_invoice("A", 10)]))

    assert _refs(session, models.InvoiceDoc) == {"A"}
    assert {r["ref"] for r in svc.report.retired} == {"B"}
    # Its lines go with it — a header removed alone would leave revenue with
    # nothing to attribute it to.
    assert not [t for t in _refs(session, models.SalesTxn) if t.startswith("B:")]


def test_a_retired_invoice_stops_counting_everywhere_derived(session):
    """Retirement supersedes the document's events, which is what makes every
    derived thing forget it — without a cascade of deletes to keep in step."""
    from app.state.engine import build, load
    from app.state.reducers.trade import CUSTOMER_MONTH

    _sync(session, _Source([_invoice("A", 10), _invoice("B", 20)]))
    build(session, ORG, as_of=TODAY)
    session.commit()
    before = sum(float(v["revenue"]) for v in
                 load(session, ORG, CUSTOMER_MONTH, TODAY).values())

    _sync(session, _Source([_invoice("A", 10)]))
    build(session, ORG, as_of=TODAY)
    session.commit()
    after = sum(float(v["revenue"]) for v in
                load(session, ORG, CUSTOMER_MONTH, TODAY).values())

    assert after == before - 5000, "the fold must forget a retired invoice"


def test_an_invoice_voided_in_zoho_is_treated_as_absent(session):
    """`ZohoApiSource` drops void and draft documents before recording them as
    seen, so voiding in Zoho removes it here. Asserted at the seam this test can
    reach: a source that stops listing it produces the same outcome."""
    _sync(session, _Source([_invoice("A", 10), _invoice("V", 15)]))
    assert "V" in _refs(session, models.InvoiceDoc)

    _sync(session, _Source([_invoice("A", 10)]))
    assert "V" not in _refs(session, models.InvoiceDoc)


# ── the guards, which matter more ───────────────────────────────────────────
def test_a_pull_cut_short_retires_nothing(session):
    """The dangerous case. A pull thrown out by the rate limiter has seen part
    of the book, and treating the part it never reached as deleted would
    destroy real history on a bad network afternoon."""
    _sync(session, _Source([_invoice("A", 10), _invoice("B", 20)]))

    svc = _sync(session, _Source([_invoice("A", 10)], complete=False))

    assert _refs(session, models.InvoiceDoc) == {"A", "B"}
    assert svc.report.retired == []


def test_a_document_older_than_the_window_is_never_retired(session):
    """Absence from a search that did not include it says nothing at all.

    The first pull reaches back a year; the second only thirty days. The old
    invoice is not in the second listing because nobody looked for it.
    """
    _sync(session, _Source([_invoice("OLD", 200), _invoice("NEW", 5)]))
    assert _refs(session, models.InvoiceDoc) == {"OLD", "NEW"}

    narrow = _Source([_invoice("NEW", 5)], since=TODAY - timedelta(days=30))
    svc = _sync(session, narrow)

    assert "OLD" in _refs(session, models.InvoiceDoc), (
        "a document the pull never looked for is not a document Zoho deleted")
    assert svc.report.retired == []


def test_a_source_that_reports_no_listing_retires_nothing(session):
    """The mock source and every test double predate this contract. A source
    that does not say what it saw must produce no retirement at all, rather
    than an empty set that reads as "Zoho has nothing"."""
    class Silent(_Source):
        def list_invoices(self, skip=None):
            return list(self._invoices)     # never touches `listed`

    _sync(session, _Source([_invoice("A", 10), _invoice("B", 20)]))
    svc = _sync(session, Silent([_invoice("A", 10)]))

    assert _refs(session, models.InvoiceDoc) == {"A", "B"}
    assert svc.report.retired == []


def test_retirement_clears_the_resume_cursor_too(session):
    """Otherwise the next pull believes it still holds the document, skips it,
    and never notices it has come back."""
    _sync(session, _Source([_invoice("A", 10), _invoice("B", 20)]))
    _sync(session, _Source([_invoice("A", 10)]))

    held = {r.doc_id for r in session.query(models.IngestedDocument).filter_by(
        organization_id=ORG, doc_type="invoice").all()}
    assert held == {"A"}


def test_a_document_that_comes_back_is_read_again(session):
    """The round trip. Retiring must not be sticky — an invoice restored in
    Zoho has to reappear here."""
    _sync(session, _Source([_invoice("A", 10), _invoice("B", 20)]))
    _sync(session, _Source([_invoice("A", 10)]))
    assert _refs(session, models.InvoiceDoc) == {"A"}

    _sync(session, _Source([_invoice("A", 10), _invoice("B", 20)]))
    assert _refs(session, models.InvoiceDoc) == {"A", "B"}


def test_an_unchanged_book_retires_nothing(session):
    """The everyday case, and the one a bug here would be loudest in."""
    invoices = [_invoice("A", 10), _invoice("B", 20), _invoice("C", 30)]
    _sync(session, _Source(invoices))
    svc = _sync(session, _Source(invoices))

    assert svc.report.retired == []
    assert _refs(session, models.InvoiceDoc) == {"A", "B", "C"}


# ── the third guard: only this connection's documents ───────────────────────
# `_mirror`'s docstring has always named three guards and implemented two. The
# organization above has one connection, so every test to this point exercises
# the sweep with nothing to confuse it. These are the two-company cases.
def test_one_connections_sweep_does_not_retire_anothers_documents(session):
    """The guard `_mirror` documents and, until now, did not implement.

    Three Zoho companies were safe only because Zoho issues globally unique
    ids, so no listing ever omitted a document another company held *under a
    ref this one also used*. That is a property of the source, not of this
    code, and the first connector that numbers per company loses it.
    """
    _sync_as(session, _Source([_invoice("A1", 10)]), "conn_a")
    _sync_as(session, _Source([_invoice("B1", 10)]), "conn_b")
    assert _refs(session, models.InvoiceDoc) == {"A1", "B1"}

    # A pulls again. Its listing has never mentioned B1 and never will.
    svc = _sync_as(session, _Source([_invoice("A1", 10)]), "conn_a")

    assert _refs(session, models.InvoiceDoc) == {"A1", "B1"}
    assert svc.report.retired == []


def test_superseding_one_connections_document_leaves_anothers_events_live(session):
    """The log is what every derived state is replayed from, so an over-broad
    supersede does not merely hide a document — it rebuilds the states without
    it."""
    _sync_as(session, _Source([_invoice("A1", 10)]), "conn_a")
    _sync_as(session, _Source([_invoice("B1", 10)]), "conn_b")

    EventLog(session, ORG, connector="zoho",
             connection_id="conn_a").supersede("invoice", "B1")
    session.commit()

    live_b = [e for e in EventLog(session, ORG, connector="zoho",
                                  connection_id="conn_b").live()
              if e.source_doc_id == "B1"]
    assert live_b, "conn_b's events were superseded by conn_a's sweep"


def test_retiring_a_colliding_ref_does_not_delete_the_other_companys_rows(session):
    """The case the connection-scoped sweep alone could not reach.

    Kept in its original form rather than rewritten now that it passes. It was
    written as `xfail(strict=True)` against `retire_document` matching on
    `(organization_id, external_ref)` — scoping the sweep kept another company's
    document out of the *retire list*, but nothing stopped the *delete* from
    reaching a colliding reference, because the fact tables carried no
    connection to filter on. The provenance migration gave them one, the strict
    xfail turned into a failure the moment it started passing, and the marker
    came off in the same change. That is the whole point of an armed tripwire:
    nobody had to remember it existed.
    """
    _sync_as(session, _Source([_invoice("1", 10)]), "conn_a")
    _sync_as(session, _Source([_invoice("1", 10)]), "conn_b")

    _sync_as(session, _Source([]), "conn_a")      # A's "1" is genuinely gone

    assert _refs(session, models.InvoiceDoc) == {"1"}   # B's survives


def test_two_connections_can_hold_the_same_reference_at_all(session):
    """The widened key, from the other side.

    Every test above asks whether one company's sweep spares another's rows.
    This asks the prior question: can the two rows coexist? Under
    `(organization_id, external_ref)` the second write did not raise — it
    upserted onto the first company's row, and one document quietly became the
    other. Both surviving as distinct rows is the thing the migration bought.
    """
    _sync_as(session, _Source([_invoice("1", 10)]), "conn_a")
    _sync_as(session, _Source([_invoice("1", 10)]), "conn_b")

    rows = session.query(models.InvoiceDoc).filter_by(
        organization_id=ORG, external_ref="1").all()
    assert {r.connection_id for r in rows} == {"conn_a", "conn_b"}


def test_a_document_with_no_recorded_connection_is_not_retired(session):
    """Unknown provenance is not a licence to delete.

    A row nobody recorded a connection for might belong to this company or to
    one whose rows predate connections entirely. Sweeping it assumes the
    friendlier answer, which is the benign default §1 forbids — and the two
    mistakes are not symmetric: a stale document is recoverable by a re-sync,
    another company's history is recoverable only from a backup.
    """
    _sync(session, _Source([_invoice("L1", 10)]))        # legacy: no connection

    svc = _sync_as(session, _Source([]), "conn_a")       # a real connection sweeps

    assert _refs(session, models.InvoiceDoc) == {"L1"}
    assert svc.report.unattributable == 1


def test_a_neighbours_row_cannot_pull_a_document_into_a_window_it_is_outside(
        session):
    """The window is this company's own, and it was another company's too.

    ``ingested_in_window`` pinned the *reference* to this connection through the
    cursor, then applied its date bound to whatever row carried that reference.
    Where two connected companies issue one reference — which is the whole
    premise of the qualified pointer — this company's document could sit outside
    the covered window while the neighbour's sat inside it, and the date test
    would pass on the neighbour's row. The reference then counted as held, the
    listing had never looked for it, and ``retire_document`` — correctly scoped
    to this connection — would delete *this* company's row: the one that should
    never have been a candidate.

    Here ``conn_a``'s invoice is 400 days old and outside any window a pull
    covers, and ``conn_b`` holds the same reference dated inside it. ``conn_a``
    then pulls an empty book. Nothing of A's may be retired, because nothing of
    A's was ever looked for.

    No connector shipped today can reach this — every reader keys
    ``external_ref`` on a system-wide id, which ``normalize_quote_document``
    pins — so this is the property held in place rather than a live bug fixed.
    """
    _sync_as(session, _Source([_invoice("SHARED", 400)]), "conn_a")
    _sync_as(session, _Source([_invoice("SHARED", 10)]), "conn_b")

    svc = _sync_as(session, _Source([]), "conn_a")

    rows = session.query(models.InvoiceDoc).filter_by(
        organization_id=ORG, external_ref="SHARED").all()
    assert {r.connection_id for r in rows} == {"conn_a", "conn_b"}
    assert svc.report.retired == []


# ── a document edited in the source ─────────────────────────────────────────
def _with_lines(ref: str, *lines, customer="c1", stamp="edited"):
    """Invoice ``ref`` holding ``(line_id, item_total)`` lines."""
    return {**_invoice(ref, 10, total=str(sum(int(t) for _, t in lines))),
            "customer_id": customer, "last_modified_time": stamp,
            "line_items": [{"line_item_id": line_id, "item_id": "i1",
                            "quantity": 1, "rate": total, "item_total": total}
                           for line_id, total in lines]}


def test_a_line_removed_from_an_invoice_leaves_with_it(session):
    """Lines are written under their own ids, so an edit that dropped one left
    it beside the others and the document added up to more than it said."""
    _sync(session, _Source([_with_lines("A", ("1", "5000"), ("2", "20000"),
                                        stamp="first")]))
    svc = _sync(session, _Source([_with_lines("A", ("1", "5000"))]))

    assert _refs(session, models.SalesTxn) == {"A:1"}
    held = session.query(models.SalesTxn).one()
    assert held.customer_id in svc.report.touched_customer_ids
    assert held.product_id in svc.report.touched_product_ids


def test_a_line_removed_from_a_bill_leaves_with_it(session):
    class _Bills(_Source):
        def __init__(self, lines, stamp):
            super().__init__([])
            self._bill = {"bill_id": "B", "vendor_id": None, "date": _day(5),
                          "status": "open", "total": "1300",
                          "last_modified_time": stamp,
                          "line_items": [{"line_item_id": ref, "item_id": "i1",
                                          "quantity": 1, "rate": cost}
                                         for ref, cost in lines]}

        def list_bills(self, skip=None):
            return [self._bill]

    _sync(session, _Bills([("1", "300"), ("2", "1000")], "first"))
    svc = _sync(session, _Bills([("1", "300")], "edited"))
    assert _refs(session, models.CostRecord) == {"B:1"}
    assert svc.report.touched_product_ids


def test_an_invoice_whose_lines_were_all_removed_keeps_none(session):
    _sync(session, _Source([_with_lines("A", ("1", "5000"), stamp="first")]))
    _sync(session, _Source([_with_lines("A")]))
    assert _refs(session, models.SalesTxn) == set()
    assert _refs(session, models.InvoiceDoc) == {"A"}, "still money owed"


def test_lines_that_could_not_be_read_are_kept(session):
    """The source stated lines and one made no sense. That is a failure to read
    the document, not a statement that its lines are gone."""
    _sync(session, _Source([_with_lines("A", ("1", "5000"), stamp="first")]))
    broken = _with_lines("A", ("1", "5000"))
    broken["line_items"][0]["quantity"] = "not a number"
    svc = _sync(session, _Source([broken]))
    assert _refs(session, models.SalesTxn) == {"A:1"}
    assert [r["kind"] for r in svc.report.skipped] == ["invoice"]


def test_a_removed_line_never_takes_a_similarly_named_documents_line(session):
    """``_`` matches any character in a prefix match, and some systems put one
    in a document number."""
    _sync(session, _Source([_with_lines("A_1", ("1", "5000"), stamp="first"),
                            _with_lines("AX1", ("9", "7000"), stamp="first")]))
    _sync(session, _Source([_with_lines("A_1", ("2", "5000")),
                            _with_lines("AX1", ("9", "7000"), stamp="first")]))
    assert _refs(session, models.SalesTxn) == {"A_1:2", "AX1:9"}


# ── orders, payments and credits follow the source too ──────────────────────
class _Supply(_Source):
    """A source holding one of everything ``run_supply`` reads, or none of it."""

    def __init__(self, *, held=True, complete=True, applied=True, currency=None):
        super().__init__([], complete=complete)
        self._held = held
        self._applied = applied
        self._currency = currency

    def _listing(self, kind, id_key, row):
        seen = self.listed.setdefault(kind, set())
        if self._held:
            seen.add(row[id_key])
            yield {**row, "currency_code": self._currency}
        if self._complete:
            self.listing_complete.add(kind)

    def list_sales_orders(self):
        return self._listing("salesorder", "salesorder_id", {
            "salesorder_id": "SO1", "customer_id": "c1", "date": _day(5),
            "status": "open", "total": "700000"})

    def list_purchase_orders(self):
        return self._listing("purchaseorder", "purchaseorder_id", {
            "purchaseorder_id": "PO1", "date": _day(5), "status": "open",
            "total": "500000", "quantity_yet_to_receive": 5})

    def list_customer_payments(self, skip=None):
        return self._listing("customerpayment", "payment_id", {
            "payment_id": "P1", "customer_id": "c1", "date": _day(5),
            "amount": "100", "invoices": self._apps("invoice", "invoice_payment_id")})

    def list_vendor_payments(self, skip=None):
        return self._listing("vendorpayment", "payment_id", {
            "payment_id": "VP1", "date": _day(5), "amount": "100",
            "bills": self._apps("bill", "bill_payment_id")})

    def list_credit_notes(self, skip=None):
        return self._listing("creditnote", "creditnote_id", {
            "creditnote_id": "CN1", "customer_id": "c1", "date": _day(5),
            "total": "100",
            "invoices_credited": self._apps("invoice", "creditnote_invoice_id")})

    def list_vendor_credits(self, skip=None):
        return self._listing("vendor_credit", "vendor_credit_id", {
            "vendor_credit_id": "VC1", "date": _day(5), "total": "100",
            "bills_credited": [{**a, "amount": "100"} for a in
                               self._apps("bill", "vendor_credit_bill_id")]})

    def _apps(self, document, key):
        if not self._applied:
            return []
        return [{key: f"{document}-app", f"{document}_id": "D1",
                 "date": _day(9), "amount_applied": "100"}]


_SUPPLY_HEADERS = (models.SalesOrderDoc, models.PurchaseOrderDoc,
                   models.PaymentReceipt, models.VendorPaymentDoc,
                   models.CreditNoteDoc, models.VendorCreditDoc)
_SUPPLY_APPLICATIONS = (models.PaymentApplication, models.BillPaymentApplication,
                        models.CreditNoteApplication, models.VendorCreditApplication)


def _held(session, tables) -> list[int]:
    return [session.query(table).filter_by(organization_id=ORG).count()
            for table in tables]


def _book_in_rupees(session) -> None:
    session.add(models.Organization(organization_id=ORG, name=ORG, currency="INR"))
    session.commit()


def test_an_order_payment_or_credit_in_another_currency_is_refused_and_leaves(session):
    """Every total here is a bare number, so EUR 100 was added up as 100 of this
    book's currency. One stored before it was refused has to go as well."""
    _book_in_rupees(session)
    _sync(session, _Supply())
    assert _held(session, _SUPPLY_HEADERS) == [1] * 6

    svc = _sync(session, _Supply(currency="EUR"))
    assert _held(session, _SUPPLY_HEADERS) == [0] * 6
    assert _held(session, _SUPPLY_APPLICATIONS) == [0] * 4
    refused = {s["kind"]: s["context"] for s in svc.report.skipped
               if s["code"] == "FOREIGN_CURRENCY"}
    assert set(refused) == {"sales_order", "purchase_order", "payment",
                            "vendor_payment", "credit_note", "vendor_credit"}
    assert all(c["document_currency"] == "EUR" and c["total"]
               for c in refused.values())

    # Refused again next time, and there is nothing left to retire.
    assert _sync(session, _Supply(currency="EUR")).report.retired == []


def test_an_order_payment_or_credit_in_the_books_currency_stays(session):
    _book_in_rupees(session)
    svc = _sync(session, _Supply(currency="INR"))
    assert _held(session, _SUPPLY_HEADERS) == [1] * 6
    assert svc.report.foreign_currency_unknown == 0


def test_an_order_payment_or_credit_deleted_in_the_source_leaves_this_book(session):
    """Only invoices, bills and quotes were ever swept, so a voided order stayed
    open for good and committed demand only ever grew."""
    _sync(session, _Supply())
    assert _held(session, _SUPPLY_HEADERS) == [1] * 6
    assert _held(session, _SUPPLY_APPLICATIONS) == [1] * 4

    svc = _sync(session, _Supply(held=False))
    assert _held(session, _SUPPLY_HEADERS) == [0] * 6
    assert _held(session, _SUPPLY_APPLICATIONS) == [0] * 4, "nothing left settling"
    assert len(svc.report.retired) == 6
    live = {(e.source_doc_type, e.source_doc_id)
            for e in EventLog(session, ORG).live()}
    assert not live & {("sales_order", "SO1"), ("purchase_order", "PO1"),
                       ("customer_payment", "P1"), ("vendor_payment", "VP1")}


def test_a_supply_listing_cut_short_removes_nothing(session):
    _sync(session, _Supply())
    svc = _sync(session, _Supply(held=False, complete=False))
    assert _held(session, _SUPPLY_HEADERS) == [1] * 6
    assert svc.report.retired == []


def test_a_settlement_taken_back_in_the_source_is_taken_back_here(session):
    _sync(session, _Supply())
    _sync(session, _Supply(applied=False))
    assert _held(session, _SUPPLY_APPLICATIONS) == [0] * 4
    assert _held(session, _SUPPLY_HEADERS) == [1] * 6


def test_a_document_deleted_before_a_full_re_read_is_still_removed(session):
    """A full re-read empties the resume cursor first. The sweep used to look
    there for what was held, so it found nothing and the document stayed."""
    _sync(session, _Source([_invoice("A", 10), _invoice("B", 20)]))
    svc = SyncService(session, _Source([_invoice("A", 10)]), ORG, resume=False)
    svc.begin()
    svc.run()
    session.commit()
    assert _refs(session, models.InvoiceDoc) == {"A"}
