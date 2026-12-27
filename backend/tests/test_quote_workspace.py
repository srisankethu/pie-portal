"""The quote workspace: drafts that persist, are numbered, are shared, and
start with no customer.

Three defects with one cause — nothing durable held a quote — and these are
the tests that pin the fix from the outside:

* the number was ``QB-`` plus the clock modulo 100000, so ``QB-37491`` on a
  desk's first quote of the day; it is a per-organization sequence now;
* every quote opened against whichever customer the last draft carried, and
  an empty customer was unrepresentable; empty is the default now, and the
  customer is chosen — or changed — in place;
* a draft lived in one process's memory and one browser's ``localStorage``;
  it is a row now, on every desk's list, that a restart does not forget.

Same fixture shape as ``test_quote_flow``: the quote endpoints on their own
database, signed in through the product's only login.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import dbsupport
import piesupport
from app import enquiry, quote_workspace
from app.db import get_session
from app.domain import models  # noqa: F401  (populate metadata)
from app.domain.enums import QuoteLossReason, QuoteOutcomeStatus
from app.routers import admin, platform_auth, quote
from app.routers.quote import QuoteBooks, books_for_quote
from app.seed import SEED_PASSWORD, ensure_org_and_users, provision_organization
from app.store import Line, Quote, store
from app.zoho import MockZoho

OWNER = "s.menon@pie.example"
SALES = "r.nair@pie.example"
ORG = "org_pie"
COMPANY = piesupport.company_id("cx_quote_workspace")
#: The same test conftest.py runs: most of this file needs no engine, and the
#: one intake test is marked ``requires_pie`` and skipped without it.
PIE_AVAILABLE = (Path(os.environ["PIE_PARSER_ROOT"]) / "tools" / "resolve_rfq.py").exists()


@pytest.fixture()
def client():
    engine = dbsupport.fresh_engine()
    Maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False,
                         future=True)
    s = Maker()
    ensure_org_and_users(s)
    s.add(models.ZohoConnection(connection_id=COMPANY, organization_id=ORG,
                                label="SLS Engineers", zoho_organization_id="z1"))
    s.commit()
    s.close()
    if PIE_AVAILABLE:
        piesupport.give_company_a_catalogue(COMPANY)

    api = FastAPI()
    api.include_router(platform_auth.router)
    api.include_router(quote.router)
    api.include_router(admin.router)

    def _override():
        sess = Maker()
        try:
            yield sess
            sess.commit()
        finally:
            sess.close()

    api.dependency_overrides[get_session] = _override
    tc = TestClient(api)
    tc.Maker = Maker
    return tc


def _hdr(c: TestClient, email: str) -> dict:
    r = c.post("/api/v1/auth/login", json={"email": email, "password": SEED_PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture()
def owner(client):
    return _hdr(client, OWNER)


@pytest.fixture()
def sales(client):
    return _hdr(client, SALES)


def _line(id_: str, code: str = "2001174", price: float | None = 500.0) -> Line:
    return Line(id=id_, raw=f"{code} x10", reqCode=code, reqDesc=code, reqQty=10,
                rel="EXACT", supplyCode=code, candidates=[], outcome="OK",
                semantics="EXACT", inBooks=True, listPrice=520.0, quoted=price,
                # A healthy cost on record, because a line without one is held
                # for a signature and these tests are about everything else.
                cost=300.0,
                priceSource="USER" if price is not None else "LIST")


def _seed_lines(client, quote_id: str, *lines: Line) -> None:
    """Put lines on a draft without the engine, straight through the workspace."""
    with client.Maker() as s:
        q = quote_workspace.load(s, ORG, quote_id)
        q.lines.extend(lines)
        quote_workspace.save(s, q, None)
        s.commit()


# ── the number ───────────────────────────────────────────────────────────────
def test_quotes_are_numbered_in_sequence_per_organization(client, owner):
    """QB-0001, QB-0002, QB-0003 — not the clock."""
    numbers = [client.post("/api/v1/quotes", json={}, headers=owner).json()["number"]
               for _ in range(3)]
    assert numbers == ["QB-0001", "QB-0002", "QB-0003"], numbers


def test_another_organization_starts_its_own_sequence(client, owner):
    client.post("/api/v1/quotes", json={}, headers=owner)
    client.post("/api/v1/quotes", json={}, headers=owner)

    s = client.Maker()
    provision_organization(s, name="Rival Distributors", owner_email="o@rival.example",
                           owner_name="Rival Owner", org_id="org_rival",
                           password=SEED_PASSWORD, must_change_password=False)
    s.add(models.ZohoConnection(connection_id="cx_rival", organization_id="org_rival",
                                label="Rival", zoho_organization_id="z9"))
    s.commit()
    s.close()

    rival = _hdr(client, "o@rival.example")
    assert client.post("/api/v1/quotes", json={}, headers=rival).json()["number"] == "QB-0001"
    # And it did not disturb ours.
    assert client.post("/api/v1/quotes", json={}, headers=owner).json()["number"] == "QB-0003"


def test_a_removed_draft_does_not_give_its_number_back(client, owner):
    """A number is minted once. Reusing QB-0002 after the first QB-0002 was
    removed would put two quotes behind one number in anybody's notes — which
    is why "remove" archives the row rather than deleting it."""
    first = client.post("/api/v1/quotes", json={}, headers=owner).json()
    second = client.post("/api/v1/quotes", json={}, headers=owner).json()
    assert client.delete(f"/api/v1/quotes/{second['id']}", headers=owner).status_code == 200
    third = client.post("/api/v1/quotes", json={}, headers=owner).json()
    assert [first["number"], second["number"], third["number"]] == [
        "QB-0001", "QB-0002", "QB-0003"]


def test_the_reference_still_carries_a_tail_beyond_the_number(client, owner):
    """The ERP idempotency key is not the bare number: two tenants can both be
    QB-0001, and a shared ledger must tell them apart."""
    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    assert q["reference"].startswith(q["number"] + "-")
    assert len(q["reference"]) > len(q["number"]) + 1


# ── the customer ─────────────────────────────────────────────────────────────
def test_a_new_quote_has_no_customer(client, owner):
    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    assert q["customer"] == ""
    assert q["customerId"] is None
    got = client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()
    assert got["customer"] == "", "the placeholder is back"


def test_the_customer_is_chosen_in_place(client, owner):
    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    r = client.put(f"/api/v1/quotes/{q['id']}/customer",
                   json={"customer": "Pitti Engineering", "customer_id": "c-pitti"},
                   headers=owner)
    assert r.status_code == 200, r.text
    assert r.json()["customer"] == "Pitti Engineering"
    assert r.json()["customerId"] == "c-pitti"
    # Same quote, same number — not a new one.
    assert r.json()["id"] == q["id"] and r.json()["number"] == q["number"]
    got = client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()
    assert got["customer"] == "Pitti Engineering"


def test_an_empty_customer_cannot_be_chosen(client, owner):
    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    r = client.put(f"/api/v1/quotes/{q['id']}/customer",
                   json={"customer": "   "}, headers=owner)
    assert r.status_code == 400


def test_a_quote_with_no_customer_cannot_be_sent(client, owner):
    """The send names why rather than writing a document for nobody."""
    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    _seed_lines(client, q["id"], _line("L1"))
    r = client.post(f"/api/v1/quotes/{q['id']}/estimate", headers=owner).json()
    assert r["ok"] is False
    assert "customer" in r["message"].lower()


@pytest.mark.requires_pie
def test_choosing_a_customer_re_resolves_the_lines_and_keeps_typed_prices(client, owner):
    """The RFQ was pasted first, the customer named second — the ordinary
    order. The lines are resolved again for the customer, and the price the
    desk typed stays where the same product came back."""
    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    q = client.post(f"/api/v1/quotes/{q['id']}/intake", json={"text": "2001174, 20"},
                    headers=owner).json()
    line = q["lines"][0]
    assert line["rel"] == "EXACT"
    client.post(f"/api/v1/quotes/{q['id']}/lines/{line['id']}/price",
                json={"price": 431}, headers=owner)

    r = client.put(f"/api/v1/quotes/{q['id']}/customer",
                   json={"customer": "Pitti Engineering"}, headers=owner)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["customer"] == "Pitti Engineering"
    assert len(body["lines"]) == 1
    after = body["lines"][0]
    assert after["id"] == line["id"], "the line kept its id — snapshots key on it"
    assert after["rel"] == "EXACT"
    assert after["quoted"] == 431 and after["priceSource"] == "USER"
    assert "1 price(s) you typed kept" in body["note"]


# ── the workspace ────────────────────────────────────────────────────────────
def test_the_list_is_shared_across_the_organization(client, owner, sales):
    mine = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=sales).json()
    theirs = client.post("/api/v1/quotes", json={}, headers=owner).json()

    for hdr in (owner, sales):
        rows = client.get("/api/v1/quotes", headers=hdr).json()["quotes"]
        assert {r["id"] for r in rows} == {mine["id"], theirs["id"]}
    by_id = {r["id"]: r for r in client.get("/api/v1/quotes", headers=owner).json()["quotes"]}
    assert by_id[mine["id"]]["createdBy"], "the row says whose it is"
    assert by_id[mine["id"]]["customer"] == "Pitti"
    assert by_id[theirs["id"]]["customer"] == ""
    assert by_id[theirs["id"]]["readiness"] == "EMPTY"


def test_the_list_carries_no_cost_or_margin(client, owner):
    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    ln = _line("L1")
    ln.cost = 300.0
    _seed_lines(client, q["id"], ln)
    row = client.get("/api/v1/quotes", headers=owner).json()["quotes"][0]
    flat = " ".join(row.keys()).lower()
    assert "cost" not in flat and "margin" not in flat and "floor" not in flat
    assert row["total"] > 0, "the selling total is the one figure the list carries"


def test_another_tenant_sees_nothing_of_ours(client, owner):
    client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner)
    s = client.Maker()
    provision_organization(s, name="Rival Distributors", owner_email="o@rival.example",
                           owner_name="Rival Owner", org_id="org_rival",
                           password=SEED_PASSWORD, must_change_password=False)
    s.commit()
    s.close()
    rival = _hdr(client, "o@rival.example")
    assert client.get("/api/v1/quotes", headers=rival).json()["quotes"] == []


def test_a_draft_survives_the_process_that_made_it(client, owner):
    """The whole point. A fresh session reads the row back into the same
    object the request that wrote it held — lines, price, cost and all."""
    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    ln = _line("L1")
    ln.cost = 300.0
    _seed_lines(client, q["id"], ln)

    with client.Maker() as s:
        again = quote_workspace.load(s, ORG, q["id"])
    assert again is not None
    assert again.number == q["number"]
    assert [x.id for x in again.lines] == ["L1"]
    assert again.lines[0].quoted == 500.0
    assert again.lines[0].cost == 300.0, "the server's copy keeps the cost"
    # And it is the API's answer too, on a request that shares nothing with
    # the one that wrote it.
    got = client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()
    assert got["lines"][0]["quoted"] == 500.0
    assert got["savedAt"], "the row says when it was written"


def test_a_salesperson_reads_the_persisted_line_without_its_cost(client, owner, sales):
    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    ln = _line("L1")
    ln.cost = 300.0
    _seed_lines(client, q["id"], ln)
    got = client.get(f"/api/v1/quotes/{q['id']}", headers=sales).json()
    assert "economics" not in got["lines"][0]
    assert "marginFloor" not in got


def test_removing_a_draft(client, owner):
    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    assert client.delete(f"/api/v1/quotes/{q['id']}", headers=owner).status_code == 200
    assert client.get(f"/api/v1/quotes/{q['id']}", headers=owner).status_code == 404
    assert client.get("/api/v1/quotes", headers=owner).json()["quotes"] == []
    # Gone is gone; a second removal is a 404 like any unknown id.
    assert client.delete(f"/api/v1/quotes/{q['id']}", headers=owner).status_code == 404


# ── one quote, two records, one join ────────────────────────────────────────
# A sent draft and the ERP's own row for the same document, joined on system,
# company and the ERP's id — never on a surrogate — and only where that names
# exactly one row.

def _erp_row(s, ref: str, *, connection_id: str, status: str = "sent",
             outcome: str = "UNRECORDED", decided=None) -> None:
    from datetime import date
    s.add(models.QuoteDoc(
        organization_id=ORG, connector="zoho", connection_id=connection_id,
        external_ref=ref, number=f"EST-{ref}", customer_ref="Pitti",
        date=date(2026, 9, 1), source_status=status, outcome=outcome,
        decided_on=decided))


def _sent(client, owner, *, doc_id: str, connection_id: str | None) -> str:
    from app.commercial import quote_service
    from app.store import store

    # Named, because the second test connects a second company and an
    # organization reading two books is asked which one a quote is from.
    r = client.post("/api/v1/quotes", json={"customer": "Pitti", "connection_id": COMPANY},
                    headers=owner)
    assert r.status_code == 200, r.text
    q = r.json()
    _seed_lines(client, q["id"], _line("L1"))
    with client.Maker() as s:
        draft = quote_workspace.load(s, ORG, q["id"])
        quote_service.record_document(
            s, ORG, quote_id=q["id"], external_system="zoho",
            connection_id=connection_id, number=f"EST-{doc_id}", document_id=doc_id,
            line_count=1, fingerprint=store.priced_fingerprint(draft))
        s.commit()
    return q["id"]


def test_a_sent_quote_shows_what_the_erp_says_once_the_sync_has_read_it(client, owner):
    qid = _sent(client, owner, doc_id="est-1", connection_id=COMPANY)
    rows = client.get("/api/v1/quotes", headers=owner).json()["quotes"]
    row = next(r for r in rows if r["id"] == qid)
    assert row["sent"]["number"] == "EST-est-1"
    assert row["sent"]["erp"] is None, "nothing to say until a sync has read it"
    assert row["company"] == "SLS Engineers" and row["connectionId"] == COMPANY
    assert row["origin"]["connection_id"] == COMPANY

    with client.Maker() as s:
        _erp_row(s, "est-1", connection_id=COMPANY, status="sent")
        s.commit()
    rows = client.get("/api/v1/quotes", headers=owner).json()["quotes"]
    erp = next(r for r in rows if r["id"] == qid)["sent"]["erp"]
    assert erp["sourceStatus"] == "sent" and erp["outcome"] == "UNRECORDED"
    assert erp["number"] == "EST-est-1"
    # The builder reads the same join.
    q = client.get(f"/api/v1/quotes/{qid}", headers=owner).json()
    assert q["estimate"]["erp"]["sourceStatus"] == "sent"
    assert q["company"] == "SLS Engineers"


def test_the_same_id_in_another_companys_book_does_not_join(client, owner):
    """Two books can issue one id. A document that says which book it went
    into joins only to that book's row; one that does not (written before the
    company was recorded) joins to nothing rather than to either."""
    with client.Maker() as s:
        s.add(models.ZohoConnection(connection_id="cx_other", organization_id=ORG,
                                    label="4U Precision", zoho_organization_id="z2"))
        _erp_row(s, "est-2", connection_id="cx_other", status="accepted")
        _erp_row(s, "est-2", connection_id=COMPANY, status="sent")
        s.commit()
    qualified = _sent(client, owner, doc_id="est-2", connection_id=COMPANY)
    legacy = _sent(client, owner, doc_id="est-2", connection_id=None)
    rows = {r["id"]: r for r in client.get("/api/v1/quotes", headers=owner).json()["quotes"]}
    assert rows[qualified]["sent"]["erp"]["sourceStatus"] == "sent"
    assert rows[legacy]["sent"]["erp"] is None


def test_a_legacy_document_joins_while_the_bare_id_is_unique(client, owner):
    with client.Maker() as s:
        _erp_row(s, "est-3", connection_id=COMPANY, status="viewed")
        s.commit()
    qid = _sent(client, owner, doc_id="est-3", connection_id=None)
    rows = client.get("/api/v1/quotes", headers=owner).json()["quotes"]
    assert next(r for r in rows if r["id"] == qid)["sent"]["erp"]["sourceStatus"] == "viewed"


def test_a_mark_sent_on_top_of_an_erp_send_does_not_hide_the_erps_decision(client, owner):
    """One outcome of record, read from both directions.

    Sent to the ERP as revision 1, then re-priced and marked as sent by hand
    as revision 2 — a MANUAL row with no document id — and then the customer
    accepts revision 1's estimate in the ERP. The platform side used to join
    the ERP through the newest confirmed document, the MANUAL row, and read
    SENT; the ERP side joined the same human row to the estimate through the
    pointer a mark-sent never clears, and read WON. The record joins through
    the newest ERP-written document now, and the two agree."""
    from datetime import date

    from app.commercial import quote_service
    from app.domain.enums import QuoteOutcomeStatus

    qid = _sent(client, owner, doc_id="est-1", connection_id=COMPANY)
    with client.Maker() as s:
        quote_service.set_outcome(
            s, ORG, quote_id=qid, status=QuoteOutcomeStatus.SENT,
            quote_document_ref="est-1", quote_document_connection_id=COMPANY,
            customer_ref="Pitti")
        s.commit()
    client.post(f"/api/v1/quotes/{qid}/lines/L1/price", json={"price": 480},
                headers=owner)
    marked = client.post(f"/api/v1/quotes/{qid}/mark-sent", headers=owner).json()
    assert marked["ok"] is True and marked["revision"] == 2, marked
    with client.Maker() as s:
        _erp_row(s, "est-1", connection_id=COMPANY, status="accepted",
                 outcome="WON", decided=date(2026, 9, 20))
        s.commit()

    row = next(r for r in client.get("/api/v1/quotes", headers=owner).json()["quotes"]
               if r["id"] == qid)
    # The *sent* document is the mark-sent, and the ERP holds nothing for it…
    assert row["sent"]["channel"] == "MANUAL" and row["sent"]["erp"] is None
    # …and the quote is still won: the ERP accepted a document it produced.
    assert row["readiness"] == "WON"

    with client.Maker() as s:
        human = quote_service.get_outcome(s, ORG, qid)
        platform_side = quote_service.outcomes_of_record(s, ORG, [human])[qid]
        doc = s.query(models.QuoteDoc).filter_by(external_ref="est-1").one()
        erp_side = quote_service.erp_outcomes_of_record(s, ORG, [doc])[doc.quote_document_id]
    assert (platform_side.status, platform_side.source) == (erp_side.status, erp_side.source)
    assert platform_side.status.value == "WON" and platform_side.source.value == "ERP"


# ── revise an ERP quote here ─────────────────────────────────────────────────

def _erp_quote(client, *, ref: str, connection_id: str, customer_id: str,
               customer: str) -> None:
    """A quote the ERP raised: a discounted line the catalogue knows, and a
    freight line naming no item."""
    from datetime import date
    from decimal import Decimal

    with client.Maker() as s:
        s.add(models.QuoteDoc(
            organization_id=ORG, external_ref=ref, number="SQ-1001",
            customer_id=customer_id, customer_ref=customer,
            date=date(2026, 9, 1), source_status="sent", outcome="UNRECORDED",
            total=Decimal("9300"), connector="zoho", connection_id=connection_id))
        s.add(models.ErpQuoteLine(
            organization_id=ORG, quote_ref=ref, external_ref=f"{ref}:l1",
            line_number=0, item_code="2001174", description="Insert 2001174",
            qty=Decimal("10"), unit="pcs", rate=Decimal("1000"),
            # Discounted on the document: the customer was asked for 800 each.
            amount=Decimal("8000"), connector="zoho", connection_id=connection_id))
        s.add(models.ErpQuoteLine(
            organization_id=ORG, quote_ref=ref, external_ref=f"{ref}:l2",
            line_number=1, item_code="", description="Freight",
            qty=Decimal("1"), unit="nos", rate=Decimal("500"),
            amount=Decimal("500"), connector="zoho", connection_id=connection_id))
        s.commit()


@pytest.mark.requires_pie
def test_an_erp_quote_can_be_picked_up_as_a_form_and_saved_as_a_revision(client, owner):
    """The ERP's lines through the ordinary intake — resolved against this
    company's catalogue, priced at what the customer was actually asked to
    pay — into a form that says which quote it revises, and a quote that
    still says so once saved."""
    mine, _ = _two_companies(client)
    _erp_quote(client, ref="erp-1", connection_id=COMPANY, customer_id=mine,
               customer="Alpha Tools")

    r = client.post("/api/v1/quotes/from-erp",
                    json={"connection_id": COMPANY, "ref": "erp-1"}, headers=owner)
    assert r.status_code == 200, r.text
    form = r.json()
    assert form["saved"] is False and form["number"] == ""
    assert form["customer"] == "Alpha Tools" and form["customerId"] == mine
    assert form["connectionId"] == COMPANY and form["company"] == "SLS Engineers"
    assert form["revisionOf"] == {"connection_id": COMPANY, "ref": "erp-1",
                                  "company": "SLS Engineers", "number": "SQ-1001"}
    # Both lines. The freight line names no item, so it arrives under its
    # description and reads as something the catalogue cannot resolve — on
    # the form for the desk to decide, not dropped with nothing saying the
    # original charged for it.
    assert [ln["reqCode"] for ln in form["lines"]] == ["2001174", "Freight"]
    freight = form["lines"][1]
    assert freight["quoted"] == 500.0 and freight["supplyCode"] is None
    assert freight["status"]["kind"] == "technical"
    ln = form["lines"][0]
    assert ln["reqQty"] == 10
    assert ln["quoted"] == 800.0, "the net rate the customer was asked for, not the list rate"
    assert ln["priceSource"] == "USER", "somebody chose it in the ERP — not a rate nobody looked at"

    assert form["revisionOf"]["number"] == "SQ-1001", "the ERP's number, which is what a person calls it"

    saved = client.post(f"/api/v1/quotes/form/{form['id']}/save", headers=owner).json()
    assert saved["saved"] is True and saved["number"] == "QB-0001"
    assert saved["revisionOf"] == form["revisionOf"]
    again = client.get(f"/api/v1/quotes/{saved['id']}", headers=owner).json()
    assert again["revisionOf"]["ref"] == "erp-1"
    assert again["lines"][0]["quoted"] == 800.0

    # And the book knows: the ERP quote now names the revision started from
    # it, so the page opens that rather than offering to pick it up again.
    from app.commercial.insight import quote_book
    from app.domain.origin import Companies
    with client.Maker() as s:
        book = {q.quote_document_ref: q for q in quote_book.build(
            s, ORG, customer_names={}, customer_ids=None, companies=Companies(s, ORG))}
    assert book["erp-1"].platform_revision == {"quote_id": saved["id"], "number": "QB-0001"}
    assert book["erp-1"].to_dict()["platform_revision"]["number"] == "QB-0001"


def test_a_quote_the_reader_may_not_see_cannot_be_picked_up(client, owner, sales):
    """The 404 the lines endpoint gives, for the reason it gives it: whether
    a reference exists in a book you cannot read is itself something you
    should not learn — and a form built from it would be a copy of it."""
    mine, _ = _two_companies(client)
    _erp_quote(client, ref="erp-1", connection_id=COMPANY, customer_id=mine,
               customer="Alpha Tools")
    # Nobody assigned Alpha Tools to this salesperson.
    r = client.post("/api/v1/quotes/from-erp",
                    json={"connection_id": COMPANY, "ref": "erp-1"}, headers=sales)
    assert r.status_code == 404, r.text
    # A reference in another book, and one that names nothing, are the same 404.
    r = client.post("/api/v1/quotes/from-erp",
                    json={"connection_id": "cx_other", "ref": "erp-1"}, headers=owner)
    assert r.status_code == 404, r.text
    r = client.post("/api/v1/quotes/from-erp",
                    json={"connection_id": COMPANY, "ref": "erp-none"}, headers=owner)
    assert r.status_code == 404, r.text
    with client.Maker() as s:
        assert s.query(models.QuoteFormDraft).count() == 0, "a refusal opens no form"


def test_a_quote_whose_lines_were_never_read_cannot_be_picked_up(client, owner):
    """A header the sync holds without its breakdown would make a form of
    nothing wearing the ERP's number. Refused, with the sentence the lines
    endpoint gives — the one that says which sync reads them — and no form
    is opened."""
    from datetime import date
    from decimal import Decimal

    mine, _ = _two_companies(client)
    with client.Maker() as s:
        s.add(models.QuoteDoc(
            organization_id=ORG, external_ref="erp-header", number="SQ-1002",
            customer_id=mine, customer_ref="Alpha Tools", date=date(2026, 9, 1),
            source_status="sent", outcome="UNRECORDED", total=Decimal("100"),
            connector="zoho", connection_id=COMPANY))
        s.commit()
    r = client.post("/api/v1/quotes/from-erp",
                    json={"connection_id": COMPANY, "ref": "erp-header"}, headers=owner)
    assert r.status_code == 409, r.text
    assert "have not been read from your ERP yet" in r.json()["detail"]
    with client.Maker() as s:
        assert s.query(models.QuoteFormDraft).count() == 0


def test_an_unattributed_erp_quote_starts_with_no_customer_not_a_placeholder(client, owner):
    """The book labels a quote nobody attributed "Unattributed". That is a
    label, and it was being written down as the customer's name."""
    from datetime import date
    from decimal import Decimal

    with client.Maker() as s:
        s.add(models.QuoteDoc(
            organization_id=ORG, external_ref="erp-walkin", number="SQ-1003",
            customer_id=None, customer_ref="", date=date(2026, 9, 1),
            source_status="sent", outcome="UNRECORDED", total=Decimal("800"),
            connector="zoho", connection_id=COMPANY))
        s.add(models.ErpQuoteLine(
            organization_id=ORG, quote_ref="erp-walkin", external_ref="erp-walkin:l1",
            line_number=0, item_code="2001174", description="Insert", qty=Decimal("1"),
            unit="pcs", rate=Decimal("800"), amount=Decimal("800"),
            connector="zoho", connection_id=COMPANY))
        s.commit()
    r = client.post("/api/v1/quotes/from-erp",
                    json={"connection_id": COMPANY, "ref": "erp-walkin"}, headers=owner)
    assert r.status_code == 200, r.text
    assert r.json()["customer"] == "" and r.json()["customerId"] is None


