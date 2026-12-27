"""Customer × Item API, persistence, backfill and role gating.

End to end through the real database and the real endpoints: source rows in,
derived metrics persisted, portfolio and drill-down out — and every conclusion
traceable to the transactions it was computed from.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import dbsupport
from app import clock
from app.commercial.compute import recompute
from app.db import get_session
from app.domain import models
from app.domain.enums import SignalType
from app.ingestion import jobs
from app.routers import accounts, commercial, insight, platform_auth
from app.seed import SEED_PASSWORD, ensure_org_and_users

ORG = "org_pie"          # the seeded default org the demo users belong to
AS_OF = date.today()


def _d(days_ago: int) -> date:
    return AS_OF - timedelta(days=days_ago)


def _seed_commercial_data(s) -> None:
    """One eroding relationship (c1/p1) plus three peers priced better."""
    for cid, name in (("c1", "Acme Engineering"), ("c2", "Beta Works"),
                      ("c3", "Gamma Tools"), ("c4", "Delta Precision")):
        s.add(models.Customer(customer_id=cid, organization_id=ORG, external_id=cid,
                              name=name))
    s.add(models.Product(product_id="p1", organization_id=ORG, external_id="ITEM-900",
                         name="CNMG 120408-MP insert", uom="pcs"))
    # cost 100 -> 124
    s.add(models.CostRecord(organization_id=ORG, external_ref="B1:1", product_id="p1",
                            date=_d(400), qty=Decimal("100"), unit_cost=Decimal("100"),
                            source_ref={"record_type": "bill", "record_id": "B1"}))
    s.add(models.CostRecord(organization_id=ORG, external_ref="B2:1", product_id="p1",
                            date=_d(120), qty=Decimal("100"), unit_cost=Decimal("124"),
                            source_ref={"record_type": "bill", "record_id": "B2"}))

    def sale(cust, days, qty, price, ref):
        q, p = Decimal(str(qty)), Decimal(str(price))
        s.add(models.SalesTxn(
            organization_id=ORG, external_ref=f"{ref}:1", customer_id=cust,
            product_id="p1", date=_d(days), qty=q, unit_price=p, line_revenue=q * p,
            rate=p, discount_percent=Decimal("0"),
            source_ref={"record_type": "invoice", "record_id": ref}))

    for i, days in enumerate([600, 500, 400, 300, 200]):
        sale("c1", days, 100, 135, f"INV-H{i}")          # historical ~25.9%
    for i, days in enumerate([80, 50, 20]):
        sale("c1", days, 100, 139, f"INV-R{i}")          # recent ~10.8%
    for i, days in enumerate([80, 40]):                  # peers priced better
        sale("c2", days, 50, 165, f"INV-C2{i}")
        sale("c3", days, 50, 170, f"INV-C3{i}")
        sale("c4", days, 50, 168, f"INV-C4{i}")
    s.flush()


@pytest.fixture()
def client():
    engine = dbsupport.fresh_engine()
    Maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)

    s = Maker()
    ensure_org_and_users(s)
    _seed_commercial_data(s)
    recompute(s, ORG, as_of=AS_OF)
    s.commit()
    s.close()

    app = FastAPI()
    app.include_router(platform_auth.router)
    app.include_router(commercial.router)
    app.include_router(insight.router)
    app.include_router(accounts.router)

    def _override():
        sess = Maker()
        try:
            yield sess
            sess.commit()
        finally:
            sess.close()

    app.dependency_overrides[get_session] = _override
    tc = TestClient(app)
    tc.Maker = Maker
    return tc


def _hdr(c, email):
    r = c.post("/api/v1/auth/login", json={"email": email, "password": SEED_PASSWORD})
    return {"Authorization": f"Bearer {r.json()['token']}"}


# ── persistence ─────────────────────────────────────────────────────────────
def test_recompute_persists_one_row_per_relationship(client):
    s = client.Maker()
    rows = s.query(models.CustomerItemMetric).all()
    assert len(rows) == 4, "c1..c4, one item each"
    subject = next(r for r in rows if r.customer_id == "c1")
    assert abs(subject.historical_margin - 0.2593) < 1e-3
    assert abs(subject.current_margin - 0.1079) < 1e-3
    assert subject.erosion_kind == "COST_DRIVEN"
    assert subject.peer_count == 3
    assert subject.thresholds_version.startswith("ci_")
    s.close()


def test_recompute_is_idempotent(client):
    s = client.Maker()
    before = s.query(models.CustomerItemMetric).count()
    recompute(s, ORG, as_of=AS_OF)
    s.commit()
    assert s.query(models.CustomerItemMetric).count() == before, "upserted, not duplicated"
    s.close()


def test_a_relationship_with_no_sales_left_leaves_the_table(client):
    """A voided invoice takes its sale lines with it. The pair is then not
    computed at all, and its row went on reporting the withdrawn revenue."""
    s = client.Maker()
    s.query(models.SalesTxn).filter_by(customer_id="c1").delete()
    s.commit()

    recompute(s, ORG, customer_ids={"c2"}, as_of=AS_OF)
    s.commit()
    held = {r.customer_id for r in s.query(models.CustomerItemMetric)}
    assert held == {"c1", "c2", "c3", "c4"}, "c1 was not in scope"

    recompute(s, ORG, customer_ids={"c1"}, as_of=AS_OF)
    s.commit()
    held = {r.customer_id for r in s.query(models.CustomerItemMetric)}
    assert held == {"c2", "c3", "c4"}
    s.close()


def test_a_corrected_bill_reaches_every_customer_who_buys_the_item(client):
    """A bill names a supplier and an item. The sync recomputed the customers it
    had new invoices for, so on a day somebody else was invoiced a corrected
    cost left this customer's margin where it was."""
    s = client.Maker()
    before = {r.customer_id: r.computed_at
              for r in s.query(models.CustomerItemMetric)}
    s.add(models.Customer(customer_id="c5", organization_id=ORG, external_id="c5",
                          name="Epsilon Dies"))
    run = models.SyncRun(organization_id=ORG, source="api", status="RUNNING",
                         started_at=jobs._now())
    s.add(run)
    s.commit()

    jobs.execute_analysis(s, run, ORG, customer_ids=["c5"], product_ids=["p1"])

    s.expire_all()
    for row in s.query(models.CustomerItemMetric):
        assert row.computed_at > before[row.customer_id], row.customer_id
    s.close()


