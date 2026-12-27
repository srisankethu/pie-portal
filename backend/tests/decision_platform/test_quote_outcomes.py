"""Win rate, the loss mix, and where a losing price sat.

Two classes of test, and the second is the one that matters more.

The first is arithmetic: that quotes are counted per quote rather than per line,
that a quote spanning two principals lands in both rates, that an aggregate
margin is Σ gross profit ÷ Σ revenue rather than a mean of per-quote margins.

The second pins the **refusals**, because they are what a later change will
erode first: that a win rate over four quotes is absent rather than confident,
that a price comparison needs evidence on both sides of it, that a quote marked
lost without a reason is refused rather than filed under a null, and that a
salesperson's copy of this screen has no margin in it and no other
salesperson's accounts either.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import dbsupport
from app.commercial.insight import outcomes
from app.db import get_session
from app.domain import models
from app.domain.enums import LOSS_REASON_NOT_RECORDED, QuoteLossReason
from app.routers import insight, platform_auth, quote_intelligence
from app.seed import SEED_PASSWORD, ensure_org_and_users

ORG = "org_pie"
AS_OF = date(2026, 7, 1)

OWNER = "s.menon@pie.example"
MANAGER = "m.rao@pie.example"
SALES = "r.nair@pie.example"


def _quote(quote_id: str, *, won: bool, days_ago: int = 10,
           value: str = "1000", customer: str = "c1",
           reason: str = QuoteLossReason.PRICE.value,
           gross_profit: str | None = None,
           principals: tuple[str, ...] = ("v1",),
           product_lines: tuple[str, ...] = ("CUTTING_TOOLS",),
           lines: int = 1, ever_sent: bool = True) -> outcomes.DecidedQuote:
    # ``ever_sent`` defaults True: these tests are about win rates over books
    # that could have been won, which is the ordinary case. The slice that
    # could not be won is its own test, and says so.
    return outcomes.DecidedQuote(
        quote_id=quote_id, customer_id=customer, customer_label=customer.upper(),
        won=won, ever_sent=ever_sent, loss_reason="" if won else reason,
        decided_on=AS_OF - timedelta(days=days_ago),
        lines=lines, value=Decimal(value),
        gross_profit=Decimal(gross_profit) if gross_profit is not None else None,
        principals=principals, product_lines=product_lines)


def _won_and_lost(won: int, lost: int, **kw) -> list[outcomes.DecidedQuote]:
    return ([_quote(f"w{i}", won=True, **kw) for i in range(won)]
            + [_quote(f"l{i}", won=False, **kw) for i in range(lost)])


# ── the floor ───────────────────────────────────────────────────────────────
def test_a_win_rate_over_four_quotes_is_absent_rather_than_confident():
    """The refusal this feature is built around.

    Four quotes can only produce 0, 25, 50, 75 or 100 per cent, and every one of
    those reads as a finding. The count is still shown; the rate is not.
    """
    result = outcomes.build(_won_and_lost(1, 3), as_of=AS_OF, customer_names={},
                            principal_names={}, product_line_names={})
    assert result["decided"] == 4
    assert result["won"] == 1
    assert result["win_rate"] is None
    assert result["estimable"] is False
    assert result["min_decided_quotes"] == outcomes.MIN_DECIDED_QUOTES


def test_a_slice_that_clears_the_sample_floor_but_could_never_be_won_is_unknown():
    """Two floors, two different questions, and only one was being asked.

    ``MIN_DECIDED_QUOTES`` answers "is there enough evidence here". It cannot
    answer "could this evidence have come out the other way" — and a slice of
    ten quotes none of which ever reached SENT clears it comfortably and reports
    0%. The transition table reaches WON only through SENT, so that 0% is a
    measurement of a question the rows could not answer, and on screen it was
    indistinguishable from a customer we genuinely keep losing.
    """
    unsendable = [_quote(f"q{i}", won=False, ever_sent=False) for i in range(10)]
    (only,) = outcomes.by_facet(unsendable, lambda q: (q.customer_id,), {})

    assert only.decided == 10, "the losses are still counted"
    assert only.ever_sent == 0
    assert only.win_rate is None, (
        "a slice whose wins were unrecordable reported a hard 0.0 win rate")
    assert only.estimable is False


def test_a_slice_that_could_have_been_won_and_was_not_keeps_its_measured_zero():
    """The other half, which must not collapse into UNKNOWN with it.

    These quotes went out and came back lost. 0% is then a fact about this
    slice, and hiding it would be the same defect wearing the opposite costume.
    """
    sent_and_lost = [_quote(f"q{i}", won=False, ever_sent=True) for i in range(10)]
    (only,) = outcomes.by_facet(sent_and_lost, lambda q: (q.customer_id,), {})

    assert only.win_rate == 0.0
    assert only.estimable is True


def test_a_recorded_win_makes_a_slice_estimable_whatever_the_sent_stamps_say():
    """A win on record proves a win was recordable. Rows written before
    ``sent_at`` carried meaning have none, and reading the stamps alone would
    turn a slice that demonstrably won something into an UNKNOWN."""
    rows = ([_quote("w1", won=True, ever_sent=False)]
            + [_quote(f"l{i}", won=False, ever_sent=False) for i in range(9)])
    (only,) = outcomes.by_facet(rows, lambda q: (q.customer_id,), {})

    assert only.estimable is True
    assert only.win_rate == 0.1


def test_the_floor_is_applied_per_slice_not_only_to_the_book():
    """A book with a rate can still hold a customer who has no rate.

    The opposite — inheriting the book's rate into a two-quote customer — is how
    a screen ends up telling somebody a specific thing about an account the
    evidence says nothing about.
    """
    quotes = (_won_and_lost(6, 4, customer="big")
              + _won_and_lost(1, 1, customer="small"))
    result = outcomes.build(quotes, as_of=AS_OF, customer_names={},
                            principal_names={}, product_line_names={})
    by_key = {row["key"]: row for row in result["customers"]}
    assert result["win_rate"] is not None
    assert by_key["big"]["win_rate"] == 0.6
    assert by_key["small"]["win_rate"] is None
    assert by_key["small"]["decided"] == 2


# ── counted per quote ───────────────────────────────────────────────────────
def test_a_forty_line_tender_is_one_loss_not_forty():
    """A customer declines a quote, not a line. Counting lines would let one
    large RFQ outvote a quarter of trading."""
    quotes = _won_and_lost(4, 0) + [_quote("big", won=False, lines=40)]
    result = outcomes.build(quotes, as_of=AS_OF, customer_names={},
                            principal_names={}, product_line_names={})
    assert result["decided"] == 5
    assert result["lost"] == 1


def test_a_quote_spanning_two_principals_counts_in_both_rates():
    """And the slice counts therefore sum to more than the total, deliberately.

    The alternative is attributing the whole quote to whichever principal is on
    line one, which is wrong in a way nobody would notice.
    """
    quotes = _won_and_lost(5, 3, principals=("kennametal", "yg1"))
    result = outcomes.build(quotes, as_of=AS_OF, customer_names={},
                            principal_names={"kennametal": "Kennametal",
                                             "yg1": "YG1"},
                            product_line_names={})
    rows = {row["key"]: row for row in result["principals"]}
    assert rows["kennametal"]["decided"] == 8
    assert rows["yg1"]["decided"] == 8
    assert rows["kennametal"]["label"] == "Kennametal"
    assert sum(r["decided"] for r in result["principals"]) > result["decided"]


def test_the_month_a_quote_lands_in_is_the_month_it_was_decided():
    """Not the month it was sent. A quote sent in March and answered in May says
    nothing about March, and indexing it there moves a loss into a month whose
    numbers have already been read."""
    quotes = [_quote("q1", won=False, days_ago=1),      # June/July 2026
              _quote("q2", won=True, days_ago=95)]      # ~March 2026
    result = outcomes.build(quotes, as_of=AS_OF, customer_names={},
                            principal_names={}, product_line_names={}, months=6)
    with_activity = [m for m in result["months"] if m["decided"]]
    assert len(with_activity) == 2
    assert sum(m["decided"] for m in result["months"]) == 2


# ── the loss mix ────────────────────────────────────────────────────────────
def test_the_loss_mix_separates_a_pricing_problem_from_a_stock_one():
    """The owner's actual question, and the reason the vocabulary exists."""
    quotes = [_quote("l1", won=False, reason="PRICE", value="100"),
              _quote("l2", won=False, reason="PRICE", value="100"),
              _quote("l3", won=False, reason="DELIVERY", value="900"),
              _quote("w1", won=True)]
    rows = {r["reason"]: r for r in outcomes.reason_mix(quotes)}
    assert rows["PRICE"]["count"] == 2
    assert rows["PRICE"]["owner"] == "PRICING"
    assert rows["DELIVERY"]["owner"] == "SUPPLY"
    # Value as well as count: two small price losses and one large delivery one
    # are not the same book, and a count alone says they are.
    assert rows["DELIVERY"]["value"] > rows["PRICE"]["value"]