def test_a_quote_from_a_disabled_company_is_refused_by_name(client, owner):
    """The book still lists a disabled company's documents — they happened —
    but a revision resolves against that company's catalogue, and a disabled
    company has none. Refused with the company's name and what would change
    the answer, not with the "name the company" sentence the caller had just
    answered. The demo's one ERP quote is in exactly this state: its company
    is disabled on purpose, so nothing pulls from it."""
    mine, _ = _two_companies(client)
    _erp_quote(client, ref="erp-1", connection_id=COMPANY, customer_id=mine,
               customer="Alpha Tools")
    with client.Maker() as s:
        s.get(models.ZohoConnection, COMPANY).enabled = False
        s.commit()

    r = client.post("/api/v1/quotes/from-erp",
                    json={"connection_id": COMPANY, "ref": "erp-1"}, headers=owner)
    assert r.status_code == 409, r.text
    assert r.json()["detail"].startswith("SLS Engineers is disabled")
    assert "Name the company" not in r.text
    # Nothing was opened for it: the desk holds no form for a quote that
    # cannot be revised.
    with client.Maker() as s:
        assert s.query(models.QuoteFormDraft).count() == 0


def test_a_quote_started_from_nothing_revises_nothing(client, owner):
    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    assert q["revisionOf"] is None
    form = client.post("/api/v1/quotes/form", json={}, headers=owner).json()
    assert form["revisionOf"] is None