def test_recompute_never_touches_source_transactions(client):
    s = client.Maker()
    before = (s.query(models.SalesTxn).count(), s.query(models.CostRecord).count())
    recompute(s, ORG, as_of=AS_OF)
    s.commit()
    assert (s.query(models.SalesTxn).count(), s.query(models.CostRecord).count()) == before
    s.close()


def test_recompute_emits_customer_item_signals(client):
    s = client.Maker()
    types = {sig.signal_type for sig in s.query(models.Signal).all()}
    assert SignalType.CI_MARGIN_EROSION.value in types
    assert SignalType.CI_COST_NOT_PASSED.value in types
    assert SignalType.CI_LOW_PEER_PRICING.value in types
    s.close()


def test_targeted_recompute_only_touches_the_named_customer(client):
    """The scaling property: recomputing one account must not rewrite the
    organization's every row."""
    s = client.Maker()
    others = {r.customer_id: r.computed_at
              for r in s.query(models.CustomerItemMetric).all() if r.customer_id != "c1"}
    recompute(s, ORG, customer_ids={"c1"}, as_of=AS_OF)
    s.commit()

    for r in s.query(models.CustomerItemMetric).all():
        if r.customer_id != "c1":
            assert r.computed_at == others[r.customer_id], "untouched"
    s.close()


# ── one window for the whole book ───────────────────────────────────────────
def _sell(s, customer: str, days_ago: int, *, ref: str, qty=10, price=100,
          product="p1") -> None:
    s.add(models.SalesTxn(
        organization_id=ORG, external_ref=f"{ref}:1", customer_id=customer,
        product_id=product, date=_d(days_ago), qty=Decimal(qty),
        unit_price=Decimal(price), line_revenue=Decimal(qty * price),
        source_ref={"record_type": "invoice", "record_id": ref}))


def _quiet_and_busy(s) -> None:
    """c5 bought p2 monthly until seven months ago. The book still trades."""
    s.add(models.Customer(customer_id="c5", organization_id=ORG, external_id="c5",
                          name="Quiet Gears"))
    s.add(models.Product(product_id="p2", organization_id=ORG, external_id="ITEM-2",
                         name="Drill 8.5", uom="pcs"))
    s.add(models.CostRecord(
        organization_id=ORG, external_ref="B9:1", product_id="p2", date=_d(900),
        qty=Decimal("1"), unit_cost=Decimal("75"), source_ref={}))
    for i, days in enumerate(range(690, 200, -30)):
        _sell(s, "c5", days, ref=f"INV-Q{i}", product="p2")
    s.flush()