def test_losses_recorded_before_the_vocabulary_are_named_not_dropped():
    """They are in the win rate; their silence should be visible beside it."""
    quotes = [_quote("l1", won=False, reason=LOSS_REASON_NOT_RECORDED)]
    rows = {r["reason"]: r for r in outcomes.reason_mix(quotes)}
    assert rows[LOSS_REASON_NOT_RECORDED]["label"] == "Not recorded"
    assert rows[LOSS_REASON_NOT_RECORDED]["owner"] == "UNKNOWN"


def test_every_reason_in_the_vocabulary_has_prose_and_an_owner():
    """A code with no meaning attached renders as a shouty enum on the screen."""
    for reason in QuoteLossReason:
        entry = outcomes.REASONS[reason.value]
        assert entry["label"] and entry["meaning"]
        assert entry["owner"] in outcomes.OWNERS


# ── the price question ──────────────────────────────────────────────────────
def _line(product: str, price: str, *, won: bool, band: str = "1-10",
          paid: str | None = None) -> outcomes.PricedLine:
    return outcomes.PricedLine(
        quote_id=f"q{price}{won}", product_id=product, product_label=product,
        quantity_band=band, unit_price=Decimal(price), won=won,
        customer_id="c1",
        customer_paid=Decimal(paid) if paid is not None else None)


def test_the_gap_is_the_losing_price_against_the_winning_one():
    """"We lose at 8% above where we win" — the sentence this exists to produce."""
    lines = ([_line("p1", "100", won=True) for _ in range(3)]
             + [_line("p1", "108", won=False) for _ in range(3)])
    [comparison] = outcomes.comparisons(lines)
    assert comparison.won_median == Decimal("100")
    assert comparison.lost_median == Decimal("108")
    assert comparison.gap_pct == pytest.approx(0.08)


def test_a_product_quoted_on_only_one_side_is_not_compared():
    """Three wins and no losses says nothing about why anything was lost."""
    lines = ([_line("p1", "100", won=True) for _ in range(6)]
             + [_line("p1", "108", won=False) for _ in range(2)])
    assert outcomes.comparisons(lines) == []