def test_a_customer_accepting_the_superseded_revision_still_decides_the_quote(client, owner):
    """D2 leaves revision 1 live in the ERP until the desk voids it, so the
    customer can accept it after revision 2 went out. The pointer and the
    newest document both name revision 2, unrecorded — and the platform
    read SENT while the ERP tab showed revision 1 accepted. A customer who
    accepted any document this quote became has decided it: WON, from the
    ERP, on every reader."""
    from datetime import date

    from app.commercial import quote_service
    from app.domain.enums import QuoteOutcomeStatus
    from app.store import store

    qid = _sent(client, owner, doc_id="est-r1", connection_id=COMPANY)
    with client.Maker() as s:
        quote_service.set_outcome(
            s, ORG, quote_id=qid, status=QuoteOutcomeStatus.SENT,
            quote_document_ref="est-r1", quote_document_connection_id=COMPANY,
            customer_ref="Pitti")
        s.commit()
    client.post(f"/api/v1/quotes/{qid}/lines/L1/price", json={"price": 480}, headers=owner)
    with client.Maker() as s:
        draft = quote_workspace.load(s, ORG, qid)
        quote_service.record_document(
            s, ORG, quote_id=qid, external_system="zoho", connection_id=COMPANY,
            number="EST-est-r2", document_id="est-r2", line_count=1, revision=2,
            reference="QB-x-r2", fingerprint=store.priced_fingerprint(draft))
        quote_service.set_outcome(
            s, ORG, quote_id=qid, status=QuoteOutcomeStatus.SENT,
            quote_document_ref="est-r2", quote_document_connection_id=COMPANY,
            customer_ref="Pitti", repoint_from="est-r1")
        # The sync then reads both: the old one accepted, the new one sent.
        _erp_row(s, "est-r1", connection_id=COMPANY, status="accepted",
                 outcome="WON", decided=date(2026, 9, 20))
        _erp_row(s, "est-r2", connection_id=COMPANY, status="sent")
        s.commit()

    row = next(r for r in client.get("/api/v1/quotes", headers=owner).json()["quotes"]
               if r["id"] == qid)
    assert row["sent"]["number"] == "EST-est-r2", "the document the customer holds"
    assert row["readiness"] == "WON", "and the quote is decided all the same"
    with client.Maker() as s:
        human = quote_service.get_outcome(s, ORG, qid)
        record = quote_service.outcomes_of_record(s, ORG, [human])[qid]
        assert (record.status.value, record.source.value) == ("WON", "ERP")
        assert record.erp.external_ref == "est-r1", "decided by the document that was accepted"
        old = s.query(models.QuoteDoc).filter_by(external_ref="est-r1").one()
        erp_side = quote_service.erp_outcomes_of_record(s, ORG, [old])[old.quote_document_id]
        assert (erp_side.status.value, erp_side.source.value) == ("WON", "ERP")


# ── a quote belongs to the company whose catalogue priced it ────────────────

def _two_companies(client) -> tuple[str, str]:
    """A second connected company and one customer in each. Returns the two
    customer ids: (this company's, the other company's)."""
    with client.Maker() as s:
        s.add(models.ZohoConnection(connection_id="cx_other", organization_id=ORG,
                                    label="4U Precision", zoho_organization_id="z2"))
        s.add(models.Customer(customer_id="c_sls", organization_id=ORG,
                              connector="zoho", connection_id=COMPANY,
                              external_id="3300000001", name="Alpha Tools"))
        s.add(models.Customer(customer_id="c_4u", organization_id=ORG,
                              connector="zoho", connection_id="cx_other",
                              external_id="3300000002", name="Beta Works"))
        s.commit()
    return "c_sls", "c_4u"