def test_the_list_the_item_page_and_the_quote_use_one_window(client):
    """Each ended its twelve months at the newest sale it had loaded, so one
    quiet customer had three revenues and three "current" margins."""
    from app.commercial.quote_service import QuoteLineInput, assess_quote

    s = client.Maker()
    _quiet_and_busy(s)
    recompute(s, ORG)
    s.commit()
    owner = _hdr(client, "m.rao@pie.example")

    def listed():
        body = client.get("/api/v1/commercial/customers/c5/portfolio",
                          headers=owner).json()
        return body["all_items"][0]["revenue_12m"]

    page = client.get("/api/v1/commercial/customers/c5/items/p2",
                      headers=owner).json()
    assert page["as_of"] == _d(20).isoformat(), "the book's last sale, not theirs"
    assert listed() == page["headline"]["revenue_12m"]
    assert page["headline"]["current_margin"] is None, "nothing sold in the window"

    quoted = assess_quote(s, ORG, customer_ref="Quiet Gears", lines=[
        QuoteLineInput(line_id="1", product_ref="Drill 8.5", qty=Decimal(1),
                       proposed_price=Decimal(100))])
    assert quoted.lines[0].metrics.current_margin is None
    assert quoted.lines[0].as_of == date.today(), "cost is still the quote day's"

    before = listed()
    recompute(s, ORG, customer_ids={"c5"})
    s.commit()
    assert listed() == before, "recomputing one customer changes no window"
    s.close()


def test_an_invoice_dated_next_year_moves_nobody_s_window(client):
    s = client.Maker()
    recompute(s, ORG)
    s.commit()
    before = {r.customer_id: r.revenue_12m for r in s.query(models.CustomerItemMetric)}
    _sell(s, "c4", -365, ref="INV-FUTURE", qty=1, price=1)
    s.flush()
    recompute(s, ORG)
    s.commit()
    after = {r.customer_id: r.revenue_12m for r in s.query(models.CustomerItemMetric)}
    assert after == before
    timeline = client.get("/api/v1/insight/customers/c1/timeline",
                          headers=_hdr(client, "m.rao@pie.example")).json()
    assert timeline["as_of"] == _d(20).isoformat()
    s.close()


def test_a_sync_moves_the_window_of_a_customer_it_did_not_touch(client):
    """A customer who stops buying is never touched again, and their last good
    year stayed in the book's twelve-month margin for good."""
    from app.commercial.subject import decode
    from app.ingestion.jobs import execute_analysis

    s = client.Maker()
    s.add(models.Customer(customer_id="c6", organization_id=ORG, external_id="c6",
                          name="Gone Gears"))
    for i, days in enumerate((500, 450, 400)):
        _sell(s, "c6", days, ref=f"INV-G{i}", price=125)
    s.flush()
    recompute(s, ORG, as_of=_d(400))
    s.commit()

    def gone():
        return (s.query(models.CustomerItemMetric)
                .filter_by(customer_id="c6").one())

    assert gone().revenue_12m == Decimal("3750")
    already = {x.signal_id for x in s.query(models.Signal)}

    run = models.SyncRun(organization_id=ORG, status="RUNNING", source="fixture")
    s.add(run)
    s.commit()
    notes = execute_analysis(s, run, ORG, customer_ids=["c2"])
    s.commit()
    assert "analysis_failures" not in notes
    assert gone().revenue_12m == 0

    # Rebuilding everybody's row does not put everybody in the decision queue:
    # c1 is flagged, was not touched, and keeps the flag without a new finding.
    raised = {decode(x.subject_entity_id)[0] for x in s.query(models.Signal)
              if x.signal_id not in already and x.signal_type.startswith("CI_")}
    assert raised <= {"c2"}
    assert s.query(models.CustomerItemMetric).filter_by(customer_id="c1").one().signals
    s.close()


def test_a_relationship_whose_invoices_were_voided_leaves_the_book(client):
    s = client.Maker()
    s.query(models.SalesTxn).filter_by(customer_id="c2").delete()
    recompute(s, ORG)
    s.commit()
    left = {r.customer_id for r in s.query(models.CustomerItemMetric)}
    assert left == {"c1", "c3", "c4"}
    s.close()