def test_quantity_bands_are_not_pooled():
    """The same insert at 10 pieces and at 1,000 is two prices for good reasons.

    The mix here is deliberately lopsided — the small-quantity band lost more
    often than it won, the bulk band the reverse — so pooling the two would
    report a large gap manufactured entirely out of which band each side is
    weighted towards. Within each band the price is identical on both sides, so
    the only honest answer is "no gap".
    """
    lines = ([_line("p1", "200", won=True, band="1-10")] * 3
             + [_line("p1", "200", won=False, band="1-10")] * 9
             + [_line("p1", "100", won=True, band="100+")] * 9
             + [_line("p1", "100", won=False, band="100+")] * 3)
    compared = outcomes.comparisons(lines)
    assert len(compared) == 2
    for comparison in compared:
        assert comparison.gap_pct == pytest.approx(0.0)


def test_one_mistyped_price_does_not_redefine_what_an_item_wins_at():
    """A median, not a mean — the extra zero is a story about one line."""
    lines = ([_line("p1", "100", won=True), _line("p1", "100", won=True),
              _line("p1", "1000", won=True)]
             + [_line("p1", "110", won=False) for _ in range(3)])
    [comparison] = outcomes.comparisons(lines)
    assert comparison.won_median == Decimal("100")


def test_the_comparison_against_what_this_customer_paid_needs_evidence_too():
    two = [_line("p1", "110", won=False, paid="100") for _ in range(2)]
    assert outcomes.versus_own_history(two) is None
    three = two + [_line("p1", "110", won=False, paid="100")]
    assert outcomes.versus_own_history(three)["median_gap_pct"] == pytest.approx(0.1)


# ── margin, aggregated the one legal way ────────────────────────────────────
def test_aggregate_margin_is_total_profit_over_total_revenue():
    """Never the mean of per-quote margins: a one-line screwdriver quote would
    otherwise weigh the same as a forty-line tender."""
    quotes = [_quote("q1", won=True, value="100", gross_profit="50"),   # 50%
              _quote("q2", won=True, value="900", gross_profit="90")]   # 10%
    # Σ140 ÷ Σ1000 = 14%. The mean of the two would be 30%.
    assert outcomes.margin_of(quotes) == pytest.approx(0.14)


def test_a_partially_costed_quote_is_excluded_from_the_margin_comparison():
    """Otherwise the comparison measures cost coverage rather than margin."""
    quotes = [_quote("q1", won=True, value="100", gross_profit="20"),
              _quote("q2", won=True, value="900", gross_profit=None)]
    assert outcomes.margin_of(quotes) == pytest.approx(0.2)
    result = outcomes.pricing(quotes, [], as_of=AS_OF)
    assert result["costed_quotes"] == 1
    assert result["decided_quotes"] == 2


def test_the_margin_gap_is_percentage_points():
    quotes = [_quote("w", won=True, value="100", gross_profit="25"),
              _quote("l", won=False, value="100", gross_profit="18")]
    result = outcomes.pricing(quotes, [], as_of=AS_OF)
    assert result["won_margin"] == pytest.approx(0.25)
    assert result["lost_margin"] == pytest.approx(0.18)
    assert result["margin_gap_pp"] == pytest.approx(-0.07)


# ── through the real endpoints ──────────────────────────────────────────────
def _seed(s) -> None:
    """Two customers, two makers, and enough decided quotes to clear the floor.

    ``c1`` is assigned to the demo salesperson and ``c2`` is not, which is what
    the scoping test turns on.
    """
    s.add(models.Customer(customer_id="c1", organization_id=ORG, external_id="c1",
                          name="Acme Engineering", assigned_user_id="usr_sales"))
    s.add(models.Customer(customer_id="c2", organization_id=ORG, external_id="c2",
                          name="Beta Works", assigned_user_id="usr_manager"))
    for pid, maker in (("p1", "KENNAMETAL INDIA LIMITED"), ("p2", "YG1")):
        s.add(models.Product(product_id=pid, organization_id=ORG,
                             external_id=f"ITEM-{pid}", name=f"Item {pid}",
                             uom="pcs", manufacturer=maker))
    s.flush()


def _decide(s, quote_id: str, *, customer: str, won: bool, product: str = "p1",
            price: str = "100", cost: str = "70", qty: str = "10",
            reason: str = QuoteLossReason.PRICE.value, days_ago: int = 5) -> None:
    """One decided quote with one priced snapshot behind it."""
    decided = datetime.now(timezone.utc) - timedelta(days=days_ago)
    unit, unit_cost, quantity = Decimal(price), Decimal(cost), Decimal(qty)
    s.add(models.QuoteDecision(
        organization_id=ORG, quote_id=quote_id, quote_line_id="L1",
        customer_id=customer, product_id=product, quantity=quantity,
        quantity_band="1-10", quoted_unit_price=unit, unit_cost=unit_cost,
        line_revenue=unit * quantity, cogs=unit_cost * quantity,
        gross_profit=(unit - unit_cost) * quantity,
        margin=float((unit - unit_cost) / unit), as_of=AS_OF,
        thresholds_version="v1"))
    s.add(models.QuoteOutcome(
        organization_id=ORG, quote_id=quote_id, customer_id=customer,
        customer_ref=customer, status="WON" if won else "LOST",
        loss_reason=None if won else reason,
        decided_at=decided, sent_at=decided - timedelta(days=1)))