def test_a_customer_from_another_company_is_refused_by_name_at_creation(client, owner):
    _, theirs = _two_companies(client)
    r = client.post("/api/v1/quotes",
                    json={"customer": "Beta Works", "customer_id": theirs,
                          "connection_id": COMPANY}, headers=owner)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert "4U Precision" in detail and "SLS Engineers" in detail
    assert "Beta Works" in detail


def test_the_customers_own_company_answers_when_none_was_named(client, owner):
    """Starting a quote from an account page in a two-company organization
    used to be asked "which book?" about a customer whose row already says."""
    _, theirs = _two_companies(client)
    r = client.post("/api/v1/quotes",
                    json={"customer": "Beta Works", "customer_id": theirs}, headers=owner)
    assert r.status_code == 200, r.text
    assert r.json()["connectionId"] == "cx_other"
    assert r.json()["company"] == "4U Precision"
    # And with no customer either, the organization is still asked.
    r = client.post("/api/v1/quotes", json={}, headers=owner)
    assert r.status_code == 422


def test_changing_to_a_customer_from_another_company_is_refused(client, owner):
    mine, theirs = _two_companies(client)
    q = client.post("/api/v1/quotes", json={"connection_id": COMPANY}, headers=owner).json()
    r = client.put(f"/api/v1/quotes/{q['id']}/customer",
                   json={"customer": "Beta Works", "customer_id": theirs}, headers=owner)
    assert r.status_code == 422, r.text
    assert "4U Precision" in r.json()["detail"]
    ok = client.put(f"/api/v1/quotes/{q['id']}/customer",
                    json={"customer": "Alpha Tools", "customer_id": mine}, headers=owner)
    assert ok.status_code == 200, ok.text
    assert ok.json()["customerId"] == mine


def test_the_customer_cannot_change_while_a_send_is_unverified(client, owner):
    """The delete guard reads ``latest_document`` and refuses on an UNVERIFIED
    row; the customer guard read ``latest_written_document`` and let one
    through. The retry that row exists for runs under the *same reference*,
    and every writer's pre-flight matches on that reference alone — so a
    quote moved to another customer in between either adopts the first
    customer's document as its own or files a second one under its reference
    in the new customer's book. Same read as the delete guard, same refusal,
    the sentence that says what to settle first."""
    from app.commercial import quote_service
    from app.domain.enums import QuoteDocumentWriteState
    from app.store import store

    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    _seed_lines(client, q["id"], _line("L1"))
    with client.Maker() as s:
        draft = quote_workspace.load(s, ORG, q["id"])
        quote_service.record_document(
            s, ORG, quote_id=q["id"], external_system="zoho", number="",
            document_id=None, line_count=1, reference=q["reference"],
            fingerprint=store.priced_fingerprint(draft),
            write_state=QuoteDocumentWriteState.UNVERIFIED)
        s.commit()
    assert _readiness(client, owner, q["id"]) == "UNVERIFIED_SEND"

    moved = client.put(f"/api/v1/quotes/{q['id']}/customer",
                       json={"customer": "Beta Works"}, headers=owner)
    assert moved.status_code == 409, moved.text
    assert q["reference"] in moved.json()["detail"]
    assert "unverified" in moved.json()["detail"].lower()
    # The two guards agree about the row, and the same customer is no change.
    assert client.delete(f"/api/v1/quotes/{q['id']}", headers=owner).status_code == 409
    same = client.put(f"/api/v1/quotes/{q['id']}/customer",
                      json={"customer": "Pitti"}, headers=owner)
    assert same.status_code == 200, same.text
    assert client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()["customer"] == "Pitti"


def test_a_quote_marked_as_sent_keeps_its_customer_without_naming_a_document(client, owner):
    """A MANUAL row has no document id and an empty number. The refusal used
    to read "sent to Pitti as Zoho Books , which sits on their account there"
    — a ledger entry asserted on the strength of a row whose own response said
    nothing was written."""
    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    _seed_lines(client, q["id"], _line("L1"))
    marked = client.post(f"/api/v1/quotes/{q['id']}/mark-sent", headers=owner).json()
    assert marked["ok"] is True, marked

    moved = client.put(f"/api/v1/quotes/{q['id']}/customer",
                       json={"customer": "Beta Works"}, headers=owner)
    assert moved.status_code == 409, moved.text
    detail = moved.json()["detail"]
    assert "marked as sent" in detail and "Pitti" in detail
    assert "Zoho Books" not in detail and " ," not in detail


def _business_central(client, monkeypatch) -> None:
    """A connected Business Central company, its secret and its spec faked —
    ``_books_for`` decides which catalogue a book gets, and that is the
    question; what the writer is built from is the connector's own test."""
    from app.config import settings
    from app.ingestion import connections as conn, erp

    # Live, or ``select_zoho_service`` answers the mock whatever the reason —
    # and the question here is which catalogue a *live* book gets.
    monkeypatch.setattr(settings, "ZOHO_QUOTE_SERVICE", "live")
    monkeypatch.setattr(conn, "credential_material", lambda s, c: "material")
    real_spec = erp.get_spec

    class _Spec:
        """The real spec — its words, its terms — with only the writer faked."""

        def __init__(self, inner):
            self._inner = inner

        def build_source(self, material):
            assert material == "material"
            return "the writer"

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(erp, "get_spec", lambda key: _Spec(real_spec(key)))
    with client.Maker() as s:
        s.add(models.ZohoConnection(connection_id="cx_bc", organization_id=ORG,
                                    label="Contoso BC", zoho_organization_id="bc-1",
                                    connector="dynamics365"))
        s.commit()


def _synced_item(client, *, code: str, external_id: str, connection_id: str = "cx_bc") -> None:
    from datetime import datetime, timezone

    from app.identity.matchers import normalize_sku

    with client.Maker() as s:
        s.add(models.Product(product_id=f"p_{external_id}", organization_id=ORG,
                             connector="dynamics365", connection_id=connection_id,
                             external_id=external_id, name=code))
        s.add(models.ItemIdentity(identity_id=f"id_{external_id}", organization_id=ORG))
        s.add(models.ItemConnectorRecord(
            record_id=f"rec_{external_id}", organization_id=ORG,
            identity_id=f"id_{external_id}", connector="dynamics365",
            connection_id=connection_id, external_id=external_id,
            sku=normalize_sku(code), product_id=f"p_{external_id}",
            last_synced_at=datetime(2026, 9, 12, 6, tzinfo=timezone.utc)))
        s.commit()


def test_a_registry_connectors_book_reads_the_synced_master(client, monkeypatch):
    """Every line on a Business Central quote read BOOKS OFFLINE — honest about
    live prices and blind to what the sync already held. The book gets the
    synced catalogue once anything has been synced, and the refusing adapter,
    naming the gap, until then."""
    from app.ingestion import connections as conn
    from app.ingestion.synced_catalogue import SyncedCatalogue
    from app.routers.quote import _books_for

    _business_central(client, monkeypatch)
    with client.Maker() as s:
        book = conn.CustomerBook(connection=s.get(models.ZohoConnection, "cx_bc"),
                                 contact_id="cust-7")
        books = _books_for(s, book)
        assert books.system == "dynamics365" and books.writer == "the writer"
        assert books.connection_id == "cx_bc" and books.contact_id == "cust-7"
        assert books.zoho.available is False
        assert "no item master has been synced" in books.zoho.reason
        assert "Business Central" in books.zoho.reason

    _synced_item(client, code="CNMG 120408-MP", external_id="ITEM-900")
    with client.Maker() as s:
        book = conn.CustomerBook(connection=s.get(models.ZohoConnection, "cx_bc"),
                                 contact_id="cust-7")
        books = _books_for(s, book)
        assert isinstance(books.zoho, SyncedCatalogue) and books.zoho.available
        assert books.writer == "the writer", "the writer is the same object either way"
        item = books.zoho.get_item("CNMG120408MP")
        assert item.in_books is True and item.item_id == "ITEM-900"


def test_a_line_answered_from_the_sync_says_so_and_carries_no_list_price(client, monkeypatch):
    """The enrichment every intake runs, against the synced catalogue: the item
    is in the books with its id, nothing is auto-quoted because the master
    holds no selling price, and the line says when the answer was true."""
    from app.ingestion.synced_catalogue import SyncedCatalogue
    from app.store import store

    _business_central(client, monkeypatch)
    _synced_item(client, code="CNMG 120408-MP", external_id="ITEM-900")
    with client.Maker() as s:
        books = SyncedCatalogue(s, ORG, connection_id="cx_bc", connector="dynamics365",
                                label="Business Central")
        held = _line("L1", code="CNMG 120408-MP", price=None)
        held.inBooks, held.listPrice, held.itemId = None, None, None
        store._enrich_from_zoho(held, books)
        absent = _line("L2", code="KCMT 090304 LF", price=None)
        absent.inBooks, absent.listPrice, absent.itemId = None, None, None
        store._enrich_from_zoho(absent, books)

    assert held.inBooks is True and held.itemId == "ITEM-900"
    assert held.listPrice is None and held.quoted is None
    assert held.status()["label"] == "NO PRICE", "priced by a person, never by a guess"
    assert held.booksAsOf == "2026-09-12T06:00:00+00:00"
    assert held.to_dict(False)["booksAsOf"] == held.booksAsOf, "both roles see the stamp"
    assert held.service is None, "not BOOKS OFFLINE: the books answered"

    assert absent.inBooks is False and absent.status()["label"] == "NOT IN BOOKS"
    assert absent.flags()["missingBooks"] is True
    assert absent.booksAsOf == "2026-09-12T06:00:00+00:00", "absent as of the last pull"


class _RegistryWriter:
    """A registry connector's writer as the send sees it: the master's id on
    every line, and a refusal naming the line that arrives without one —
    the contract ``dynamics365`` and ``acumatica`` keep, pinned by their own
    tests. What this proves is the seam in front of it."""

    def __init__(self) -> None:
        self.received: list[list[dict]] = []

    def create_sales_quotes(self, customer, lines, *, customer_ref=None, reference=None):
        from app.ingestion.errors import SourceWriteRefused
        from app.zoho import ZohoEstimate

        missing = [ln["code"] for ln in lines if not ln.get("itemId")]
        if missing:
            raise SourceWriteRefused(
                f"Business Central holds no item for {', '.join(missing)}; the "
                f"line cannot be written.", codes=missing)
        self.received.append([dict(ln) for ln in lines])
        return ZohoEstimate(document_id=f"bc-{len(self.received)}", number="SQ-1001",
                            customer=customer, line_count=len(lines))