def test_an_item_sold_before_its_first_bill_has_one_margin_everywhere(client):
    """Half the year's sales predate the first purchase bill. The item page said
    25% while the customer, the book and the product all said half of it."""
    s = client.Maker()
    s.query(models.SalesTxn).delete()
    s.query(models.CostRecord).delete()
    for i, days in enumerate((300, 250, 200, 150, 90, 20)):
        _sell(s, "c1", days, ref=f"INV-P{i}", qty=10, price=1000)
    s.add(models.CostRecord(
        organization_id=ORG, external_ref="B8:1", product_id="p1", date=_d(180),
        qty=Decimal("1"), unit_cost=Decimal("750"), source_ref={}))
    s.flush()
    recompute(s, ORG)
    s.commit()
    owner = _hdr(client, "m.rao@pie.example")

    portfolio = client.get("/api/v1/commercial/customers/c1/portfolio",
                           headers=owner).json()
    assert portfolio["summary"]["gross_margin_12m"] == 0.25
    fronts = client.get("/api/v1/insight/weather", headers=owner).json()["fronts"]
    assert next(f for f in fronts if f["key"] == "margin")["value"] == 0.25
    [point] = client.get("/api/v1/insight/landscape?subject=product",
                         headers=owner).json()["points"]
    assert point["y"] == 0.25
    s.close()


# ── portfolio ───────────────────────────────────────────────────────────────
def test_portfolio_answers_which_items_need_attention(client):
    body = client.get("/api/v1/commercial/customers/c1/portfolio",
                      headers=_hdr(client, "m.rao@pie.example")).json()

    assert body["customer"]["name"] == "Acme Engineering"
    summary = body["summary"]
    assert summary["active_items"] == 1
    assert summary["items_with_margin_erosion"] == 1
    assert summary["items_cost_not_passed"] == 1
    assert summary["items_below_peer_benchmark"] == 1
    assert summary["historical_margin_gap"] > 0

    flagged = body["items_requiring_attention"]
    assert len(flagged) == 1
    row = flagged[0]
    assert row["item_name"] == "CNMG 120408-MP insert"
    assert row["item_code"] == "ITEM-900"
    assert SignalType.CI_MARGIN_EROSION.value in row["signals"]


def test_portfolio_margin_is_profit_over_revenue_across_items(client):
    body = client.get("/api/v1/commercial/customers/c1/portfolio",
                      headers=_hdr(client, "m.rao@pie.example")).json()
    s = body["summary"]
    expected = s["gross_profit_12m"] / s["revenue_12m"]
    assert abs(s["gross_margin_12m"] - expected) < 1e-3


def test_portfolio_404s_for_an_unknown_customer(client):
    r = client.get("/api/v1/commercial/customers/nope/portfolio",
                   headers=_hdr(client, "m.rao@pie.example"))
    assert r.status_code == 404


# ── drill-down ──────────────────────────────────────────────────────────────
def test_drilldown_answers_all_six_questions(client):
    body = client.get("/api/v1/commercial/customers/c1/items/p1",
                      headers=_hdr(client, "m.rao@pie.example")).json()

    h = body["headline"]
    assert abs(h["current_margin"] - 0.1079) < 1e-3          # 1. deteriorating?
    assert abs(h["historical_margin"] - 0.2593) < 1e-3
    assert h["margin_change_pp"] < 0
    assert h["current_effective_cost"] and h["current_sell_price"]   # 2. cost vs price
    assert body["peers"]["peer_count"] == 3                          # 3. vs others
    assert h["historical_margin_gap"] > 0                            # 4. materiality
    assert body["volume_vs_margin"]                                  # 5. volume
    assert body["margin_periods"]["historical"] is not None


def test_drilldown_diagnosis_is_deterministic_prose_from_real_numbers(client):
    body = client.get("/api/v1/commercial/customers/c1/items/p1",
                      headers=_hdr(client, "m.rao@pie.example")).json()
    text = " ".join(body["diagnosis"])

    assert "25.9%" in text and "10.8%" in text, "the computed margins appear verbatim"
    assert "percentage points" in text
    assert "not recoverable profit" in text, "the gap must be framed as an estimate"
    assert "benchmark, not a target" in text, "peers are evidence, not a mandate"