@pytest.fixture()
def client():
    engine = dbsupport.fresh_engine()
    Maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False,
                         future=True)

    s = Maker()
    ensure_org_and_users(s)
    _seed(s)
    # Six won at 100, four lost at 112 — over the floor, and a gap wide enough
    # that the comparison has something to find.
    for i in range(6):
        _decide(s, f"w{i}", customer="c1", won=True, price="100")
    for i in range(4):
        _decide(s, f"l{i}", customer="c1", won=False, price="112")
    # One decided quote on an account the salesperson does not hold.
    _decide(s, "other", customer="c2", won=False, price="120",
            reason=QuoteLossReason.DELIVERY.value)
    s.commit()
    s.close()

    app = FastAPI()
    app.include_router(platform_auth.router)
    app.include_router(insight.router)
    app.include_router(quote_intelligence.router)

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


def _sent_and_read_back(s, quote_id: str, *, customer: str, erp_outcome: str,
                        human: str = "SENT", price: str = "100",
                        decided_days_ago: int = 3) -> None:
    """A platform quote that was sent, and whose document the ERP has since
    decided: a snapshot, the human row the send opened, the document row the
    send wrote, and the ERP's own row for that document as a sync read it back.
    ``human`` is what a person recorded — SENT means nobody has said."""
    from app.commercial import quote_service
    from app.domain.enums import QuoteLossReason as Reason
    from app.domain.enums import QuoteOutcomeStatus as Status

    unit, quantity = Decimal(price), Decimal("10")
    s.add(models.QuoteDecision(
        organization_id=ORG, quote_id=quote_id, quote_line_id="L1",
        customer_id=customer, product_id="p1", quantity=quantity,
        quantity_band="1-10", quoted_unit_price=unit, unit_cost=Decimal("70"),
        line_revenue=unit * quantity, cogs=Decimal("700"),
        gross_profit=(unit - Decimal("70")) * quantity,
        margin=float((unit - Decimal("70")) / unit), as_of=AS_OF,
        thresholds_version="v1"))
    quote_service.record_document(
        s, ORG, quote_id=quote_id, external_system="zoho", number=f"EST-{quote_id}",
        document_id=f"est-{quote_id}", line_count=1, fingerprint=f"f-{quote_id}")
    quote_service.set_outcome(s, ORG, quote_id=quote_id, status=Status.SENT,
                              quote_document_ref=f"est-{quote_id}",
                              customer_ref=customer, customer_id=customer)
    if human == "LOST":
        quote_service.set_outcome(s, ORG, quote_id=quote_id, status=Status.LOST,
                                  loss_reason=Reason.PRICE, lost_to="Sandvik")
    decided = (datetime.now(timezone.utc) - timedelta(days=decided_days_ago)).date()
    s.add(models.QuoteDoc(
        organization_id=ORG, connector="zoho", connection_id="cx1",
        external_ref=f"est-{quote_id}", number=f"EST-{quote_id}",
        customer_id=customer, customer_ref="Acme Engineering",
        date=decided - timedelta(days=7),
        source_status="accepted" if erp_outcome == "WON" else "declined",
        outcome=erp_outcome, decided_on=decided, total=Decimal("1000")))


@pytest.fixture()
def client_with_erp_decisions(client):
    """The base book plus two quotes the ERP decided: ``e1`` where nobody here
    has said (the ERP's word stands, source ERP) and ``e2`` where a person
    recorded a loss the ERP contradicts (the person wins)."""
    with client.Maker() as s:
        _sent_and_read_back(s, "e1", customer="c1", erp_outcome="WON")
        _sent_and_read_back(s, "e2", customer="c1", erp_outcome="WON", human="LOST")
        s.commit()
    return client


def test_a_quote_the_erp_decided_counts_with_its_source_and_no_reason(
        client_with_erp_decisions):
    """G06/G08: one outcome of record. ``e1`` is a win the customer accepted
    in the ERP and nobody here recorded — it used to sit in "awaiting" here
    while the ERP tab counted it won. ``e2`` is a loss a person recorded,
    and the ERP's contradicting word changes nothing."""
    client = client_with_erp_decisions
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, OWNER)).json()
    # 6 won + 4 lost + 1 lost (c2) in the base fixture, then e1 won, e2 lost.
    assert (body["decided"], body["won"], body["lost"]) == (13, 7, 6)
    assert body["erp_decided_quotes"] == 1
    assert body["unpriced_quotes"] == 0
    awaiting = {row["quote_id"] for row in body["awaiting"]}
    assert "e1" not in awaiting and "e2" not in awaiting
    # e2's loss keeps the reason the person gave; e1 needed none.
    reasons = {r["reason"]: r for r in body["reasons"]}
    assert reasons["PRICE"]["count"] == 5


def test_a_quote_goes_by_the_number_people_know_it_by(client_with_erp_decisions):
    """Both lists named a quote made here by its internal id, which is in no
    document anybody holds. The books' number first, then the workspace's."""
    client = client_with_erp_decisions
    with client.Maker() as s:
        for number, quote_id, status in ((1, "q-won", "WON"), (2, "q-open", "SENT")):
            s.add(models.QuoteDraft(
                quote_id=quote_id, organization_id=ORG, sequence=number,
                number=f"QB-000{number}", reference=f"QB-000{number}-x",
                customer_id="c1", customer_name="Acme Engineering"))
            _decide(s, quote_id, customer="c1", won=True)
            s.flush()
            row = s.query(models.QuoteOutcome).filter_by(quote_id=quote_id).one()
            row.status = status
        s.commit()
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, OWNER)).json()
    shown = {q["quote_id"]: q["reference"] for q in body["quotes"] + body["awaiting"]}
    assert (shown["e1"], shown["q-won"], shown["q-open"]) == (
        "EST-e1", "QB-0001", "QB-0002")