def test_a_registry_customers_quote_sends_with_item_ids_from_the_master(client, owner, monkeypatch):
    """End to end from the synced master to the writer: the item id the sync
    holds lands on the line the writer receives, and a line the master does
    not hold reaches the writer without one — where the connector's own
    refusal names it. The plan's Phase 5 test, as the seam allows."""
    from app.ingestion.synced_catalogue import SyncedCatalogue
    from app.routers.quote import QuoteBooks, books_for_quote
    from app.store import store

    _business_central(client, monkeypatch)
    _synced_item(client, code="CNMG 120408-MP", external_id="ITEM-900")
    with client.Maker() as s:
        s.add(models.Customer(customer_id="c_bc", organization_id=ORG,
                              connector="dynamics365", connection_id="cx_bc",
                              external_id="cust-7", name="Contoso Ltd"))
        s.commit()
    q = client.post("/api/v1/quotes", json={"customer": "Contoso Ltd", "customer_id": "c_bc",
                                            "connection_id": "cx_bc"}, headers=owner).json()
    assert q["connectionId"] == "cx_bc", q

    reads = client.Maker()
    catalogue = SyncedCatalogue(reads, ORG, connection_id="cx_bc", connector="dynamics365",
                                label="Business Central")
    held = _line("L1", code="CNMG 120408-MP", price=None)
    held.inBooks, held.listPrice, held.itemId = None, None, None
    store._enrich_from_zoho(held, catalogue)
    # This master carries no cost, and a line without one waits for a signature.
    # Costed by a person here, so the send is what is under test.
    held.customCost, held.customCostRestricted = 300.0, True
    held.quoted, held.priceSource = 480.0, "USER"
    _seed_lines(client, q["id"], held)

    writer = _RegistryWriter()
    client.app.dependency_overrides[books_for_quote] = lambda: QuoteBooks(
        zoho=catalogue, contact_id="cust-7", system="dynamics365",
        connection_id="cx_bc", writer=writer)
    try:
        sent = client.post(f"/api/v1/quotes/{q['id']}/estimate", headers=owner).json()
        assert sent["ok"] is True, sent
        assert sent["documentNumber"] == "SQ-1001" and sent["system"] == "dynamics365"
        [lines] = writer.received
        assert lines == [{"code": "CNMG 120408-MP", "itemId": "ITEM-900",
                          "qty": 10, "rate": 480.0}]
        with client.Maker() as s:
            doc = quote_service_latest(s, q["id"])
            assert doc.external_system == "dynamics365" and doc.connection_id == "cx_bc"
            assert doc.external_document_id == "bc-1"

        # A line the master does not hold: enriched, it reads NOT IN BOOKS,
        # and the send carries it to the writer with no id, which refuses by
        # name. Nothing is written; the first document stands.
        absent = _line("L2", code="KCMT 090304 LF", price=None)
        absent.inBooks, absent.listPrice, absent.itemId = None, None, None
        store._enrich_from_zoho(absent, catalogue)
        absent.customCost, absent.customCostRestricted = 200.0, True
        absent.quoted, absent.priceSource = 300.0, "USER"
        assert absent.status()["label"] == "NOT IN BOOKS"
        _seed_lines(client, q["id"], absent)
        refused = client.post(f"/api/v1/quotes/{q['id']}/estimate", headers=owner).json()
        assert refused["ok"] is False, refused
        assert "KCMT 090304 LF" in refused["message"]
        assert refused["blockers"] == ["L2"]
        assert len(writer.received) == 1
    finally:
        client.app.dependency_overrides.pop(books_for_quote, None)
        reads.close()


def quote_service_latest(s, quote_id):
    from app.commercial import quote_service
    return quote_service.latest_document(s, ORG, quote_id=quote_id)


def test_a_customer_with_no_recorded_company_is_not_refused_here(client, owner):
    """Provenance not recorded is ``book_for_customer``'s question, at the send."""
    with client.Maker() as s:
        s.add(models.Customer(customer_id="c_old", organization_id=ORG,
                              external_id="3300000003", name="Old Imports"))
        s.commit()
    r = client.post("/api/v1/quotes",
                    json={"customer": "Old Imports", "customer_id": "c_old",
                          "connection_id": COMPANY}, headers=owner)
    assert r.status_code == 200, r.text


def test_a_quote_the_erp_marked_accepted_reads_won_on_the_list(client, owner):
    """The outcome of record, on the Drafts tab.

    The send moved the row to SENT, the customer accepted the document in the
    ERP, the sync read that back — and the list kept saying "Sent" because
    readiness only ever read the human table. It reads the one answer now:
    a person's decision first, the ERP's word where nobody here has said.
    """
    from datetime import date

    from app.commercial import quote_service
    from app.domain.enums import QuoteOutcomeStatus

    qid = _sent(client, owner, doc_id="est-won", connection_id=COMPANY)
    with client.Maker() as s:
        quote_service.set_outcome(s, ORG, quote_id=qid, status=QuoteOutcomeStatus.SENT,
                                  quote_document_ref="est-won",
                                  quote_document_connection_id=COMPANY)
        _erp_row(s, "est-won", connection_id=COMPANY, status="accepted",
                 outcome="WON", decided=date(2026, 9, 14))
        s.commit()
    assert _readiness(client, owner, qid) == "WON"

    # A person's own record beats the ERP's word, whatever it says.
    with client.Maker() as s:
        quote_service.set_outcome(s, ORG, quote_id=qid, status=QuoteOutcomeStatus.LOST,
                                  loss_reason=quote_service.QuoteLossReason.PRICE)
        s.commit()
    assert _readiness(client, owner, qid) == "LOST"


def test_marking_a_quote_as_sent_records_it_like_a_send_without_a_writer(client, owner):
    """A quote that went out by PDF, or into a book this platform only reads.

    The same gates, the same assessment, a MANUAL document row with the
    content and no number, and the outcome moved to SENT — so readiness, the
    duplicate check and the delete guard all see a sent quote without having
    to know how it went out.
    """
    from app.commercial import quote_service

    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    _seed_lines(client, q["id"], _line("L1"))
    r = client.post(f"/api/v1/quotes/{q['id']}/mark-sent", headers=owner).json()
    assert r["ok"] is True, r
    assert r["documentNumber"] is None and r["revision"] == 1
    assert "Marked as sent" in r["message"]

    with client.Maker() as s:
        doc = quote_service.latest_document(s, ORG, quote_id=q["id"])
        outcome = quote_service.get_outcome(s, ORG, q["id"])
        decisions = s.query(models.QuoteDecision).filter_by(quote_id=q["id"]).count()
    assert doc.channel == "MANUAL" and doc.write_state == "WRITTEN"
    assert doc.external_document_number == "" and doc.external_document_id is None
    assert doc.reference == q["reference"] and doc.thresholds_version
    assert outcome.status == "SENT"
    assert decisions == 1, "the manual path records the assessment the send does"
    assert _readiness(client, owner, q["id"]) == "SENT"

    # Unchanged content: already marked, nothing recorded twice.
    again = client.post(f"/api/v1/quotes/{q['id']}/mark-sent", headers=owner).json()
    assert again["alreadyExisted"] is True
    assert "marked as sent" in again["message"].lower()
    view = client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()
    assert view["estimate"]["channel"] == "MANUAL"
    assert view["estimate"]["number"] == "" and view["estimate"]["current"] is True
    row = next(r for r in client.get("/api/v1/quotes", headers=owner).json()["quotes"]
               if r["id"] == q["id"])
    assert row["sent"]["channel"] == "MANUAL" and row["sent"]["number"] == ""

    # Sent is sent: it stays on record.
    assert client.delete(f"/api/v1/quotes/{q['id']}", headers=owner).status_code == 409

    # A manual mark covers a manual press, not the ERP send: the books hold
    # nothing for it, so Send writes the document — as the next revision.
    sent = client.post(f"/api/v1/quotes/{q['id']}/estimate", headers=owner).json()
    assert sent["ok"] is True and sent["alreadyExisted"] is False, sent
    assert sent["revision"] == 2 and sent["documentNumber"]
    assert sent["superseded"] is None, "a manual row has no number to void"
    view = client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()
    assert view["estimate"]["channel"] == "ERP" and view["estimate"]["revision"] == 2


def test_a_quote_cannot_be_marked_as_sent_over_an_unverified_send(client, owner):
    """A confirmed row written over an open question would erase the
    reference to look for, and the retry the next press performs with it."""
    from app.commercial import quote_service
    from app.domain.enums import QuoteDocumentWriteState
    from app.store import store

    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    _seed_lines(client, q["id"], _line("L1"))
    with client.Maker() as s:
        draft = quote_workspace.load(s, ORG, q["id"])
        quote_service.record_document(
            s, ORG, quote_id=q["id"], external_system="zoho", number="",
            document_id=None, line_count=1, reference=q["reference"],
            fingerprint=store.priced_fingerprint(draft),
            write_state=QuoteDocumentWriteState.UNVERIFIED)
        s.commit()
    r = client.post(f"/api/v1/quotes/{q['id']}/mark-sent", headers=owner).json()
    assert r["ok"] is False
    assert q["reference"] in r["message"] and "unverified" in r["message"].lower()
    assert _readiness(client, owner, q["id"]) == "UNVERIFIED_SEND"
    with client.Maker() as s:
        assert s.query(models.QuoteDocument).filter_by(quote_id=q["id"]).count() == 1


def test_marking_as_sent_runs_the_same_gates_as_the_send(client, owner):
    """A quote the ERP send would refuse is one nobody can mark as sent."""
    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    _seed_lines(client, q["id"], _line("L1", price=None))
    r = client.post(f"/api/v1/quotes/{q['id']}/mark-sent", headers=owner).json()
    assert r["ok"] is False and r["blockers"] == ["L1"]
    assert "no rate" in r["message"]
    with client.Maker() as s:
        assert s.query(models.QuoteDocument).filter_by(quote_id=q["id"]).count() == 0