def test_drilldown_peers_exclude_the_subject_and_flag_it_separately(client):
    body = client.get("/api/v1/commercial/customers/c1/items/p1",
                      headers=_hdr(client, "m.rao@pie.example")).json()
    peers = body["peers"]

    assert "c1" not in [p["customer_id"] for p in peers["rows"]]
    assert peers["subject"]["customer_id"] == "c1" and peers["subject"]["is_subject"]
    assert peers["is_reliable"] is True
    assert {p["name"] for p in peers["rows"]} == {"Beta Works", "Gamma Tools",
                                                  "Delta Precision"}


def test_drilldown_exposes_the_transactions_behind_every_conclusion(client):
    body = client.get("/api/v1/commercial/customers/c1/items/p1",
                      headers=_hdr(client, "m.rao@pie.example")).json()
    txns = body["transactions"]

    assert len(txns) == 8
    row = txns[0]
    for field in ("date", "invoice_id", "qty", "rate", "discount_percent",
                  "net_sell_price", "effective_cost", "gross_profit", "margin"):
        assert field in row, f"{field} must be inspectable"
    assert row["cost_source"], "the bill the cost came from is named"
    # revenue really is the sum of the lines the headline was computed from:
    # 5 x 100 x 135 historical + 3 x 100 x 139 recent
    assert abs(sum(t["revenue"] for t in txns) - 109_200) < 1.0


def test_drilldown_404s_for_an_item_this_customer_never_bought(client):
    s = client.Maker()
    s.add(models.Product(product_id="p2", organization_id=ORG, external_id="ITEM-901",
                         name="Unrelated"))
    s.commit()
    s.close()
    r = client.get("/api/v1/commercial/customers/c1/items/p2",
                   headers=_hdr(client, "m.rao@pie.example"))
    assert r.status_code == 404


# ── role gating ─────────────────────────────────────────────────────────────
def test_a_salesperson_cannot_reach_any_of_this(client):
    """Every response here is cost and margin throughout. There is no
    salesperson-safe projection of a margin analysis."""
    sales = _hdr(client, "r.nair@pie.example")
    assert client.get("/api/v1/commercial/customers/c1/portfolio",
                      headers=sales).status_code == 403
    assert client.get("/api/v1/commercial/customers/c1/items/p1",
                      headers=sales).status_code == 403
    assert client.post("/api/v1/commercial/recompute", headers=sales).status_code == 403


def test_an_owner_can_recompute_from_already_synced_data(client):
    r = client.post("/api/v1/commercial/recompute",
                    headers=_hdr(client, "s.menon@pie.example"),
                    json={"customer_id": "c1"})
    assert r.status_code == 200
    body = r.json()
    assert body["relationships"] == 1
    assert body["relationships_with_cost"] == 1
    assert body["failures"] == []


# ── insufficient data ───────────────────────────────────────────────────────
def test_a_thin_relationship_reports_insufficiency_rather_than_a_conclusion(client):
    s = client.Maker()
    s.add(models.Customer(customer_id="c9", organization_id=ORG, external_id="c9",
                          name="One Order Ltd"))
    s.add(models.SalesTxn(organization_id=ORG, external_ref="INV-ONE:1", customer_id="c9",
                          product_id="p1", date=_d(20), qty=Decimal("1"),
                          unit_price=Decimal("139"), line_revenue=Decimal("139"),
                          source_ref={"record_type": "invoice", "record_id": "INV-ONE"}))
    s.flush()
    recompute(s, ORG, as_of=AS_OF)
    s.commit()
    s.close()

    body = client.get("/api/v1/commercial/customers/c9/items/p1",
                      headers=_hdr(client, "m.rao@pie.example")).json()
    assert body["data_quality"]["data_sufficiency"] == "INSUFFICIENT"
    assert "Not enough data" in body["diagnosis"][0]

    s = client.Maker()
    row = s.query(models.CustomerItemMetric).filter_by(customer_id="c9").one()
    assert row.signals == [], "no signal may be raised on one transaction"
    s.close()


# ── the health timeline: scoped first, then margin absent rather than hidden ─
def _assign_to_salesperson(client, customer_id: str) -> None:
    s = client.Maker()
    s.query(models.Customer).filter_by(customer_id=customer_id).one() \
        .assigned_user_id = "usr_sales"
    s.commit()
    s.close()