def _erp_raised_and_recorded(s, ref: str, *, customer: str, lost_to: str,
                             connection_id: str = "cx1",
                             number: str | None = None) -> None:
    """A quote the ERP raised, with lines, that a person then recorded a loss on.

    The shape that makes ``quote_outcomes.quote_id`` NULL: there is no platform
    quote at all, so the outcome row can only name the ERP document. This is the
    Unanswered worklist's own write path.
    """
    from app.commercial import quote_service
    from app.domain.enums import QuoteLossReason as Reason
    from app.domain.enums import QuoteOutcomeStatus as Status

    decided = (datetime.now(timezone.utc) - timedelta(days=2)).date()
    s.add(models.QuoteDoc(
        organization_id=ORG, connector="zoho", connection_id=connection_id,
        external_ref=ref, number=(number or f"EST-{ref}"), customer_id=customer,
        customer_ref="Acme Engineering", date=decided - timedelta(days=5),
        source_status="sent", outcome="UNRECORDED", total=Decimal("500")))
    s.add(models.ErpQuoteLine(
        erp_quote_line_id=f"{ref}:1", organization_id=ORG, connector="zoho",
        connection_id=connection_id, external_ref=f"{ref}:1", quote_ref=ref,
        line_number=1, item_code="CNMG", description="CNMG 120408",
        qty=Decimal("5"), rate=Decimal("80"), amount=Decimal("400")))
    s.flush()
    quote_service.set_outcome(
        s, ORG, quote_document_ref=ref, status=Status.LOST,
        loss_reason=Reason.PRICE, lost_to=lost_to,
        customer_ref=customer, customer_id=customer,
        quote_document_connection_id=connection_id)


def test_every_decided_quote_row_carries_an_id_the_grid_can_tell_apart(
        client_with_erp_decisions):
    """The evidence grid keys its rows on one field, so that field must be
    unique and never null — including for the quotes this phase newly lets in.

    ``quote_outcomes.quote_id`` is NULL for a quote the ERP raised itself, and
    the row shipped it as the grid's ``getRowId``. One such quote looked fine;
    two arrived carrying the same ``null``, and a grid cannot tell two rows
    with one id apart — it drops or merges them, so the evidence behind a win
    rate silently disagreed with the rate above it.

    Asserted as a set-size equality rather than a null check, because that is
    the property the grid actually needs: as many distinct ids as there are
    rows.
    """
    client = client_with_erp_decisions
    # TWO of them, which is the whole point: one null id looks like a working
    # row, and only the second one collides with it.
    with client.Maker() as s:
        _erp_raised_and_recorded(s, "erp-a", customer="c1", lost_to="Sandvik")
        _erp_raised_and_recorded(s, "erp-b", customer="c1", lost_to="Iscar")
        s.commit()

    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, OWNER)).json()
    rows = body["quotes"]
    assert rows, "the fixture decides quotes, so this must not be vacuous"
    ids = [r["row_id"] for r in rows]
    assert all(ids), "a blank row id is the defect this field exists to end"
    assert len(set(ids)) == len(rows), sorted(ids)
    # ``reference`` is the readable half and is NOT required to be unique: an
    # ERP quote number is a per-company sequence. Keying the grid on it was the
    # first fix for this defect and reintroduced it one level up, which is why
    # the two are separate fields.
    assert all(r["reference"] for r in rows)
    # And the ERP-raised ones are in there, identified by the ERP's own
    # document rather than by a platform quote they never had.
    erp = [r for r in rows if r["quote_id"] is None]
    assert len(erp) == 2, "the two ERP-raised losses must both be listed"
    assert {r["reference"] for r in erp} == {"EST-erp-a", "EST-erp-b"}
    # And the company qualifies the id, so two books issuing one number stay
    # two rows. This is the case ``reference`` alone could not survive.
    assert {r["row_id"] for r in erp} == {"cx1:erp-a", "cx1:erp-b"}


def test_two_books_issuing_one_quote_number_stay_two_rows(
        client_with_erp_decisions):
    """The collision the readable field cannot survive, and the reason there
    are two fields.

    An ERP quote number is a per-company sequence, so two connected books both
    print ``EST-1041``. Keyed on that string the grid sees one row where there
    are two and silently drops a decided quote out of the evidence behind a win
    rate — the same defect a null ``quote_id`` caused, one level up, and it was
    introduced by the first fix for it.
    """
    client = client_with_erp_decisions
    with client.Maker() as s:
        _erp_raised_and_recorded(s, "same-1", customer="c1", lost_to="Sandvik",
                                 connection_id="cx1", number="EST-1041")
        _erp_raised_and_recorded(s, "same-2", customer="c1", lost_to="Iscar",
                                 connection_id="cx2", number="EST-1041")
        s.commit()

    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, OWNER)).json()
    clash = [r for r in body["quotes"] if r["reference"] == "EST-1041"]
    assert len(clash) == 2, "both books' quotes must be listed"
    assert len({r["row_id"] for r in clash}) == 2, [r["row_id"] for r in clash]


def test_the_three_readers_agree_on_one_fixture(client_with_erp_decisions):
    """Won & lost, the attribution evaluator and the diagnosis replay used to
    compute three answers from the human table alone. They read
    ``quote_service.decide`` now, and this is the test that ends "three win
    rates"."""
    from app.attribution import evaluator
    from app.commercial.quote_diagnosis import replay

    client = client_with_erp_decisions
    with client.Maker() as s:
        by_quote = replay._outcomes(s, ORG)
        window = evaluator._quote_outcomes(
            s, ORG, datetime.now(timezone.utc) - timedelta(days=30),
            datetime.now(timezone.utc) + timedelta(days=1))
    assert by_quote["e1"] == "WON" and by_quote["e2"] == "LOST"
    assert window["quotes_won"] == 7 and window["quotes_lost"] == 6
    assert window["quotes_decided"] == 13
    # e1 and e2 were both sent — the ERP's row is proof of that on its own.
    assert window["decided_quotes_ever_sent"] == 13