def test_a_decided_quote_cannot_be_removed_even_without_a_document(client, owner):
    """A loss recorded straight from draft has no document and is still a
    fact an analysis has counted."""
    from app.commercial import quote_service
    from app.domain.enums import QuoteOutcomeStatus

    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    _seed_lines(client, q["id"], _line("L1"))
    with client.Maker() as s:
        quote_service.set_outcome(s, ORG, quote_id=q["id"], status=QuoteOutcomeStatus.LOST,
                                  loss_reason=quote_service.QuoteLossReason.NO_DECISION)
        s.commit()
    r = client.delete(f"/api/v1/quotes/{q['id']}", headers=owner)
    assert r.status_code == 409, r.text
    assert "recorded as lost" in r.json()["detail"]
    assert _readiness(client, owner, q["id"]) == "LOST"


def test_the_view_says_whether_send_can_do_anything(client, owner, monkeypatch):
    """A quote raised from a book this platform reads but cannot write to
    shows "Mark as sent" instead of a Send that will refuse — decided on the
    draft, in words, not at the button after fourteen lines of work."""
    from app.config import settings

    # Mock mode: the stand-in writes, as it always has.
    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    view = client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()
    assert view["canSendToErp"] is True and view["sendBlock"] is None

    # Live mode, on a company whose connector has no writer here.
    with client.Maker() as s:
        s.add(models.ZohoConnection(connection_id="cx_p21", organization_id=ORG,
                                    connector="prophet21", label="Prophet 21 branch",
                                    zoho_organization_id="p21-1"))
        s.commit()
    p21 = client.post("/api/v1/quotes", json={"customer": "Pitti",
                                              "connection_id": "cx_p21"},
                      headers=owner).json()
    monkeypatch.setattr(settings, "ZOHO_QUOTE_SERVICE", "live")
    view = client.get(f"/api/v1/quotes/{p21['id']}", headers=owner).json()
    assert view["canSendToErp"] is False
    assert view["sendBlock"] and "mark it as sent" in view["sendBlock"]

    # And a customer that matches no row: unplaceable, said on the draft in
    # the sentence the send would otherwise answer with at the button.
    nobody = client.post("/api/v1/quotes", json={"customer": "Nobody At All Ltd",
                                                 "connection_id": COMPANY},
                         headers=owner).json()
    view = client.get(f"/api/v1/quotes/{nobody['id']}", headers=owner).json()
    assert view["canSendToErp"] is False
    assert "does not match any customer" in view["sendBlock"]


def test_production_without_live_quoting_invents_nothing(client, owner, monkeypatch):
    """The default adapter is a stand-in for development, and it was what a
    deployment got by *not* deciding: prices, stock and costs hashed from the
    item code on a real quote, and "estimate created" for a document nobody
    wrote. In production the same silence means no books."""
    from app.config import settings

    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    _seed_lines(client, q["id"], _line("L1", price=None))
    url = f"/api/v1/quotes/{q['id']}"

    monkeypatch.setattr(settings, "APP_ENV", "production")
    r = client.post(f"{url}/lines/L1/supply", json={"code": "2001175", "manual": True},
                    headers=owner)
    assert r.status_code == 200, r.text
    line = next(ln for ln in client.get(url, headers=owner).json()["lines"]
                if ln["id"] == "L1")
    assert line["status"]["label"] == "BOOKS OFFLINE"
    assert [line[k] for k in ("quoted", "avail", "inBooks")] == [None] * 3
    assert line["economics"]["cost"] is None and line["economics"]["list_price"] is None

    client.post(f"{url}/lines/L1/price", json={"price": 900}, headers=owner)
    view = client.get(url, headers=owner).json()
    assert view["booksLive"] is False and "not connected" in view["booksOff"]
    assert view["canSendToErp"] is False and view["sendBlock"] == view["booksOff"]

    # Signed, so what refuses the send is the missing book and nothing else.
    monkeypatch.setattr(quote_workspace, "submission_block", lambda *a, **k: None)
    sent = client.post(f"{url}/estimate", json={}, headers=owner).json()
    assert sent["ok"] is False and sent["documentNumber"] is None
    assert sent["message"] == view["booksOff"]
    assert client.get(url, headers=owner).json()["estimate"] is None
    # What the sentence tells them to do instead has to work.
    marked = client.post(f"{url}/mark-sent", headers=owner).json()
    assert marked["ok"] is True, marked


def test_a_cost_the_stand_in_invented_stops_counting_where_there_is_none(monkeypatch):
    from app.config import settings

    ln = _line("L1")
    ln.cost, ln.costSource = 100.0, "DEMO"
    assert quote_workspace.line_input(ln).item_master_cost == 100
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert quote_workspace.line_input(ln).item_master_cost is None
    ln.costSource = "BOOKS"
    assert quote_workspace.line_input(ln).item_master_cost == 100


def test_the_public_demo_is_not_told_how_the_installation_is_configured(
        client, owner, monkeypatch):
    from app.config import settings

    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "PUBLIC_DEMO_ORG_ID", ORG)
    view = client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()
    assert view["booksOff"] is None and view["sendBlock"] is None


def test_a_sent_quote_cannot_be_removed(client, owner):
    from app.commercial import quote_service

    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    _seed_lines(client, q["id"], _line("L1"))
    with client.Maker() as s:
        quote_service.record_document(
            s, ORG, quote_id=q["id"], external_system="zoho", number="EST-1",
            line_count=1, fingerprint="whatever")
        s.commit()
    r = client.delete(f"/api/v1/quotes/{q['id']}", headers=owner)
    assert r.status_code == 409
    assert "sent" in r.json()["detail"].lower()


# ── readiness ────────────────────────────────────────────────────────────────
def _readiness(client, hdr, quote_id: str) -> str:
    rows = client.get("/api/v1/quotes", headers=hdr).json()["quotes"]
    return next(r for r in rows if r["id"] == quote_id)["readiness"]


def test_readiness_follows_the_send_gates_own_order(client, owner):
    from app.commercial import quote_service
    from app.store import store

    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    assert _readiness(client, owner, q["id"]) == "EMPTY"

    # An unpriced line is attention before it is anything else.
    _seed_lines(client, q["id"], _line("L1", price=None))
    assert _readiness(client, owner, q["id"]) == "NEEDS_ATTENTION"

    # Priced, but nobody has said whose quote it is.
    with client.Maker() as s:
        draft = quote_workspace.load(s, ORG, q["id"])
        draft.lines[0].quoted, draft.lines[0].priceSource = 500.0, "USER"
        quote_workspace.save(s, draft, None)
        s.commit()
    assert _readiness(client, owner, q["id"]) == "NO_CUSTOMER"

    # Named through the workspace rather than the endpoint: the endpoint
    # re-resolves the lines against the catalogue (its own test above), and
    # this test is about the order of the gates, on a line it controls.
    with client.Maker() as s:
        draft = quote_workspace.load(s, ORG, q["id"])
        draft.customer = "Pitti"
        quote_workspace.save(s, draft, None)
        s.commit()
    assert _readiness(client, owner, q["id"]) == "READY"

    # The same line with no cost on record: nobody can say what it makes.
    def _cost(value):
        with client.Maker() as s:
            draft = quote_workspace.load(s, ORG, q["id"])
            draft.lines[0].cost = value
            quote_workspace.save(s, draft, None)
            s.commit()
    _cost(None)
    assert _readiness(client, owner, q["id"]) == "NEEDS_APPROVAL"
    _cost(300.0)

    # Sent, for exactly this content.
    with client.Maker() as s:
        draft = quote_workspace.load(s, ORG, q["id"])
        quote_service.record_document(
            s, ORG, quote_id=q["id"], external_system="zoho", number="EST-1",
            line_count=1, fingerprint=store.priced_fingerprint(draft))
        s.commit()
    assert _readiness(client, owner, q["id"]) == "SENT"

    # Re-priced since: the document no longer covers it.
    client.post(f"/api/v1/quotes/{q['id']}/lines/L1/price", json={"price": 480},
                headers=owner)
    assert _readiness(client, owner, q["id"]) == "READY"


def test_an_unverified_send_is_what_the_desk_is_waiting_on(client, owner):
    """A send whose reply was lost outranks SENT and is not NEEDS_ATTENTION.

    NEEDS_ATTENTION means a line is unresolved; this means the books may hold
    a document nobody has confirmed. Mixing them would put the one that needs
    a person to look in the books into the pile it would be lost in. The
    list's ``sent`` block keeps showing the last document the source *did*
    confirm, because that is the only one with a number.
    """
    from app.commercial import quote_service
    from app.domain.enums import QuoteDocumentWriteState
    from app.store import store

    qid = _sent(client, owner, doc_id="est-1", connection_id=COMPANY)
    assert _readiness(client, owner, qid) == "SENT"

    # Re-priced, sent again, and the reply to that second send was lost.
    client.post(f"/api/v1/quotes/{qid}/lines/L1/price", json={"price": 480},
                headers=owner)
    with client.Maker() as s:
        draft = quote_workspace.load(s, ORG, qid)
        quote_service.record_document(
            s, ORG, quote_id=qid, external_system="zoho", connection_id=COMPANY,
            number="", document_id=None, line_count=1, revision=2,
            reference="QB-x-r2", fingerprint=store.priced_fingerprint(draft),
            write_state=QuoteDocumentWriteState.UNVERIFIED)
        s.commit()
    rows = client.get("/api/v1/quotes", headers=owner).json()["quotes"]
    row = next(r for r in rows if r["id"] == qid)
    assert row["readiness"] == "UNVERIFIED_SEND"
    assert row["sent"]["number"] == "EST-est-1", "the confirmed document, not the lost one"
    assert row["sent"]["current"] is False


def test_readiness_reports_the_approval_the_gate_is_waiting_on(client, owner):
    """A line the screen shows below the floor needs approval, and the list
    says so — then says it is waiting once a request has been raised."""
    from app.domain.enums import ApprovalKind, ApprovalStatus

    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    ln = _line("L1", price=310.0)
    ln.cost = 300.0   # 3% margin: below any floor the policy ships with
    _seed_lines(client, q["id"], ln)
    assert _readiness(client, owner, q["id"]) == "NEEDS_APPROVAL"

    with client.Maker() as s:
        s.add(models.ApprovalRequest(
            organization_id=ORG, kind=ApprovalKind.QUOTE_LINE_PRICE.value,
            status=ApprovalStatus.PENDING.value, subject_id=q["id"],
            subject_line_id="L1", requested_by_user_id="usr_owner",
            required_authority="MANAGER",
            subject={"product_ref": ln.supplyCode, "qty": ln.reqQty,
                     "quoted_unit_price": 310.0, "unit_cost": 300.0}))
        s.commit()
    assert _readiness(client, owner, q["id"]) == "AWAITING_APPROVAL"

    # A request about the price before this one is not an answer on its way.
    client.post(f"/api/v1/quotes/{q['id']}/lines/L1/price", json={"price": 305},
                headers=owner)
    assert _readiness(client, owner, q["id"]) == "NEEDS_APPROVAL"