def test_a_salesperson_cannot_read_the_timeline_of_an_account_that_is_not_theirs(client):
    """The accounts list already narrows a salesperson to their own accounts.
    A per-customer route that skips the same check is a way around all of it,
    because the id is then the only thing in the way and ids travel."""
    unassigned = client.get("/api/v1/insight/customers/c2/timeline",
                            headers=_hdr(client, "r.nair@pie.example"))
    assert unassigned.status_code == 404
    # 404 rather than 403: a 403 would confirm c2 exists, which is most of what
    # an enumeration wants.
    assert "not found" in unassigned.text.lower()

    # The same account is readable by a manager, so this is scope and not a
    # missing customer.
    assert client.get("/api/v1/insight/customers/c2/timeline",
                      headers=_hdr(client, "m.rao@pie.example")).status_code == 200

    _assign_to_salesperson(client, "c2")
    assert client.get("/api/v1/insight/customers/c2/timeline",
                      headers=_hdr(client, "r.nair@pie.example")).status_code == 200


def test_every_manager_read_payload_says_which_policy_judged_it(client):
    """The adjacent gap to `CLAUDE.md`'s versioning rule.

    A computed *row* was never written without a `thresholds_version`; a computed
    *response* usually was. Of 26 manager-facing payloads a reviewer counted, 8
    carried a version and 18 did not — including `weather`, which bands margin
    against `th.margin_floor` and could not say which version of that floor it
    used, so a number on screen could not be traced to the policy behind it.

    `_envelope` takes the thresholds object now rather than a currency string,
    which is what makes the omission unavailable: there is no way to build an
    insight response without also stamping it.
    """
    hdr = _hdr(client, "m.rao@pie.example")
    paths = [
        "/api/v1/insight/weather",
        "/api/v1/insight/storyboard",
        "/api/v1/insight/lost-revenue",
        "/api/v1/insight/composition",
        "/api/v1/insight/cadence",
        "/api/v1/insight/journey",
        "/api/v1/insight/opportunities",
        "/api/v1/insight/landscape",
    ]
    for path in paths:
        r = client.get(path, headers=hdr)
        assert r.status_code == 200, (path, r.text)
        body = r.json()
        assert body.get("thresholds_version"), f"{path} does not say which policy judged it"
        assert body["thresholds_version"].startswith("ci_"), path


def test_the_two_commercial_payloads_stamp_the_version_that_judged_them(client):
    """Two shapes, and the difference is deliberate.

    The drill-down recomputes the pair live under the current policy, so the
    current version is the truthful stamp. The portfolio reads stored rows, so it
    reports the stamp those rows carry — claiming the current version for a row
    computed under an older one would be worse than saying nothing.
    """
    hdr = _hdr(client, "m.rao@pie.example")

    drill = client.get("/api/v1/commercial/customers/c1/items/p1", headers=hdr).json()
    assert drill["thresholds_version"].startswith("ci_")

    port = client.get("/api/v1/commercial/customers/c1/portfolio", headers=hdr).json()
    assert port["thresholds_version"].startswith("ci_")
    # One value, because a single recompute stamped every row the same.
    assert port["thresholds_versions"] is None


def test_the_item_picker_applies_the_same_scope_rule_as_the_timeline(client):
    """One rule, two answer shapes, and both unprobeable.

    The rule is `authz.can_view_customer`, which used to be written out inline in
    each of these two endpoints — and a scope rule with two copies is one that
    eventually disagrees with itself about a reassigned account.

    They answer differently on purpose and it is not an inconsistency to iron
    out: a picker feeding a dropdown returns an empty list, because a field that
    errors is a field that breaks, while a screen returns 404, because drawing
    itself empty would claim the account exists. What both must do is give the
    *same* answer for "not yours" as for "not real", which is what makes an id
    useless for enumeration.
    """
    sales = _hdr(client, "r.nair@pie.example")

    not_theirs = client.get("/api/v1/accounts/c2/items", headers=sales)
    never_existed = client.get("/api/v1/accounts/c_nope/items", headers=sales)
    assert not_theirs.status_code == 200 and not_theirs.json() == []
    assert never_existed.status_code == 200 and never_existed.json() == []
    assert not_theirs.json() == never_existed.json(), (
        "an account they cannot see must be indistinguishable from one that "
        "does not exist")

    # And the same two ids on the sibling: 404 both times, for the same reason.
    assert client.get("/api/v1/insight/customers/c2/timeline",
                      headers=sales).status_code == 404
    assert client.get("/api/v1/insight/customers/c_nope/timeline",
                      headers=sales).status_code == 404

    # Scope, not a missing customer: assigning c2 opens both.
    _assign_to_salesperson(client, "c2")
    assert client.get("/api/v1/accounts/c2/items", headers=sales).status_code == 200
    assert client.get("/api/v1/insight/customers/c2/timeline",
                      headers=sales).status_code == 200