def test_an_erp_declined_quote_is_a_loss_with_no_reason_and_no_winner(client):
    """The other ERP decision. A decline the ERP recorded counts as a loss,
    source ERP, and its reason is NOT_RECORDED — named in the loss mix as an
    absence, never filed under a reason nobody gave, and with no winner."""
    from app.domain.enums import LOSS_REASON_NOT_RECORDED

    with client.Maker() as s:
        _sent_and_read_back(s, "e4", customer="c1", erp_outcome="LOST")
        s.commit()
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, OWNER)).json()
    assert (body["decided"], body["won"], body["lost"]) == (12, 6, 6)
    assert body["erp_decided_quotes"] == 1
    reasons = {r["reason"]: r for r in body["reasons"]}
    assert reasons[LOSS_REASON_NOT_RECORDED]["count"] == 1
    assert reasons["PRICE"]["count"] == 4
    assert all(row["reason"] != "" for row in body["reasons"])


def test_a_draft_row_beside_a_confirmed_document_reads_sent(client):
    """Rule 3: SENT when a person, a document or the ERP's row says it went
    out. A human row still reading DRAFT beside a written document is the
    send's bookkeeping having failed after the write; the document is the
    fact, and the outcome of record says so."""
    from app.commercial import quote_service
    from app.domain.enums import QuoteOutcomeStatus as Status

    with client.Maker() as s:
        row = models.QuoteOutcome(organization_id=ORG, quote_id="d1",
                                  customer_id="c1", customer_ref="c1",
                                  status=Status.DRAFT.value)
        s.add(row)
        assert quote_service.decide(row, None).status is Status.DRAFT
        quote_service.record_document(
            s, ORG, quote_id="d1", external_system="zoho", number="EST-d1",
            document_id="est-d1", line_count=1, fingerprint="f-d1")
        s.flush()
        rec = quote_service.outcomes_of_record(s, ORG, [row])["d1"]
    assert rec.status is Status.SENT and rec.ever_sent is True
    assert rec.decided is False and rec.source is None


def test_an_erp_raised_quote_a_person_marked_sent_follows_the_erp_too(client):
    """The other kind of row: no ``quote_id``, only the ERP's reference. It
    is joined to the ERP through that reference, valued from the ERP's own
    priced lines (pre-tax, the grain a snapshot's revenue is), and counted
    here as it is on the ERP tab — one answer, not one per reader."""
    from datetime import date as _date

    from app.attribution import evaluator
    from app.commercial import quote_service
    from app.domain.enums import QuoteOutcomeStatus as Status

    with client.Maker() as s:
        s.add(models.QuoteDoc(
            organization_id=ORG, connector="zoho", connection_id="cx1",
            external_ref="erp-9", number="EST-9", customer_id="c1",
            customer_ref="Acme Engineering", date=_date(2026, 6, 1),
            source_status="accepted", outcome="WON",
            decided_on=(datetime.now(timezone.utc) - timedelta(days=2)).date(),
            total=Decimal("1180")))
        s.add(models.ErpQuoteLine(
            organization_id=ORG, connector="zoho", connection_id="cx1",
            external_ref="erp-9:1", quote_ref="erp-9", line_number=0,
            product_id="p1", item_code="ITEM-p1", qty=Decimal("10"),
            rate=Decimal("100"), amount=Decimal("1000")))
        s.flush()
        quote_service.set_outcome(s, ORG, quote_document_ref="erp-9",
                                  status=Status.SENT, customer_ref="Acme Engineering",
                                  customer_id="c1")
        s.commit()

    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, OWNER)).json()
    assert (body["decided"], body["won"]) == (12, 7)
    assert body["erp_decided_quotes"] == 1
    assert body["unpriced_quotes"] == 0, "valued from the ERP's priced lines"
    with client.Maker() as s:
        window = evaluator._quote_outcomes(
            s, ORG, datetime.now(timezone.utc) - timedelta(days=30),
            datetime.now(timezone.utc) + timedelta(days=1))
    assert window["quotes_won"] == 7 and window["decided_quotes_ever_sent"] == 12


def _erp_only(s, ref: str, *, customer: str, outcome: str,
              amount: str = "1000", connection_id: str = "cx1") -> None:
    """A quote raised in the ERP and never touched here: no draft, no row a
    person wrote, one priced line."""
    decided = (datetime.now(timezone.utc) - timedelta(days=2)).date()
    s.add(models.QuoteDoc(
        organization_id=ORG, connector="zoho", connection_id=connection_id,
        external_ref=ref, number=f"EST-{ref}", customer_id=customer,
        customer_ref="Acme Engineering", date=decided - timedelta(days=5),
        source_status={"WON": "invoiced", "LOST": "declined"}.get(outcome, "sent"),
        outcome=outcome, decided_on=decided if outcome != "UNRECORDED" else None,
        total=Decimal("1180")))
    s.add(models.ErpQuoteLine(
        organization_id=ORG, connector="zoho", connection_id=connection_id,
        external_ref=f"{ref}:1", quote_ref=ref, line_number=1, item_code="X",
        qty=Decimal("10"), rate=Decimal(amount) / 10, amount=Decimal(amount)))