def test_readiness_is_ready_when_the_policy_does_not_require_approval(client, owner):
    from app import approvals

    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    ln = _line("L1", price=310.0)
    ln.cost = 300.0
    _seed_lines(client, q["id"], ln)
    with client.Maker() as s:
        approvals.get_policy(s, ORG).require_approval_for_quotes = False
        s.commit()
    assert _readiness(client, owner, q["id"]) == "READY"


# ── ownership ────────────────────────────────────────────────────────────────
MANAGER = "m.rao@pie.example"


@pytest.fixture()
def manager(client):
    return _hdr(client, MANAGER)


def _second_salesperson(client) -> dict:
    """Another salesperson in the same organization, signed in."""
    from app import memberships
    from app.domain.enums import Role
    from app.passwords import hash_password

    s = client.Maker()
    s.add(models.User(user_id="usr_iyer", organization_id=ORG,
                      email="k.iyer@pie.example", name="K. Iyer",
                      role="SALESPERSON", password_hash=hash_password(SEED_PASSWORD),
                      active=True, must_change_password=False))
    s.flush()
    memberships.add_member(s, organization_id=ORG, user_id="usr_iyer",
                           role=Role.SALESPERSON)
    s.commit()
    s.close()
    return _hdr(client, "k.iyer@pie.example")


def test_whoever_starts_a_quote_owns_it(client, sales):
    q = client.post("/api/v1/quotes", json={}, headers=sales).json()
    assert q["owner"]["id"] == "usr_sales"
    assert q["owner"]["name"]
    assert q["canEdit"] is True
    row = client.get("/api/v1/quotes", headers=sales).json()["quotes"][0]
    assert row["ownerId"] == "usr_sales" and row["owner"] and row["canEdit"] is True


def test_a_colleague_may_read_but_not_change_somebody_elses_quote(client, sales):
    other = _second_salesperson(client)
    q = client.post("/api/v1/quotes", json={}, headers=sales).json()
    _seed_lines(client, q["id"], _line("L1"))

    got = client.get(f"/api/v1/quotes/{q['id']}", headers=other)
    assert got.status_code == 200
    assert got.json()["canEdit"] is False
    assert client.get("/api/v1/quotes", headers=other).json()["quotes"][0]["canEdit"] is False

    refusals = [
        client.post(f"/api/v1/quotes/{q['id']}/lines/L1/price", json={"price": 1},
                    headers=other),
        client.post(f"/api/v1/quotes/{q['id']}/intake", json={"text": "2001174, 1"},
                    headers=other),
        client.put(f"/api/v1/quotes/{q['id']}/customer", json={"customer": "X"},
                   headers=other),
        client.put(f"/api/v1/quotes/{q['id']}/fields", json={"fields": {}},
                   headers=other),
        client.delete(f"/api/v1/quotes/{q['id']}/lines/L1", headers=other),
        client.post(f"/api/v1/quotes/{q['id']}/discount",
                    json={"lineIds": ["L1"], "percent": 5}, headers=other),
        client.post(f"/api/v1/quotes/{q['id']}/estimate", headers=other),
        client.delete(f"/api/v1/quotes/{q['id']}", headers=other),
    ]
    for r in refusals:
        assert r.status_code == 403, (r.request.url, r.status_code, r.text)
        assert "belongs to" in r.json()["detail"]
    # And nothing moved.
    assert client.get(f"/api/v1/quotes/{q['id']}", headers=sales).json()["lines"][0]["quoted"] == 500.0


def test_a_manager_may_change_any_quote_while_the_policy_allows(client, sales, manager):
    from app import approvals

    q = client.post("/api/v1/quotes", json={}, headers=sales).json()
    _seed_lines(client, q["id"], _line("L1"))
    r = client.post(f"/api/v1/quotes/{q['id']}/lines/L1/price", json={"price": 450},
                    headers=manager)
    assert r.status_code == 200 and r.json()["canEdit"] is True

    with client.Maker() as s:
        approvals.get_policy(s, ORG).managers_may_edit_any_quote = False
        s.commit()
    r = client.post(f"/api/v1/quotes/{q['id']}/lines/L1/price", json={"price": 440},
                    headers=manager)
    assert r.status_code == 403
    assert "or a manager" not in r.json()["detail"]
    assert client.get(f"/api/v1/quotes/{q['id']}", headers=manager).json()["canEdit"] is False


def test_the_owner_can_hand_the_quote_over(client, sales):
    other = _second_salesperson(client)
    q = client.post("/api/v1/quotes", json={}, headers=sales).json()
    members = client.get("/api/v1/quotes/assignees", headers=sales).json()["members"]
    new_owner = next(m for m in members if m["name"] == "K. Iyer")

    r = client.put(f"/api/v1/quotes/{q['id']}/owner", json={"user_id": new_owner["id"]},
                   headers=sales)
    assert r.status_code == 200, r.text
    assert r.json()["owner"]["id"] == new_owner["id"]
    assert "K. Iyer" in r.json()["note"]
    # The roles have swapped exactly.
    assert client.get(f"/api/v1/quotes/{q['id']}", headers=sales).json()["canEdit"] is False
    assert client.get(f"/api/v1/quotes/{q['id']}", headers=other).json()["canEdit"] is True
    # A stranger to the organization cannot be given it.
    r = client.put(f"/api/v1/quotes/{q['id']}/owner", json={"user_id": "nobody"},
                   headers=other)
    assert r.status_code == 400


# ── fields ───────────────────────────────────────────────────────────────────
def test_an_organization_starts_with_the_builtin_fields_none_required(client, owner):
    r = client.get("/api/v1/quotes/field-definitions", headers=owner).json()["fields"]
    assert [f["key"] for f in r] == ["customer_reference", "valid_until", "payment_terms",
                                     "delivery_terms", "notes"]
    assert all(f["builtin"] and not f["required"] for f in r)


def test_an_owner_makes_fields_mandatory_and_adds_custom_ones(client, owner, sales):
    admin = client.get("/api/v1/admin/quote-fields", headers=owner).json()
    assert admin["can_manage"] is True
    specs = admin["fields"]
    specs[0]["required"] = True                              # customer reference
    specs.append({"label": "Incoterm", "kind": "CHOICE", "required": True,
                  "choices": ["EXW", "FOB", "CIF"]})
    specs.append({"label": "Site contact", "kind": "TEXT"})
    r = client.put("/api/v1/admin/quote-fields", json={"fields": specs}, headers=owner)
    assert r.status_code == 200, r.text
    keys = [f["key"] for f in r.json()["fields"]]
    assert keys[-2:] == ["incoterm", "site_contact"]

    # A salesperson sees the same definitions and may not edit them.
    seen = client.get("/api/v1/quotes/field-definitions", headers=sales).json()["fields"]
    assert [f["key"] for f in seen] == keys
    assert client.put("/api/v1/admin/quote-fields", json={"fields": specs},
                      headers=sales).status_code == 403

    # The quote knows which mandatory details it is missing, and the send
    # refuses by name until they are answered.
    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=sales).json()
    assert q["missingFields"] == ["Customer reference", "Incoterm"]
    _seed_lines(client, q["id"], _line("L1"))
    assert _readiness(client, sales, q["id"]) == "MISSING_DETAILS"
    sent = client.post(f"/api/v1/quotes/{q['id']}/estimate", headers=sales).json()
    assert sent["ok"] is False and "Customer reference, Incoterm" in sent["message"]

    bad = client.put(f"/api/v1/quotes/{q['id']}/fields",
                     json={"fields": {"incoterm": "DDP"}}, headers=sales)
    assert bad.status_code == 400 and "Incoterm must be one of" in bad.json()["detail"]

    r = client.put(f"/api/v1/quotes/{q['id']}/fields",
                   json={"fields": {"customer_reference": "PO-778", "incoterm": "FOB",
                                    "valid_until": "2026-10-01", "unknown": "x"}},
                   headers=sales)
    assert r.status_code == 200, r.text
    assert r.json()["fields"] == {"customer_reference": "PO-778", "incoterm": "FOB",
                                  "valid_until": "2026-10-01"}
    assert r.json()["missingFields"] == []
    assert _readiness(client, sales, q["id"]) == "READY"


def test_a_removed_custom_field_keeps_its_value_on_old_drafts(client, owner):
    specs = client.get("/api/v1/admin/quote-fields", headers=owner).json()["fields"]
    specs.append({"label": "Site contact", "kind": "TEXT"})
    client.put("/api/v1/admin/quote-fields", json={"fields": specs}, headers=owner)
    q = client.post("/api/v1/quotes", json={}, headers=owner).json()
    client.put(f"/api/v1/quotes/{q['id']}/fields",
               json={"fields": {"site_contact": "Ravi"}}, headers=owner)

    r = client.put("/api/v1/admin/quote-fields", json={"fields": specs[:-1]}, headers=owner)
    assert [f["key"] for f in r.json()["fields"]] == [s["key"] for s in specs[:-1]]
    assert client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()["fields"] == {
        "site_contact": "Ravi"}


def test_a_field_definition_is_refused_with_the_reason(client, owner):
    specs = client.get("/api/v1/admin/quote-fields", headers=owner).json()["fields"]
    r = client.put("/api/v1/admin/quote-fields",
                   json={"fields": specs + [{"label": "Mode", "kind": "CHOICE"}]},
                   headers=owner)
    assert r.status_code == 400 and "at least one option" in r.json()["detail"]
    r = client.put("/api/v1/admin/quote-fields",
                   json={"fields": specs + [{"label": "", "kind": "TEXT"}]}, headers=owner)
    assert r.status_code == 400


# ── what the customer's document says besides the lines ──────────────────────
DETAILS = {"customer_reference": "RFQ-7781", "valid_until": "2027-01-31",
           "payment_terms": "30 days", "notes": "Prices exclude freight"}


class _Books:
    """A book that keeps what it was asked to write, and takes the details."""

    available = True
    carries_details = True

    def __init__(self) -> None:
        self.written: list[dict] = []
        self._mock = MockZoho()

    def get_item(self, code):
        return self._mock.get_item(code)

    def create_sales_quotes(self, customer, lines, **said):
        self.written.append(said)
        return self._mock.create_sales_quotes(
            customer, lines, customer_ref=said["customer_ref"], reference=said["reference"])


