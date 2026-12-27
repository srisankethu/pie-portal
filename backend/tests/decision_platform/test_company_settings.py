"""Where a company is, and what sales tax its quotes fall back on.

One deployment holds companies of several countries. Before these were each
company's own, a dollar company had 18% GST in every quote total and had its
year end on Indian time. The other half of every assertion here is that an
Indian company, which never set anything, reads exactly what it read before.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

import dbsupport
from app import company, quote_workspace
from app.config import settings
from app.db import get_session
from app.domain import models
from app.ingestion import connections as conn
from app.routers import admin, connections as cr, platform_auth, quote
from app.seed import SEED_PASSWORD, ensure_org_and_users
from app.store import Line
from app.trust import audit

OWNER, MANAGER, SALES = (
    "s.menon@pie.example", "m.rao@pie.example", "r.nair@pie.example")
ORG = "org_pie"
GST = {"sales_tax_label": "GST", "sales_tax_rate": 0.18}


@pytest.fixture()
def client():
    maker = sessionmaker(bind=dbsupport.fresh_engine(), autoflush=False,
                         expire_on_commit=False, future=True)
    with maker() as s:
        ensure_org_and_users(s)
        s.add(models.ZohoConnection(connection_id="cx_company", organization_id=ORG,
                                    label="Books", zoho_organization_id="z1"))
        s.commit()
    api = FastAPI()
    for r in (platform_auth.router, admin.router, quote.router, cr.router):
        api.include_router(r)

    def _override():
        sess = maker()
        try:
            yield sess
            sess.commit()
        finally:
            sess.close()

    api.dependency_overrides[get_session] = _override
    c = TestClient(api)
    c.maker = maker
    return c


def _hdr(c, email=OWNER):
    r = c.post("/api/v1/auth/login", json={"email": email, "password": SEED_PASSWORD})
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _org(c, **facts):
    """Set columns on the organization, or read it back."""
    with c.maker() as s:
        org = s.get(models.Organization, ORG)
        for key, value in facts.items():
            setattr(org, key, value)
        s.commit()
        return org


def _american(c):
    _org(c, currency="USD", country=None, timezone=None)


def _totals(c):
    """A quote of one line at 1,000 that no books hold a tax rate for: the
    totals the builder shows, checked against the list of quotes."""
    h = _hdr(c)
    qid = c.post("/api/v1/quotes", json={}, headers=h).json()["id"]
    with c.maker() as s:
        q = quote_workspace.load(s, ORG, qid)
        q.lines.append(Line(
            id="l1", raw="x", reqCode="A1", reqDesc="d", reqQty=10, rel="EXACT",
            supplyCode="A1", candidates=[], outcome="OK", semantics="EXACT",
            inBooks=True, quoted=100.0))
        quote_workspace.save(s, q, None)
        s.commit()
    summary = c.get(f"/api/v1/quotes/{qid}", headers=h).json()["summary"]
    listed = c.get("/api/v1/quotes", headers=h).json()["quotes"][0]
    assert listed["total"] == summary["grand"]
    return summary


def _put(c, email=OWNER, **changes):
    details = {"timezone": None, "country": None, **GST, **changes}
    return c.put("/api/v1/admin/company", json=details, headers=_hdr(c, email))


# ── the tax on a quote ───────────────────────────────────────────────────────
def test_an_indian_company_that_set_nothing_is_still_taxed_at_gst(client):
    s = _totals(client)
    assert (s["tax"], s["taxLabel"], s["taxRate"], s["grand"]) == (180.0, "GST", 0.18, 1180.0)
    assert s["taxBasis"] == {"known": 0, "assumed": 1, "defaultRate": 0.18}


@pytest.mark.parametrize("facts", [
    {"currency": "INR", "country": None}, {"currency": "USD", "country": "IN"}])
def test_either_fact_is_enough_to_be_indian(client, facts):
    """Most organizations predate the country column, and an exporter's books may
    be in dollars."""
    _org(client, **facts)
    assert _totals(client)["taxRate"] == 0.18


def test_a_company_that_has_not_said_what_it_charges_is_not_taxed_as_india(client):
    _american(client)
    s = _totals(client)
    assert (s["tax"], s["grand"], s["taxRate"]) == (0.0, 1000.0, None)
    # And the total does not pass for a finished one.
    assert s["taxBasis"] == {"known": 0, "assumed": 1, "defaultRate": None}


def test_the_rate_whoever_runs_the_installation_set_still_reaches_everybody(
        client, monkeypatch):
    _american(client)
    monkeypatch.setattr(settings, "SALES_TAX_RATE", 0.05)
    monkeypatch.setattr(settings, "SALES_TAX_RATE_IS_SET", True)
    monkeypatch.setattr(settings, "SALES_TAX_LABEL", "VAT")
    s = _totals(client)
    assert (s["tax"], s["taxLabel"]) == (50.0, "VAT")


@pytest.mark.parametrize("rate,tax", [(0.0825, 82.5), (0, 0.0)])
def test_the_rate_an_owner_sets_is_the_one_used(client, rate, tax):
    _american(client)
    assert _put(client, sales_tax_label="Sales tax", sales_tax_rate=rate).status_code == 200
    s = _totals(client)
    assert (s["tax"], s["grand"]) == (tax, 1000.0 + tax)
    assert s["taxBasis"]["defaultRate"] == rate, "0 is an answer, not a blank"


def test_a_rate_the_books_hold_is_used_whatever_the_company_has_said(client):
    from app.store import Quote
    line = Line(id="l1", raw="x", reqCode="A", reqDesc="d", reqQty=1, rel="EXACT",
                supplyCode="A", candidates=[], outcome="OK", semantics="EXACT",
                quoted=1000.0, taxPercent=7.0)
    q = Quote(id="q", customer="C", number="Q", lines=[line],
              salesTax=company.SalesTax("Sales tax", None))
    s = q.to_dict(mgmt=False)["summary"]
    assert (s["tax"], s["taxRate"]) == (70.0, 0.07)
    # One line at a known rate and one at none do not share a rate to print.
    q.lines.append(Line(**{**line.to_state(), "id": "l2", "taxPercent": None}))
    s = q.to_dict(mgmt=False)["summary"]
    assert (s["tax"], s["taxRate"]) == (70.0, None)


# ── the settings themselves ──────────────────────────────────────────────────
def test_an_owner_sets_them_and_a_manager_reads_them(client):
    _american(client)
    r = client.get("/api/v1/admin/company", headers=_hdr(client, MANAGER)).json()
    assert r == {"company": {"currency": "USD", "timezone": None, "country": None,
                             "sales_tax_label": "Sales tax", "sales_tax_rate": None},
                 "timezone_in_use": "Asia/Kolkata", "can_manage": False}

    assert _put(client, MANAGER).status_code == 403
    assert _put(client, SALES).status_code == 403
    assert client.get("/api/v1/admin/company",
                      headers=_hdr(client, SALES)).status_code == 403

    r = _put(client, timezone="America/Chicago", country="us").json()
    assert (r["company"]["timezone"], r["company"]["country"],
            r["timezone_in_use"], r["can_manage"]) == (
        "America/Chicago", "US", "America/Chicago", True)
    me = client.get("/api/v1/auth/me", headers=_hdr(client, SALES)).json()
    assert me["timezone"] == "America/Chicago", "every screen reads the new one"


@pytest.mark.parametrize("wrong,names", [
    ({"timezone": "Central Standard Time"}, "America/Chicago"),
    ({"country": "India"}, "two-letter"),
    ({"sales_tax_rate": 18}, "0.05 for 5%"),
    ({"sales_tax_rate": -0.1}, "0.05 for 5%"),
    ({"sales_tax_label": "  "}, "Name the tax"),
])
def test_a_detail_that_cannot_be_kept_is_refused_and_nothing_moves(
        client, wrong, names):
    before = client.get("/api/v1/admin/company", headers=_hdr(client)).json()
    r = _put(client, **wrong)
    assert r.status_code == 400 and names in r.json()["detail"], r.text
    assert client.get("/api/v1/admin/company", headers=_hdr(client)).json() == before


def test_each_change_is_on_the_record_with_both_sides(client):
    _org(client, timezone=None, country="IN")
    _put(client, timezone="Asia/Kolkata", country="IN")
    _put(client, timezone="Asia/Kolkata", country="IN")
    with client.maker() as s:
        rows = s.scalars(select(models.AuditEntry).where(
            models.AuditEntry.action == audit.COMPANY_CHANGED)).all()
        assert [r.detail for r in rows] == [
            {"timezone": {"from": None, "to": "Asia/Kolkata"}}]
        # Setting a time zone chose no tax: the default stays the default.
        assert "sales_tax" not in s.get(models.Organization, ORG).config


# ── what a check on the books learns ─────────────────────────────────────────
class _Books:
    def __init__(self, **says):
        self.says = says

    def ping(self):
        return {"authenticated": True, "organization_found": True, **self.says}


def _check(c, monkeypatch, **says):
    """The check for a registered connector, against books that say this."""
    monkeypatch.setattr(conn, "build_erp_source", lambda *a, **k: _Books(**says))
    with c.maker() as s:
        row = s.get(models.ZohoConnection, "cx_company")
        answer = cr._check_erp(s, row)
        s.commit()
        return answer, row.base_currency


def test_an_erp_that_says_where_it_is_fills_in_what_nobody_has_set(client, monkeypatch):
    """Only the Zoho check used to. The same answers from any other system were
    returned to the screen and dropped."""
    _american(client)
    answer, currency = _check(client, monkeypatch, currency="usd",
                              time_zone="America/Chicago", country="United States")
    org = _org(client)
    assert (org.timezone, org.country, currency) == ("America/Chicago", "US", "USD")
    assert answer["detail"] == "Reached this company."

    _check(client, monkeypatch, time_zone="America/Denver", country="Germany")
    org = _org(client)
    assert (org.timezone, org.country) == ("America/Chicago", "US"), "never overwritten"


def test_a_zone_name_this_server_cannot_read_is_not_kept(client, monkeypatch):
    """Kept, it would read as set while every day was cut on Indian time."""
    _american(client)
    _check(client, monkeypatch, time_zone="Central Standard Time")
    assert _org(client).timezone is None


def test_books_in_another_currency_are_named_on_the_check(client, monkeypatch):
    answer, _ = _check(client, monkeypatch, currency="USD")
    assert "keeps its books in USD and this platform reports in INR" in answer["detail"]
    assert answer["ok"] is True