def test_quotes_won_in_the_books_are_in_the_win_rate_beside_the_losses(client):
    """Recording a loss used to lower the win rate and a win in the books never
    raised it, because only rows written here were read. The rate now covers
    both, on this screen, on the ERP tab and in the trial report."""
    from app.attribution import evaluator

    with client.Maker() as s:
        for i in range(20):
            _erp_only(s, f"won-{i}", customer="c1", outcome="WON")
        _erp_only(s, "gone", customer="c1", outcome="LOST")
        _erp_only(s, "silent", customer="c1", outcome="UNRECORDED")
        _erp_only(s, "theirs", customer="c2", outcome="WON")
        _erp_raised_and_recorded(s, "said-lost", customer="c1", lost_to="Iscar")
        s.commit()

    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, OWNER)).json()
    # 6 won, 5 lost in the base book; 21 won, 2 lost in the ERP's.
    assert (body["won"], body["lost"], body["decided"]) == (27, 7, 34)
    assert body["win_rate"] == pytest.approx(27 / 34, abs=1e-4)
    assert body["erp_decided_quotes"] == 22
    # Priced from the ERP's own lines, before tax, and counting them.
    won = next(q for q in body["quotes"] if q["reference"] == "EST-won-0")
    assert (won["value"], won["lines"]) == (1000, 1)
    # The one nobody has answered is said, and is in neither count.
    assert body["unanswered_in_books"] == 1
    ids = [q["row_id"] for q in body["quotes"]]
    assert len(set(ids)) == len(ids)

    # A salesperson's copy is their accounts, as it was.
    mine = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, SALES)).json()
    assert (mine["won"], mine["lost"]) == (26, 6)
    assert "EST-theirs" not in {q["reference"] for q in mine["quotes"]}

    with client.Maker() as s:
        window = evaluator._quote_outcomes(
            s, ORG, datetime.now(timezone.utc) - timedelta(days=30),
            datetime.now(timezone.utc) + timedelta(days=1))
    assert (window["quotes_won"], window["quotes_lost"]) == (27, 7)


def test_one_deal_counts_once_however_many_records_it_has(client):
    """A sent quote is a row here and a document in the books, and an amended
    one is two documents. Each is one deal."""
    from app.commercial import quote_service

    with client.Maker() as s:
        _sent_and_read_back(s, "e1", customer="c1", erp_outcome="LOST")
        # The customer declined that document and took revision 2 of the quote.
        quote_service.record_document(
            s, ORG, quote_id="e1", external_system="zoho", number="EST-e1-r2",
            document_id="est-e1-r2", line_count=1, fingerprint="f-e1-r2")
        _erp_only(s, "est-e1-r2", customer="c1", outcome="WON")
        s.commit()
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, OWNER)).json()
    assert (body["won"], body["lost"], body["decided"]) == (7, 5, 12)


def test_a_price_the_customer_accepted_in_the_books_is_a_winning_price(client):
    """The panel read the person's row, which still says SENT, and filed every
    such price among the losses: here it answered that the losing price was 90,
    below the winning one."""
    with client.Maker() as s:
        for i in range(8):
            _sent_and_read_back(s, f"p{i}", customer="c1", erp_outcome="WON",
                                price="90")
        s.commit()
    [comparison] = client.get("/api/v1/insight/quote-pricing",
                              headers=_hdr(client, MANAGER)).json()["comparisons"]
    assert (comparison["won_observations"], comparison["lost_observations"]) == (14, 5)
    assert comparison["won_median_price"] == 90
    assert comparison["lost_median_price"] == 112


def test_an_erp_decision_without_a_date_is_not_a_decision(client):
    """The line ``classify_outcome`` already draws, held here too: a decided
    quote with no date is not usable as evidence, so the quote stays open."""
    from app.commercial import quote_service

    with client.Maker() as s:
        _sent_and_read_back(s, "e3", customer="c1", erp_outcome="WON")
        s.flush()
        doc = s.query(models.QuoteDoc).filter_by(external_ref="est-e3").one()
        doc.decided_on = None
        s.commit()
        rows = s.query(models.QuoteOutcome).filter_by(quote_id="e3").all()
        rec = quote_service.outcomes_of_record(s, ORG, rows)["e3"]
    assert rec.decided is False and rec.status.value == "SENT"
    assert rec.source is None and rec.ever_sent is True


def test_the_win_rate_endpoint_answers_for_every_role(client):
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, MANAGER)).json()
    assert body["decided"] == 11
    assert body["won"] == 6
    assert body["win_rate"] == pytest.approx(6 / 11, abs=1e-4)
    assert {r["reason"] for r in body["reasons"]} == {"PRICE", "DELIVERY"}


def test_a_salespersons_copy_carries_no_cost_or_margin_anywhere(client):
    """Absent, not masked — there is no field to read out of a network tab."""
    raw = client.get("/api/v1/insight/quote-outcomes",
                     headers=_hdr(client, SALES)).text
    for forbidden in ("margin", "unit_cost", "gross_profit", "cogs"):
        assert forbidden not in raw


def test_a_salesperson_sees_their_own_accounts_and_not_the_book(client):
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, SALES)).json()
    assert body["decided"] == 10                    # the c2 quote is not theirs
    assert {r["reason"] for r in body["reasons"]} == {"PRICE"}
    assert {row["key"] for row in body["customers"]} == {"c1"}