class _PlainBooks(_Books):
    """One whose writer has no such argument, as the other ERPs' have not."""

    carries_details = False

    def create_sales_quotes(self, customer, lines, *, customer_ref=None, reference=None):
        return super().create_sales_quotes(customer, lines, customer_ref=customer_ref,
                                           reference=reference)


@pytest.fixture()
def books(client):
    def bind(service):
        client.app.dependency_overrides[books_for_quote] = lambda: QuoteBooks(
            zoho=service, contact_id="3300000009")
        return service
    yield bind
    client.app.dependency_overrides.pop(books_for_quote, None)


def _priced(client, hdr, *lines: Line) -> dict:
    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=hdr).json()
    _seed_lines(client, q["id"], *(lines or (_line("L1"),)))
    return q


def _fill(client, hdr, quote_id: str, **values) -> None:
    r = client.put(f"/api/v1/quotes/{quote_id}/fields", json={"fields": values}, headers=hdr)
    assert r.status_code == 200, r.text


def _send(client, hdr, quote_id: str) -> dict:
    return client.post(f"/api/v1/quotes/{quote_id}/estimate", headers=hdr).json()


def test_the_details_filled_in_go_on_the_customers_document(client, owner, books):
    """They were asked for, marked required, and written nowhere but here."""
    held = books(_Books())
    q = _priced(client, owner)
    _fill(client, owner, q["id"], **DETAILS)
    sent = _send(client, owner, q["id"])
    assert sent["ok"] is True and sent["warning"] is None, sent
    said = held.written[-1]["details"]
    assert said.valid_until == "2027-01-31"
    assert said.note == ("Customer reference: RFQ-7781\nPayment terms: 30 days"
                         "\n\nPrices exclude freight")
    # Ours stays ours: it is how a repeated send is recognised.
    assert held.written[-1]["reference"] == q["reference"]


def test_a_field_the_organization_added_stays_here(client, owner, books):
    """Nothing says one is for the customer, and "Expected cost" would not be."""
    held = books(_Books())
    fields = client.get("/api/v1/admin/quote-fields", headers=owner).json()["fields"]
    r = client.put("/api/v1/admin/quote-fields", headers=owner, json={"fields": [
        *fields, {"label": "Expected cost", "kind": "NUMBER", "required": False}]})
    assert r.status_code == 200, r.text
    key = next(f["key"] for f in r.json()["fields"] if f["label"] == "Expected cost")
    q = _priced(client, owner)
    _fill(client, owner, q["id"], notes="Ex-works", **{key: 412})
    assert _send(client, owner, q["id"])["ok"] is True
    assert held.written[-1]["details"].note == "Ex-works"


def test_a_book_that_cannot_take_the_details_says_which(client, owner, books):
    held = books(_PlainBooks())
    q = _priced(client, owner)
    _fill(client, owner, q["id"], **DETAILS)
    sent = _send(client, owner, q["id"])
    assert sent["ok"] is True and "details" not in held.written[-1]
    assert sent["warning"].startswith(
        "Customer reference, Valid until, Payment terms, Notes to the customer "
        "could not be written")
    # Not a new document either, then: the one there says the same as it would.
    _fill(client, owner, q["id"], **{**DETAILS, "payment_terms": "60 days"})
    assert _send(client, owner, q["id"])["alreadyExisted"] is True


def test_a_changed_detail_is_a_change_to_what_was_sent(client, owner, books):
    books(_Books())
    q = _priced(client, owner)
    _fill(client, owner, q["id"], **DETAILS)
    first = _send(client, owner, q["id"])
    assert _send(client, owner, q["id"])["alreadyExisted"] is True
    _fill(client, owner, q["id"], **{**DETAILS, "valid_until": "2027-02-28"})
    view = client.get(f"/api/v1/quotes/{q['id']}", headers=owner).json()
    assert view["estimate"]["current"] is False
    again = _send(client, owner, q["id"])
    assert (again["revision"], again["superseded"]) == (2, first["documentNumber"])


def test_what_a_send_covered_fits_the_column_it_is_kept_in():
    """The lines were spelled out in it, and a fifth one overflowed the 128
    characters PostgreSQL holds the column to: the document was in the books and
    recording it failed."""
    width = models.QuoteDocument.__table__.c.fingerprint.type.length
    q = Quote(id="q", customer="Pitti", number="QB-0001",
              lines=[_line(f"L{i}", price=1234.5 + i) for i in range(200)])
    assert len(store.priced_fingerprint(q)) <= width


def test_a_send_recorded_the_old_way_still_covers_the_quote():
    """Written before details were part of it, so they cannot make it stale."""
    q = Quote(id="q", customer="Pitti", number="QB-0001", lines=[_line("L1")])
    was = "2001174:10:500.0"
    q.fields = dict(DETAILS)
    assert store.still_covers(was, q)
    q.lines[0].quoted = 501.0
    assert not store.still_covers(was, q)


# ── a won quote ──────────────────────────────────────────────────────────────
def _decide(client, quote_id: str, status: QuoteOutcomeStatus, **why) -> None:
    from app.commercial import quote_service
    with client.Maker() as s:
        quote_service.set_outcome(s, ORG, quote_id=quote_id, status=status,
                                  user_id=None, **why)
        s.commit()


def test_a_won_quote_is_closed(client, owner, sales):
    """It could be re-priced and sent again, which put a second document in the
    books under a win that went on naming the first."""
    q = _priced(client, sales)
    assert _send(client, sales, q["id"])["ok"] is True
    _decide(client, q["id"], QuoteOutcomeStatus.WON)

    at = f"/api/v1/quotes/{q['id']}"
    for hdr in (sales, owner):
        for refused in (
                client.post(f"{at}/lines/L1/price", json={"price": 400}, headers=hdr),
                client.delete(f"{at}/lines/L1", headers=hdr),
                client.put(f"{at}/fields", json={"fields": DETAILS}, headers=hdr),
                client.post(f"{at}/estimate", headers=hdr),
                client.post(f"{at}/mark-sent", headers=hdr)):
            assert refused.status_code == 409, refused.text
            assert f"{q['number']} was won" in refused.json()["detail"]
        view = client.get(at, headers=hdr).json()
        assert view["canEdit"] is False and q["number"] in view["closed"]
        listed = next(r for r in client.get("/api/v1/quotes", headers=hdr).json()["quotes"]
                      if r["id"] == q["id"])
        assert listed["canEdit"] is False

    # Who looks after the account is not part of what the customer accepted.
    handed = client.put(f"{at}/owner", json={"user_id": "usr_owner"}, headers=sales)
    assert handed.status_code == 200, handed.text


def test_a_lost_quote_can_still_be_worked(client, owner):
    q = _priced(client, owner)
    assert _send(client, owner, q["id"])["ok"] is True
    _decide(client, q["id"], QuoteOutcomeStatus.LOST,
            loss_reason=QuoteLossReason.PRICE)
    r = client.post(f"/api/v1/quotes/{q['id']}/lines/L1/price", json={"price": 450},
                    headers=owner)
    assert r.status_code == 200, r.text
    assert (r.json()["canEdit"], r.json()["closed"]) == (True, None)


# ── what only the API could ask for ──────────────────────────────────────────
def test_a_quote_with_nothing_on_it_is_not_sent(client, owner):
    q = client.post("/api/v1/quotes", json={"customer": "Pitti"}, headers=owner).json()
    for how in ("estimate", "mark-sent"):
        r = client.post(f"/api/v1/quotes/{q['id']}/{how}", headers=owner).json()
        assert r["ok"] is False and "at least one line" in r["message"], r
    with client.Maker() as s:
        assert s.query(models.QuoteDocument).filter_by(quote_id=q["id"]).count() == 0


@pytest.mark.parametrize("value", ["NaN", "Infinity", "1e999"])
def test_a_number_that_is_not_one_is_refused(client, owner, value):
    q = _priced(client, owner)
    at = f"/api/v1/quotes/{q['id']}"
    as_json = {**owner, "content-type": "application/json"}
    for url, body in ((f"{at}/lines/L1/price", '{"price": %s}'),
                      (f"{at}/lines/L1/quantity", '{"quantity": %s}'),
                      (f"{at}/lines/L1/cost", '{"cost": %s}'),
                      (f"{at}/discount", '{"lineIds": ["L1"], "percent": %s}')):
        r = client.post(url, content=body % value, headers=as_json)
        assert r.status_code == 400, (url, r.text)


def test_a_colleagues_unsaved_form_is_not_there_to_read(client, owner, sales):
    form = client.post("/api/v1/quotes/form", json={"customer": "Pitti"},
                       headers=sales).json()["id"]
    with client.Maker() as s:
        q = quote_workspace.load(s, ORG, form, user_id="usr_sales")
        q.lines.append(_line("L1"))
        quote_workspace.save(s, q, "usr_sales")
        s.commit()
    for read in ("", "/lines/L1/options", "/item-search?q=CNMG"):
        assert client.get(f"/api/v1/quotes/{form}{read}", headers=sales).status_code == 200
        assert client.get(f"/api/v1/quotes/{form}{read}", headers=owner).status_code == 404


def test_the_enquiry_follows_the_form_into_the_quote(client, owner):
    """Saving a form gives it a new id and drops the old, so what was read on it
    was filed under a quote nobody could open."""
    form = client.post("/api/v1/quotes/form", json={"customer": "Pitti"},
                       headers=owner).json()["id"]
    refs = [f"quote:{form}", f"quote:{form} doc:9", f"quote:{form}0", f"mail:{form}"]
    with client.Maker() as s:
        for ref in refs:
            enquiry.capture(s, ORG, raw_text="10 nos", channel="EMAIL", source_ref=ref)
        enquiry.capture(s, "org_rival", raw_text="10 nos", channel="EMAIL", source_ref=refs[0])
        s.commit()
    saved = client.post(f"/api/v1/quotes/form/{form}/save", headers=owner).json()["id"]
    assert saved != form
    with client.Maker() as s:
        held = {(r.organization_id, r.source_ref) for r in s.query(models.InboundLine)}
    assert held == {(ORG, f"quote:{saved}"), (ORG, f"quote:{saved} doc:9"),
                    (ORG, refs[2]), (ORG, refs[3]), ("org_rival", refs[0])}