def test_a_salesperson_s_timeline_has_no_margin_field_anywhere(client):
    """Absent, not masked. The rule is that there is nothing in the network tab
    to read — so this asserts on the raw bytes, not on the parsed value being
    None, because a null still tells a reader the field exists and is theirs to
    go looking for."""
    _assign_to_salesperson(client, "c1")
    r = client.get("/api/v1/insight/customers/c1/timeline",
                   headers=_hdr(client, "r.nair@pie.example"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["series"], "expected trading months for c1"
    for point in body["series"]:
        assert "margin" not in point
        assert "cost_coverage" not in point
    assert "margin" in r.text, "the refusal itself should be named in `unavailable`"
    assert any(u["series"] == "margin" for u in body["unavailable"])


def test_a_manager_s_timeline_carries_the_margin_and_its_coverage(client):
    r = client.get("/api/v1/insight/customers/c1/timeline",
                   headers=_hdr(client, "m.rao@pie.example"))
    assert r.status_code == 200, r.text
    series = r.json()["series"]
    traded = [p for p in series if p["revenue"] > 0]
    assert traded, "expected trading months for c1"
    assert all("margin" in p and "cost_coverage" in p for p in series)
    assert any(p["margin"] is not None for p in traded)


def test_the_timeline_names_what_it_cannot_show_for_every_role(client):
    """Payment behaviour is in the specification and is not in this platform.
    Both roles are told so, rather than one of them seeing three series where
    four were promised and being left to wonder."""
    _assign_to_salesperson(client, "c1")
    for email in ("r.nair@pie.example", "m.rao@pie.example"):
        body = client.get("/api/v1/insight/customers/c1/timeline",
                          headers=_hdr(client, email)).json()
        assert any(u["series"] == "payment_behaviour" for u in body["unavailable"])


# ── winning back the customers the home page says went quiet ────────────────
def test_model_it_values_the_quiet_customers_the_home_page_counted(client):
    """"Model it" named nobody and was refused, and a customer named by hand was
    worth no profit: it was read off the recent margin, which somebody who has
    stopped buying does not have."""
    s = client.Maker()
    s.add(models.Product(product_id="p-nocost", organization_id=ORG,
                         external_id="p-nocost", name="Never costed"))
    s.flush()
    for cid, product, price, days in (("quiet", "p1", 150, [320, 300, 250]),
                                      ("quiet-nocost", "p-nocost", 70, [260]),
                                      ("long-gone", "p1", 150, [500])):
        s.add(models.Customer(customer_id=cid, organization_id=ORG,
                              external_id=cid, name=cid))
        for ago in days:
            s.add(models.SalesTxn(
                organization_id=ORG, external_ref=f"{cid}{ago}:1", customer_id=cid,
                product_id=product, date=_d(ago), qty=Decimal(10),
                unit_price=Decimal(price), line_revenue=Decimal(price * 10),
                source_ref={"record_type": "invoice", "record_id": f"{cid}{ago}"}))
    s.flush()
    recompute(s, ORG, as_of=AS_OF)
    s.commit()
    s.close()
    hdr = _hdr(client, "m.rao@pie.example")

    beats = client.get("/api/v1/insight/storyboard", headers=hdr).json()["beats"]
    beat = next(b for b in beats if b["action"].get("simulate") == "CUSTOMER_RECOVERY")
    r = client.post("/api/v1/insight/simulate", headers=hdr,
                    json={"scenario": beat["action"]["simulate"], "recovery_share": 0.5})
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["customers_considered"] == beat["change"]["count"] == 3
    # Half of three orders at 1,500 against a cost of 1,000, and of 700 sold
    # with no cost on record, whose profit is unknown rather than nothing.
    assert body["recovered_revenue"] == 2600
    assert body["recovered_profit"] == 750
    assert body["uncosted_revenue"] == 350
    assert body["customers_without_recent_trade"] == 1
    alone = {c["customer_id"]: c["recovered_profit"] for c in body["customers"]}
    assert alone == {"quiet": 750, "quiet-nocost": None}


# ── the directory: active by default, and choosable from ────────────────────
def _mark_inactive(client, customer_id: str) -> None:
    s = client.Maker()
    s.get(models.Customer, customer_id).status = "INACTIVE"
    s.commit()
    s.close()


def test_the_directory_shows_active_accounts_by_default(client):
    """The pull reads inactive contacts because their history has to resolve.
    That is not a reason to put a dormant account in the list somebody scans
    before a call — so it is one click away, and never more than that."""
    _mark_inactive(client, "c2")
    hdr = _hdr(client, "m.rao@pie.example")

    default = client.get("/api/v1/accounts", headers=hdr).json()
    assert "c2" not in [a["customer_id"] for a in default]

    inactive = client.get("/api/v1/accounts?status=inactive", headers=hdr).json()
    assert [a["customer_id"] for a in inactive] == ["c2"]

    every = client.get("/api/v1/accounts?status=all", headers=hdr).json()
    assert "c2" in [a["customer_id"] for a in every]


def test_the_directory_carries_trade_so_it_can_be_chosen_from(client):
    """A list of names can only be searched. What somebody actually wants to
    know before calling is when this account last ordered and whether they are
    still worth the call."""
    body = client.get("/api/v1/accounts", headers=_hdr(client, "m.rao@pie.example")).json()
    c1 = next(a for a in body if a["customer_id"] == "c1")
    assert c1["last_order"], "c1 has invoices in the fixture"
    assert c1["orders_12m"] >= 1
    assert c1["revenue_12m"] > 0


def test_orders_are_invoices_and_a_post_dated_one_is_not_in_the_last_year(client):
    """Three invoices of eight lines are three orders. A fourth dated two years
    out is neither one of them nor the last time this account ordered."""
    s = client.Maker()
    s.add(models.Customer(customer_id="c-lines", organization_id=ORG,
                          external_id="c-lines", name="Eight lines each"))
    today = clock.today()
    for n, day in enumerate([today - timedelta(days=60), today - timedelta(days=30),
                             today, today + timedelta(days=730)]):
        for line in range(8):
            s.add(models.SalesTxn(
                organization_id=ORG, customer_id="c-lines", product_id="p1",
                external_ref=f"zoho-inv{n}:{line}", date=day, qty=Decimal(1),
                unit_price=Decimal(100), line_revenue=Decimal(100),
                source_ref={"system": "zoho", "record_type": "invoice",
                            "record_id": f"zoho-inv{n}", "line_id": str(line)}))
    s.commit()
    s.close()

    body = client.get("/api/v1/accounts", headers=_hdr(client, "m.rao@pie.example")).json()
    row = next(a for a in body if a["customer_id"] == "c-lines")
    assert row["orders_12m"] == 3
    assert row["revenue_12m"] == 2400
    assert row["last_order"] == today.isoformat()


def test_an_account_that_has_never_ordered_says_so_rather_than_showing_zero(client):
    """Never ordered and ordered-but-not-this-year are different facts, and a
    zero in a date column is neither of them."""
    s = client.Maker()
    s.add(models.Customer(customer_id="c-new", organization_id=ORG,
                          external_id="c-new", name="Freshly added"))
    s.commit()
    s.close()

    body = client.get("/api/v1/accounts", headers=_hdr(client, "m.rao@pie.example")).json()
    fresh = next(a for a in body if a["customer_id"] == "c-new")
    assert fresh["last_order"] is None
    assert fresh["orders_12m"] == 0


def test_the_directory_carries_no_cost_and_no_margin(client):
    """Revenue is operational — a salesperson sees it on every other screen.
    Cost and margin are not, and this endpoint is on a salesperson's path."""
    _assign_to_salesperson(client, "c1")
    body = client.get("/api/v1/accounts", headers=_hdr(client, "r.nair@pie.example")).json()
    for row in body:
        assert not [k for k in row if "cost" in k or "margin" in k or "profit" in k]


def test_a_discontinued_item_is_not_offered_by_default(client):
    """It is in the master now — the pull reads inactive items so their history
    resolves — but it should not be the item picked by accident on a live
    quote."""
    s = client.Maker()
    s.get(models.Product, "p1").active = False
    s.commit()
    s.close()
    hdr = _hdr(client, "m.rao@pie.example")

    assert client.get("/api/v1/accounts/c1/items", headers=hdr).json() == []
    offered = client.get("/api/v1/accounts/c1/items?status=all", headers=hdr).json()
    assert [i["product_id"] for i in offered] == ["p1"]
    assert offered[0]["active"] is False
    # Named, not numbered: the picker exists so nobody has to know an item id.
    assert offered[0]["name"] == "CNMG 120408-MP insert"