def test_the_pricing_analysis_is_manager_territory(client):
    assert client.get("/api/v1/insight/quote-pricing",
                      headers=_hdr(client, SALES)).status_code == 403
    assert client.get("/api/v1/insight/quote-pricing",
                      headers=_hdr(client, MANAGER)).status_code == 200
    assert client.get("/api/v1/insight/quote-pricing",
                      headers=_hdr(client, OWNER)).status_code == 200


def test_the_pricing_analysis_finds_the_gap_between_winning_and_losing(client):
    body = client.get("/api/v1/insight/quote-pricing",
                      headers=_hdr(client, MANAGER)).json()
    assert body["compared_products"] == 1
    [comparison] = body["comparisons"]
    assert comparison["won_median_price"] == 100
    assert comparison["lost_median_price"] == 112
    assert comparison["gap_pct"] == pytest.approx(0.12)
    # 30% on what wins, 37.5% on what lost — priced above the winning line.
    assert body["won_margin"] == pytest.approx(0.30)
    assert body["margin_gap_pp"] > 0


def test_a_quote_awaiting_an_answer_is_listed_but_counted_nowhere(client):
    """It is the thing an outcome gets recorded *on*, and it is not a loss.

    Counting it as one would turn the win rate into a measure of how fast
    customers reply.
    """
    _outcome(client, MANAGER, _raised(client, "pending"), "SENT", customer="Acme Engineering")
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, MANAGER)).json()
    assert body["decided"] == 11
    assert body["open"] == 1
    [row] = body["awaiting"]
    assert row["quote_id"] == "pending"
    assert "WON" in row["allowed_next"] and "LOST" in row["allowed_next"]


def test_an_open_quote_on_somebody_elses_account_is_not_listed(client):
    """The scope on the open list is the scope on the decided one. A count
    taken outside it leaks the size of a book this person cannot see."""
    s = client.Maker()
    s.add(models.QuoteOutcome(organization_id=ORG, quote_id="theirs",
                              customer_id="c2", customer_ref="c2", status="SENT"))
    s.commit()
    s.close()
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, SALES)).json()
    assert body["open"] == 0
    assert body["awaiting"] == []


def test_a_quote_lands_under_its_principal_and_its_product_line(client):
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, MANAGER)).json()
    assert body["principals"], "the maker on the item master should attribute these"
    assert sum(r["decided"] for r in body["principals"]) >= body["decided"] - 1


# ── recording the reason ────────────────────────────────────────────────────
def _raised(c, quote_id: str) -> str:
    with c.Maker() as s:
        dbsupport.a_quote(s, ORG, quote_id)
    return quote_id


def _outcome(c, email, quote_id, status, **body):
    return c.post("/api/v1/quote-intelligence/outcome",
                  json={"quote_id": quote_id, "status": status, **body},
                  headers=_hdr(c, email))


def test_a_quote_cannot_be_marked_lost_without_saying_why(client):
    _outcome(client, MANAGER, _raised(client, "new1"), "SENT")
    r = _outcome(client, MANAGER, "new1", "LOST")
    assert r.status_code == 422
    assert "reason" in r.json()["detail"].lower()
    # And the quote is still SENT — a refused transition must not half-apply.
    s = client.Maker()
    row = s.query(models.QuoteOutcome).filter_by(quote_id="new1").one()
    assert row.status == "SENT" and row.loss_reason is None
    s.close()


def test_the_recorded_reason_reaches_the_analysis(client):
    _outcome(client, MANAGER, _raised(client, "new2"), "SENT", customer="Acme Engineering")
    r = _outcome(client, MANAGER, "new2", "LOST", customer="Acme Engineering",
                 loss_reason="DELIVERY", note="Six weeks, they needed two")
    assert r.status_code == 200
    assert r.json()["loss_reason"] == "DELIVERY"
    assert r.json()["note"] == "Six weeks, they needed two"


def test_a_won_quote_cannot_carry_a_loss_reason(client):
    """It would be a fact about nothing, and it would be counted.

    The column is written only on the LOST edge, so a reason arriving with a
    WON is dropped rather than refused. This branch originally refused it with
    a 422; main had already landed the drop, and its
    ``test_a_won_quote_carries_no_loss_reason`` pins that. The two mechanisms
    protect the same invariant — nothing but a real loss reaches the loss mix —
    and refusing would break the case main wrote it for: a form that still
    holds a reason from an earlier attempt, switched to WON before sending.
    """
    _outcome(client, MANAGER, _raised(client, "new3"), "SENT")
    r = _outcome(client, MANAGER, "new3", "WON", loss_reason="PRICE")
    assert r.status_code == 200
    assert r.json()["loss_reason"] is None


def test_a_mistyped_reason_can_be_corrected_without_touching_the_snapshot(client):
    """The outcome is mutable because it is learned late; the priced snapshot
    is not, and correcting one must not rewrite the other."""
    _outcome(client, MANAGER, _raised(client, "new4"), "SENT")
    _outcome(client, MANAGER, "new4", "LOST", loss_reason="PRICE")
    r = _outcome(client, MANAGER, "new4", "LOST", loss_reason="COMPETITOR")
    assert r.status_code == 200 and r.json()["loss_reason"] == "COMPETITOR"


def test_an_empty_screen_says_why_rather_than_showing_nothing(client):
    """A book with no decided quotes is a legitimate state and should read as
    one — the demo database is exactly this."""
    s = client.Maker()
    s.query(models.QuoteOutcome).delete()
    s.commit()
    s.close()
    body = client.get("/api/v1/insight/quote-outcomes",
                      headers=_hdr(client, MANAGER)).json()
    assert body["decided"] == 0
    assert body["win_rate"] is None
    assert "won or lost" in body["empty_reason"]
