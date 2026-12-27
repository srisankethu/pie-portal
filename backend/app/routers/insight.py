"""The visualization surface — one shape, so every screen behaves the same.

Every endpoint here returns the same envelope: the data, the period it covers,
the currency it is denominated in, and — when the answer is empty — *why* it is
empty. That last field is the one that matters. A screen that can distinguish
"no data yet" from "nothing qualified" from "this needs a sync" can say
something useful in its empty state instead of showing a blank panel, and that
is most of the difference between a product and a dashboard.

Role scoping is inherited, not reinvented: margin and cost are RESTRICTED, so a
salesperson gets the same screens with those fields absent from the response
rather than hidden in the browser. Two endpoints are manager-or-owner only
because they are *entirely* margin — there is nothing left of them once the
restricted fields are removed, and an empty screen is a worse answer than an
honest 403.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select, true
from sqlalchemy.orm import Session

from ..authz import (Principal, can_view_customer, current_principal,
                     decision_queue_scope, require_manager_or_owner,
                     require_owner)
from ..repositories import DecisionRepository
from .. import approvals, clock, erp_fields, groups, memberships
from ..commercial import (economics, jurisdiction, ownership,
                          policy, portfolio, principals, quote_service)
from ..commercial.compute import compute_for
from ..commercial import categories as cat
from ..commercial.insight import (absence, adoption, bonds, cadence, capital,
                                  cashflow, cohorts, composition, credit, cycle,
                                  daily as daily_view,
                                  dependency, financing, flow, gmroi, landscape,
                                  mix, msme,
                                  order_to_cash,
                                  outcomes as outcomes_view,
                                  passthrough as pass_through_view, payments,
                                  periods, radar, routing, schemes, selffunding,
                                  scope as metric_scope, settlements,
                                  simulate, stock,
                                  quote_book as quote_book_view,
                                  unrecorded as unrecorded_view,
                                  story, supply, terms as vendor_terms, wallet,
                                  weather, withholding)
from ..db import get_session
from ..decisions.service import follow_owner
from ..domain import models
from ..domain.enums import (LOSS_REASON_NOT_RECORDED,
                            DecisionStatus,
                            EnterpriseActivity, MsmeClassification,
                            MsmeEvidence, QuoteLossReason,
                            QuoteOutcomeStatus, Role)
from ..domain.origin import Companies, index_of
from ..ingestion.jobs import ACTIVE as SYNC_IN_PROGRESS
from ..ingestion.jobs import COMPANIES_NOTE
from ..signals.aggregates import label_for, load_snapshot
from ..signals.base import group_by as agg_group
from ..commercial.insight import series
from ..state.engine import latest_as_of, load as load_state
from ..state.reducers.trade import CUSTOMER_MONTH
from ..state import engine as state_engine
from . import group_scope
# The direction spellings belong to the reducer that writes them, both here
# and in `insight/cashflow`. Two string literals would be two places to
# drift from one fold.
from ..state.reducers.cash import CASH_SCHEDULE, IN as CASH_IN, OUT as CASH_OUT
from ..state.reducers.commitments import COMMITMENTS
from ..state.reducers.inventory import INVENTORY
from ..state.reducers import receivables as receivables_reducer
from ..state.reducers.receivables import RECEIVABLES
from ..signals.config import load_thresholds as load_signal_thresholds

log = logging.getLogger("pie_portal.insight")

router = APIRouter(prefix="/api/v1/insight", tags=["insight"])

#: A period shorter than this cannot support a comparison worth drawing.
MIN_MONTHS = 1
MAX_MONTHS = 12


#: Why a quote the book holds has no lines, in the one sentence both the
#: lines endpoint and the revise-from-ERP refusal give — a reader who acted
#: on a shorter one got nowhere, and two spellings of the advice would drift.
LINES_NOT_READ = (
    "The lines on this quote have not been read from your ERP yet. Two things "
    "stop a sync filling them in: a pull that already holds the quote refreshes "
    "its status without re-reading the breakdown, and a pull only covers quotes "
    "raised inside its own date window. A full sync reaching back past this "
    "quote's date is what reads them. Data & connection reports how many lines "
    "the last run actually read.")


def _envelope(data: dict, *, th: Any, empty_reason: Optional[str] = None,
              **extra: Any) -> dict:
    """Every insight response, with the two facts about it that are not data.

    Takes the thresholds object rather than a currency string, and that is the
    whole point: of 26 manager-facing computed payloads, 8 carried a
    `thresholds_version` and 18 did not — including `weather`, which bands margin
    against `th.margin_floor` and could not say which version of that floor it
    used. `CLAUDE.md`'s rule that a computed *row* is never written without a
    version was satisfied; this was the adjacent gap, where a number on screen
    could not be traced to the policy that produced it without going back to the
    database.

    Passing the currency and remembering the version separately is what made 18
    omissions possible. One argument carries both, so the version cannot
    be left off a new endpoint without deliberately taking it off.
    """
    return {"currency": th.currency, "thresholds_version": th.version,
            "empty_reason": empty_reason, **extra, **data}


def _context(session: Session, principal: Principal, **bound: Any):
    """Snapshot, thresholds and currency — the three things every view needs.

    ``bound`` is passed straight to ``load_snapshot``. A screen that reads one
    customer's lines has no business loading four hundred customers' worth, and
    an unbounded call here is what made a page load four full scans of the
    organization's history. A caller that bounds says why at its own call site;
    the equality tests check the claim.
    """
    org = principal.organization_id
    snapshot = load_snapshot(session, org, **bound)
    th = policy.load_for_org(session, org)
    return org, snapshot, th


def _books_have_sales(session: Session, org: str) -> bool:
    """Whether any sale has ever been synced. One indexed count, no lines.

    Deliberately not `bool(snapshot.sales)`: the screens that need this read a
    labels-only snapshot, which carries no lines at all — so that test would be
    permanently False — and `test_bounded_loads` asserts structurally that none
    of those callers touches `snapshot.sales`. This answers the same question
    without loading the history the snapshot was trimmed to avoid.
    """
    return bool(session.scalar(
        select(func.count()).select_from(models.SalesTxn)
        .where(models.SalesTxn.organization_id == org).limit(1)))


def _labels_only(session: Session, principal: Principal):
    """Names and the reference date, with none of the lines.

    Several screens read a snapshot solely to turn an id into a name — the
    supply screen never touched a line at all. Each of them was loading the
    organization's entire trading history to do it. The two name dictionaries
    and the reference date are three small indexed reads; the lines are the
    expensive part and these screens do not have one.

    ``test_bounded_loads`` asserts structurally that no caller of this touches
    ``snapshot.sales`` or ``snapshot.costs``, so the claim cannot rot as a
    screen grows.
    """
    return _context(session, principal, sales_for_customers=[],
                    costs_for_products=[])


def _flow_from_state(session: Session, principal: Principal):
    """Monthly totals, or ``None`` when this database has no fold yet.

    Names only from the snapshot — never a line. Kept as its own function
    rather than a branch inside ``_flow_rows`` so ``test_bounded_loads`` can
    still see the claim: a function that calls ``_labels_only`` must not read
    ``snapshot.sales``, and a structural check cannot tell that two branches
    are exclusive.
    """
    org = principal.organization_id
    on = latest_as_of(session, org, CUSTOMER_MONTH)
    if on is None:
        return None
    rows = series.month_rows(load_state(session, org, CUSTOMER_MONTH, on))
    if not rows:
        return None
    _org, snapshot, _th = _labels_only(session, principal)
    return rows, snapshot.customer_names, series.last_traded_on(rows)


def _flow_from_lines(session: Session, principal: Principal):
    """The original path: every sale line the organization has recorded."""
    _org, snapshot, _th = _context(session, principal)
    return snapshot.sales, snapshot.customer_names, snapshot.as_of()


def _flow_rows(session: Session, principal: Principal):
    """Rows for the period-comparison screens, and which path produced them.

    These screens decompose one period against the one before it, and a period
    here is whole calendar months — so a month's total answers the same question
    the month's lines do, and reading the fold removes an unbounded scan of the
    organization's entire sales history. (A caller comparing part of a month
    reads that month's lines, as ``revenue_flow`` does.) ``test_series_equality``
    runs both paths against one fixture and compares the whole decomposition,
    not just the totals.

    Falls back to the lines when there is no fold rather than showing an empty
    screen. A database that has not been re-synced since the monthly states
    were added has no ``CUSTOMER_MONTH`` rows, and "slower" is a much better
    failure than "your revenue is zero".
    """
    folded = _flow_from_state(session, principal)
    if folded is not None:
        return (*folded, True)
    return (*_flow_from_lines(session, principal), False)


def _as_of(snapshot) -> Optional[date]:
    """The last day the business actually traded, not today.

    Anchoring on today makes every screen show an empty current month for the
    first days of a month, and makes a demo or a stale sync look like a collapse.
    The data's own last date is what the periods should hang from.

    Delegates to the snapshot, which takes it from the loader's own whole-book
    query. Scanning the loaded rows for a maximum would give a *bounded* screen
    a reference date of whenever that one customer last bought — so a quiet
    account would make its own timeline look like the business had stopped.
    """
    return snapshot.as_of()


#: "This screen does not take a group at all", as distinct from "it does and
#: none was asked for". Both would be ``None`` as a default, and they mean
#: different things on the wire: the first omits the key, the second sends
#: ``null``. Without the distinction every screen in this router would advertise
#: a ``group`` field, including the twenty that cannot be scoped by one.
_UNSCOPED: Any = object()


def _no_data(th: Any, what: str, *, missing: str = "sales history",
             synced: bool = False, group: Any = _UNSCOPED,
             items: Any = _UNSCOPED, vendors_group: Any = _UNSCOPED) -> dict:
    """An empty screen, and the *actual* reason it is empty.

    Two parameters because one message was being used for two different states.
    Every screen with nothing to show said "No sales history has been synced yet
    … connect a Zoho company and run a sync", which is right for a screen that
    needs sales and has none, and wrong in both halves for `/payments`: 26 sale
    lines were synced and it is `payment_receipts` that is empty. It named the
    wrong missing thing and then gave advice that could not help — somebody sent
    to re-run a sync that had already worked.

    `missing` names what has to arrive. `synced` says the books are demonstrably
    connected, so the closing sentence stops suggesting otherwise.

    **`group` is carried through so the envelope's shape does not depend on
    whether there was anything to say.** A screen scoped to a group answers with
    `group` on the way out or `null` — never with the key absent — because a
    caller that has to handle "sometimes missing" is a caller that will read the
    missing case as unscoped. It also keeps the chip on screen while the screen
    is empty, which is the moment somebody most needs to see which set they are
    looking at.
    """
    # ``items`` and ``vendors_group`` are the second kind on the four screens
    # that cross two at once. Named kwargs rather than one that changes meaning,
    # for the reason those endpoints keep two query parameters — and
    # ``vendors_group`` rather than ``vendors`` because ``/bonds`` and
    # ``/dependency`` both already publish a ``vendors`` half of their data.
    scoped: dict[str, Any] = {}
    if group is not _UNSCOPED:
        scoped["group"] = group_scope.ref(group)
    if items is not _UNSCOPED:
        scoped["items"] = group_scope.ref(items)
    if vendors_group is not _UNSCOPED:
        scoped["vendors_group"] = group_scope.ref(vendors_group)
    if synced:
        return _envelope(
            {}, th=th, **scoped,
            empty_reason=(f"The books are synced, but no {missing} has come with "
                          f"them, so {what} cannot be computed yet."))
    return _envelope(
        {}, th=th, **scoped,
        empty_reason=(f"No {missing} has been synced yet, so {what} cannot be "
                      f"computed. Connect a Zoho company and run a sync."))


# ── the homepage ────────────────────────────────────────────────────────────
@router.get("/storyboard")
def storyboard(months: int = Query(3, ge=MIN_MONTHS, le=MAX_MONTHS),
               principal: Principal = Depends(current_principal),
               session: Session = Depends(get_session)) -> dict:
    """What changed, why, and what to do — the briefing the homepage renders."""
    org, snapshot, th = _context(session, principal)
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "a briefing")

    comparison = periods.comparison(as_of, months=months)
    movement = flow.compute(snapshot.sales, snapshot.customer_names, comparison)

    metrics = session.scalars(
        select(models.CustomerItemMetric)
        .where(models.CustomerItemMetric.organization_id == org)).all()
    by_customer: dict[str, list] = {}
    for row in metrics:
        by_customer.setdefault(row.customer_id, []).append(row)

    opportunities = radar.build(session, org, th,
                                customer_names=snapshot.customer_names,
                                product_names=snapshot.product_names)
    totals = radar.totals(opportunities)
    lost = cohorts.lost_revenue(snapshot.sales, snapshot.customer_names,
                                comparison, by_customer)
    dormant = cohorts.dormancy(snapshot.sales, snapshot.customer_names, as_of)

    flow_dict = movement.to_dict()
    concentration = story.concentration_of(
        [m.to_dict() for m in movement.moves], snapshot.customer_names)

    # Salespeople see the movement and the customers; the margin beat and the
    # money-recoverable beat are RESTRICTED and simply absent for them.
    restricted_ok = principal.role in (Role.SALES_MANAGER, Role.OWNER)
    built = story.build(
        flow=flow_dict, lost=lost,
        radar=[o.to_dict() for o in opportunities] if restricted_ok else [],
        radar_totals=totals if restricted_ok else {},
        dormant=dormant, concentration=concentration, currency=th.currency,
        restricted_ok=restricted_ok)
    built["as_of"] = as_of.isoformat()
    built["restricted_withheld"] = not restricted_ok
    return _envelope(built, th=th,
                     empty_reason=built.pop("empty_reason", None))


# ── weather ─────────────────────────────────────────────────────────────────
@router.get("/weather")
def commercial_weather(months: int = Query(3, ge=MIN_MONTHS, le=MAX_MONTHS),
                       principal: Principal = Depends(require_manager_or_owner),
                       session: Session = Depends(get_session)) -> dict:
    """Executive health as independent fronts. Manager+: it is entirely margin."""
    org, snapshot, th = _context(session, principal)
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "commercial health")

    comparison = periods.comparison(as_of, months=months)
    movement = flow.compute(snapshot.sales, snapshot.customer_names, comparison).to_dict()
    opportunities = radar.build(session, org, th,
                                customer_names=snapshot.customer_names,
                                product_names=snapshot.product_names)

    rows = session.scalars(
        select(models.CustomerItemMetric)
        .where(models.CustomerItemMetric.organization_id == org)).all()
    # Σ profit ÷ Σ *costed* revenue — never the mean of per-line margins, and
    # never over revenue that has no cost behind it. This route used to sum
    # `gross_profit_12m or 0` across every row while keeping all of their revenue
    # in the denominator, so relationships with no cost data contributed nothing
    # to the numerator and their full revenue to the divisor. On this book that
    # reported 7.8% and banded it POOR, below the 15% review floor, when the
    # figure over the relationships that actually have cost is 19.7% — above it.
    # A manager read "we are pricing below our own floor" off a coverage gap.
    #
    # The arithmetic lives in `commercial/` now, where §3 says it belongs, and
    # is the same function the customer portfolio and the landscape use.
    margin_now = portfolio.aggregate_margin(rows).margin
    covered = sum(1 for r in rows if r.data_sufficiency in ("SUFFICIENT", "PARTIAL"))
    coverage = (covered / len(rows)) if rows else None

    dormant = cohorts.dormancy(snapshot.sales, snapshot.customer_names, as_of)
    # Customers who traded in the current period — not every customer ever, which
    # would make the quiet share shrink as history accumulated.
    active = len({s.customer_id for s in snapshot.sales
                  if comparison.current.contains(s.date)})

    return _envelope(
        weather.build(flow_summary=movement, radar_totals=radar.totals(opportunities),
                      margin_now=margin_now, margin_prev=None,
                      margin_floor=th.margin_floor, dormant_count=dormant["count"],
                      active_customers=active, coverage=coverage),
        th=th, as_of=as_of.isoformat(), period=movement["comparison"])


# ── revenue flow ────────────────────────────────────────────────────────────
@router.get("/revenue-flow")
def revenue_flow(months: int = Query(3, ge=MIN_MONTHS, le=MAX_MONTHS),
                 principal: Principal = Depends(current_principal),
                 session: Session = Depends(get_session)) -> dict:
    """Movement between two periods, decomposed so the bars reconcile.

    Reads the monthly fold rather than the sale lines. This screen wants
    nothing from a line — not a product, not a quantity, not an invoice
    reference — only revenue per customer per period, and the periods are
    calendar months. It was loading the organization's entire trading history
    to add up twelve numbers. The exception is the one month the earlier period
    is cut inside while the current month is running: that month's lines.
    """
    th = policy.load_for_org(session, principal.organization_id)
    rows, names, as_of, folded = _flow_rows(session, principal)
    if as_of is None:
        return _no_data(th, "the revenue waterfall")

    comparison = periods.comparison(as_of, months=months)
    cut = periods.month_end(comparison.previous.end)
    if folded and comparison.previous.end != cut:
        first = periods.month_start(cut)
        rows = series.with_month_in_lines(rows, first, cut, session.execute(
            select(models.SalesTxn.customer_id, models.SalesTxn.date,
                   models.SalesTxn.line_revenue)
            .where(models.SalesTxn.organization_id == principal.organization_id,
                   models.SalesTxn.date.between(first, cut))).all())
    movement = flow.compute(rows, names, comparison)
    result = movement.to_dict()
    # Which path answered. Not decoration: if this ever reads "lines" on a
    # synced production database, the fold is missing and the page is quietly
    # doing the expensive thing it was moved off.
    result["source"] = "state" if folded else "lines"
    if not movement.reconciles():
        # Loud rather than quiet: a waterfall whose bars do not sum to the
        # movement is wrong, and rendering it anyway teaches people to distrust
        # every chart on the page.
        log.error("revenue flow does not reconcile for %s", principal.organization_id)
    return _envelope(result, th=th, as_of=as_of.isoformat(),
                     empty_reason=(None if movement.moves else
                                   "No customer traded in either period."))


# ── customer journey ────────────────────────────────────────────────────────
@router.get("/journey")
def customer_journey(months: int = Query(12, ge=3, le=24),
                     group: Optional[groups.ResolvedGroup] =
                     Depends(group_scope.customer_group),
                     principal: Principal = Depends(current_principal),
                     session: Session = Depends(get_session)) -> dict:
    """Customer states month by month, plus who has gone quiet.

    ``group`` bounds the snapshot by customer, so the counts in each state are
    the group's own rather than the book's with the others hidden — which is
    the whole difference between "how is the PSU book ageing" and a chart that
    happens to draw fewer bars.
    """
    _org, snapshot, th = _context(
        session, principal,
        **({"sales_for_customers": group.entity_ids} if group is not None else {}))
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "the customer journey", group=group)

    points = cohorts.journey(snapshot.sales, as_of, months=months,
                             names=snapshot.customer_names)
    return _envelope(
        {"series": [p.to_dict() for p in points],
         "dormant": cohorts.dormancy(snapshot.sales, snapshot.customer_names, as_of)},
        th=th, as_of=as_of.isoformat(), group=group_scope.ref(group),
        empty_reason=(None if points else
                      (group_scope.empty_note(group, "sales history")
                       or "Less than two months of history — there is nothing to "
                          "compare a month against yet.")))


@router.get("/migration")
def migration_matrix(months: int = Query(3, ge=MIN_MONTHS, le=MAX_MONTHS),
                     group: Optional[groups.ResolvedGroup] =
                     Depends(group_scope.customer_group),
                     principal: Principal = Depends(current_principal),
                     session: Session = Depends(get_session)) -> dict:
    """Which revenue band each customer moved between.

    ``group`` bounds the snapshot by customer, so a cell counts movement inside
    that set. It takes one because of **where this renders rather than what it
    computes**: the matrix sits directly beneath the journey chart on both
    ``/journey`` and ``/customers``, and those two pages carry a customer group.
    Left unscoped it was a grid of the whole book's movement under a control
    that had visibly narrowed the chart above it — two answers on one screen
    with nothing saying which was which, which is the defect the page-level
    scope exists to have removed.
    """
    _org, snapshot, th = _context(
        session, principal,
        **({"sales_for_customers": group.entity_ids} if group else {}))
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "band migration", group=group)

    comparison = periods.comparison(as_of, months=months)
    result = cohorts.migration(snapshot.sales, snapshot.customer_names, comparison)
    return _envelope(result, th=th, as_of=as_of.isoformat(),
                     group=group_scope.ref(group),
                     empty_reason=(None if result["cells"] else
                                   (group_scope.empty_note(group, "trade")
                                    or "No customer traded in either period.")))


def _require_visible_customer(session: Session, customer_id: str,
                              principal: Principal) -> models.Customer:
    """The account-list scope rule, applied to a per-customer endpoint.

    ``/api/v1/accounts`` narrows a salesperson to their own assigned accounts,
    and the decision endpoints do the same. A per-customer route that skips the
    check is a way around all of it: the id is the only thing standing between
    a salesperson and every relationship in the book, and ids travel.

    404 rather than 403, matching the decisions endpoints — a 403 confirms the
    customer exists, which is most of what an enumeration is after. The item
    picker in `routers/accounts.py` answers the same rule with an empty list
    instead, because a dropdown that errors is a field that breaks; both are
    indistinguishable from not-found, which is the property that matters.

    The rule itself is `authz.can_view_customer`, shared with that endpoint. It
    used to be written out here and again there, and a scope rule with two copies
    is one that eventually disagrees with itself about a reassigned account.
    """
    # `org` here is always `principal.organization_id` (see `_context`), and
    # `can_view_customer` checks the tenant itself — a second comparison would
    # only suggest the two can differ.
    customer = session.get(models.Customer, customer_id)
    if not can_view_customer(principal, customer, session):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Customer not found")
    return customer


@router.get("/customers/{customer_id}/timeline")
def customer_timeline(customer_id: str,
                      months: int = Query(18, ge=6, le=36),
                      principal: Principal = Depends(current_principal),
                      session: Session = Depends(get_session)) -> dict:
    """One customer's revenue, cadence and margin over time."""
    # One customer's screen, one customer's lines. Everything below reads only
    # ``rows`` and the name dictionaries, and ``as_of`` comes from the loader's
    # own whole-book query — so the rest of the organization cannot change this
    # answer, and used to be loaded anyway.
    # Costs only for what they bought, and only for a reader who may see a
    # margin: each month is costed at what the items cost that month.
    restricted_ok = principal.role in (Role.SALES_MANAGER, Role.OWNER)
    bought = list(session.scalars(
        select(models.SalesTxn.product_id).distinct()
        .where(models.SalesTxn.organization_id == principal.organization_id,
               models.SalesTxn.customer_id == customer_id))) if restricted_ok else []
    org, snapshot, th = _context(session, principal,
                                 sales_for_customers=[customer_id],
                                 costs_for_products=bought)
    _require_visible_customer(session, customer_id, principal)
    as_of = _as_of(snapshot)
    rows = snapshot.sales_for_customer(customer_id)
    if as_of is None or not rows:
        return _no_data(th, "this customer's history")

    costs = {pid: snapshot.costs_for_product(pid) for pid in bought}

    # Days-to-pay, where this customer has any settled invoices. Passing None
    # rather than an empty list matters: none synced is a gap the screen should
    # name, none settled is a row of blanks it can honestly draw.
    settled = _settlements(session, org, customer_id)
    payment_series = (payments.monthly_series(settled, periods.months_back(as_of, months))
                      if settled else None)
    result = cohorts.health_timeline(rows, costs, as_of, months=months,
                                     payment_series=payment_series)
    if not restricted_ok:
        # Absent, not masked: there is no margin field in a salesperson's copy.
        for point in result["series"]:
            point.pop("margin", None)
            point.pop("cost_coverage", None)
        result["unavailable"].append(
            {"series": "margin", "kind": absence.WITHHELD,
             "reason": "Margin is management information."})
    return _envelope(result, th=th,
                     customer_id=customer_id,
                     customer_label=label_for(snapshot.customer_names, customer_id,
                                              kind="customer"),
                     as_of=as_of.isoformat())


# ── opportunity radar and lost revenue ──────────────────────────────────────
@router.get("/opportunities")
def opportunities(limit: int = Query(100, ge=1, le=300),
                  group: Optional[groups.ResolvedGroup] =
                  Depends(group_scope.customer_group),
                  principal: Principal = Depends(require_manager_or_owner),
                  session: Session = Depends(get_session)) -> dict:
    """Ranked by evidence, then by money. Manager+: every field is margin.

    ``group`` bounds the metric read by customer, so "where is the upside in
    the aerospace book" is answered over that book's relationships — the
    ranking, the totals and the materiality accounting all move with it. The
    same bound goes to ``below_floor`` because the two are one answer.
    """
    ids = group.entity_ids if group is not None else None
    org, snapshot, th = _labels_only(session, principal)
    rows = radar.build(session, org, th, customer_names=snapshot.customer_names,
                       product_names=snapshot.product_names, limit=limit,
                       customers=ids)
    excluded = radar.below_floor(session, org, th, customers=ids)

    # An empty radar should answer the question, not shrug. "Nothing qualified"
    # is useless; "seven relationships have gaps, the largest is 3,352, your
    # floor is 10,000" tells the owner both that the platform looked and what
    # the dial would have to move to for anything to appear.
    if rows:
        reason = None
    elif group is not None and group.size == 0:
        # An empty group first, because the three explanations below are all
        # about relationships that were examined, and a group nobody is in has
        # none. "Every gap is below your floor" over a roster of zero is a
        # sentence about the floor that sends somebody to the wrong setting.
        reason = group_scope.empty_note(group, "relationship")
    elif excluded["excluded_count"]:
        reason = (
            f"{excluded['excluded_count']} of {excluded['relationships_examined']} "
            f"relationships have a real gap, but every one is below your "
            f"{excluded['floor']:,.0f} materiality floor — the largest is "
            f"{excluded['largest_excluded']:,.0f}. "
            # The materiality floor is part of the margin policy, which is
            # `require_owner` — the Settings field is rendered disabled for a
            # manager. Telling them to lower it addressed the action to the wrong
            # role; the Data screen already says "Ask an owner to add one" for the
            # same reason.
            + ("Lower the floor in Settings to see them, or leave it: "
               if principal.role is Role.OWNER else
               "Ask an owner to lower the floor if you want to see them, or "
               "leave it: ")
            + "below this, a gap is real and not worth an afternoon.")
    else:
        # The other way a radar empties, and until now the one it could not
        # describe: every row was examined and none could be given a cause. That
        # is a different message from "your floor is too high", and answering it
        # with the floor sentence sent an owner to a setting that would not have
        # helped.
        unnamed = excluded["unnamed_cause_count"]
        reason = (
            (f"{unnamed} of {excluded['relationships_examined']} relationships "
             f"have no nameable cause — no margin move, no peer gap and no "
             f"volume fall the rows can point at, so there is nothing to open a "
             f"conversation about. " if unnamed else "")
            + "No relationship shows a named gap. Either margins are holding, "
              "or there is not enough cost coverage yet to tell — check "
              "evidence quality on the weather view.")

    return _envelope(
        {"opportunities": [o.to_dict() for o in rows],
         "totals": radar.totals(rows), "excluded": excluded},
        th=th, group=group_scope.ref(group), empty_reason=reason)


@router.get("/lost-revenue")
def lost_revenue(months: int = Query(3, ge=MIN_MONTHS, le=MAX_MONTHS),
                 group: Optional[groups.ResolvedGroup] =
                 Depends(group_scope.customer_group),
                 principal: Principal = Depends(require_manager_or_owner),
                 session: Session = Depends(get_session)) -> dict:
    """Revenue that stopped, grouped by what the rows say caused it.

    ``group`` bounds the snapshot by customer. The per-cause totals are sums
    over the customers read, so they become the group's losses rather than the
    book's — which is the question somebody asks of a segment they are about to
    go and visit.
    """
    org, snapshot, th = _context(
        session, principal,
        **({"sales_for_customers": group.entity_ids} if group is not None else {}))
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "lost revenue", group=group)

    by_customer: dict[str, list] = {}
    for row in session.scalars(
            select(models.CustomerItemMetric)
            .where(models.CustomerItemMetric.organization_id == org)).all():
        by_customer.setdefault(row.customer_id, []).append(row)

    comparison = periods.comparison(as_of, months=months)
    result = cohorts.lost_revenue(snapshot.sales, snapshot.customer_names,
                                  comparison, by_customer)
    return _envelope(result, th=th, as_of=as_of.isoformat(),
                     group=group_scope.ref(group),
                     empty_reason=(None if result["causes"] else
                                   (group_scope.empty_note(group, "sales history")
                                    or "No customer spent less this period "
                                       "than last.")))


# ── landscape: two measures per subject, positioned ─────────────────────────
@router.get("/landscape")
def commercial_landscape(
        subject: str = Query("relationship", pattern="^(relationship|product)$"),
        measure: str = Query("margin", pattern="^(margin|momentum)$"),
        group: Optional[groups.ResolvedGroup] = Depends(group_scope.customer_group),
        items: Optional[groups.ResolvedGroup] =
        Depends(group_scope.item_group_as_items),
        principal: Principal = Depends(require_manager_or_owner),
        session: Session = Depends(get_session)) -> dict:
    """Margin-vs-revenue and product momentum — one chart, two parameters.

    Manager+ when the vertical axis is margin. Momentum is volume and carries no
    cost, but the endpoint stays manager-scoped rather than switching its own
    permission on a query parameter: a route whose authorisation depends on an
    argument is one that will eventually be called with the other argument.

    **Two group bounds, and both apply to either subject.** A point here is a
    relationship — a customer *and* an item — so a customer group narrows the
    product chart as surely as it narrows the relationship one, and the reverse
    holds too. ``?group=`` is the customer set and ``?items=`` the item set, the
    same pair ``/composition`` takes and for the same reason: one parameter that
    changed meaning with ``subject`` would be a parameter nobody can read off a
    saved link.
    """
    org, snapshot, th = _labels_only(session, principal)
    result = landscape.build(session, org, th, subject=subject, measure=measure,
                             customer_names=snapshot.customer_names,
                             product_names=snapshot.product_names,
                             customers=group.entity_ids if group else None,
                             products=items.entity_ids if items else None)
    return _envelope(
        result, th=th,
        group=group_scope.ref(group), items=group_scope.ref(items),
        empty_reason=(None if result["points"] else
                      (group_scope.empty_note(group, "trailing revenue")
                       or group_scope.empty_note(items, "trailing revenue")
                       or "No relationship has trailing revenue yet. Run a "
                          "sync, then recompute metrics.")))


# ── composition: the mix, over time ─────────────────────────────────────────
@router.get("/composition")
def revenue_composition(
        dimension: str = Query("customer", pattern="^(customer|product)$"),
        measure: str = Query("revenue", pattern="^(revenue|orders)$"),
        months: int = Query(12, ge=3, le=24),
        group: Optional[groups.ResolvedGroup] = Depends(group_scope.customer_group),
        items: Optional[groups.ResolvedGroup] =
        Depends(group_scope.item_group_as_items),
        principal: Principal = Depends(current_principal),
        session: Session = Depends(get_session)) -> dict:
    """Revenue composition and order flow — one chart, two parameters.

    Neither measure is margin, so this is visible to every role.

    **Two group filters, and they are not the two dimensions.** ``group`` is a
    set of customers and ``items`` a set of items; either may be combined with
    either ``dimension``, because the interesting questions cross them — "which
    customers buy the Kennametal line" is ``dimension=customer`` with an item
    group, and "what does the aerospace book buy" is ``dimension=product`` with a
    customer group. Two parameters rather than one that changes meaning with the
    dimension, for the reason ``load_snapshot`` keeps its bounds separate: one
    argument that narrows different things depending on another argument is the
    shape that was wrong there.

    The bounds are passed to the snapshot, so the composition is recomputed
    within the filtered lines rather than drawn from the whole book and trimmed.
    A share of revenue means nothing unless its denominator moved too.
    """
    bound: dict[str, Any] = {}
    if group is not None:
        bound["sales_for_customers"] = group.entity_ids
    if items is not None:
        bound["sales_for_products"] = items.entity_ids
    _org, snapshot, th = _context(session, principal, **bound)
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "the revenue mix", group=group, items=items)

    names = (snapshot.customer_names if dimension == composition.BY_CUSTOMER
             else snapshot.product_names)
    result = composition.build(snapshot.sales, names, as_of,
                               dimension=dimension, measure=measure, months=months)
    return _envelope(result, th=th, as_of=as_of.isoformat(),
                     group=group_scope.ref(group),
                     items=group_scope.ref(items),
                     empty_reason=(None if result["series"] else
                                   (group_scope.empty_note(group, "sales history")
                                    or group_scope.empty_note(items, "sales history")
                                    or "Nothing traded in this window.")))


# ── cadence: the buying rhythm ──────────────────────────────────────────────
@router.get("/cadence")
def buying_cadence(
        group: Optional[groups.ResolvedGroup] = Depends(group_scope.customer_group),
        principal: Principal = Depends(current_principal),
        session: Session = Depends(get_session)) -> dict:
    """When customers order, and who is off their own rhythm.

    ``group`` bounds the snapshot by customer, which is the safe direction of
    that bound: every figure here is already per customer, so restricting which
    customers are read changes who is listed and nothing about what is said of
    each. (The dangerous direction is bounding *sales by product* under a
    per-customer figure — ``load_snapshot`` spells out why.)
    """
    _org, snapshot, th = _context(
        session, principal,
        **({"sales_for_customers": group.entity_ids} if group is not None else {}))
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "buying rhythm", group=group)

    # Same thresholds the dormancy detector runs on, so this screen and the
    # decision queue never disagree about who is overdue.
    result = cadence.build(snapshot.sales, snapshot.customer_names, as_of,
                           thresholds=load_signal_thresholds())
    return _envelope(result, th=th, group=group_scope.ref(group),
                     empty_reason=(None if result["customers"] else
                                   (group_scope.empty_note(group, "order")
                                    or "No customer has ordered yet.")))


# ── The book itself: the shelf, the suppliers and the cash ───────────────────────────
#
# Role scope follows the rule the rest of this router already uses, not a new
# one: no cost and no margin means every role, cost of any kind means manager
# and above. Payments are receivables — neither — so a salesperson sees them.
# Stock structure is visible to everyone and the purchase rate is dropped from
# their copy entirely, exactly as the health timeline drops margin.


def _settlements(session: Session, org: str,
                 customer_id: Optional[str] = None) -> list[payments.Settlement]:
    """Payment applications as the grain the payment view computes on.

    The read itself lives in ``commercial/insight/settlements.py`` now, because
    the quote diagnosis needs one customer's settled invoices too and a
    deterministic package may not import a router. This name is kept as the way
    the rest of this file spells it — renaming fourteen call sites would be a
    bigger diff than the move, and the alias costs nothing.
    """
    return settlements.load(session, org, customer_id)


def _cash_movements(session: Session, org: str) -> list[cashflow.Movement]:
    """Every payment this book has actually made or received, at payment grain.

    Two tables, one shape. ``PaymentReceipt`` is money in and
    ``VendorPaymentDoc`` is money out — both are the payment itself rather than
    the documents it cleared, which is the grain cash is denominated in. The
    application tables beside them are the grain *lateness* is measured at, and
    reading cash off those would silently drop an advance, an unapplied receipt
    and every payment made to a supplier the contact pull never returned.

    Nothing is filtered by party. A payment out to a vendor nobody can name
    still left the account.

    **Unbounded by date, deliberately.** A window filter here would be cheaper
    and would make ``before_window`` a lie: the reader is told how much moved
    before the sheet opened, and a query that fetched one extra week would
    answer that with one extra week's worth. Same read as ``_settlements``
    above, which this endpoint already does unbounded.
    """
    receipts = session.scalars(
        select(models.PaymentReceipt).where(
            models.PaymentReceipt.organization_id == org)).all()
    made = session.scalars(
        select(models.VendorPaymentDoc).where(
            models.VendorPaymentDoc.organization_id == org)).all()
    return (
        [cashflow.Movement(on=r.date, direction=CASH_IN,
                           amount=Decimal(str(r.amount or 0)))
         for r in receipts]
        + [cashflow.Movement(on=p.date, direction=CASH_OUT,
                             amount=Decimal(str(p.amount or 0)))
           for p in made])


def _annotate_with_credit(session: Session, org: str, rows: list[dict]) -> None:
    """Put each account's standing against its limit onto its payment row.

    In place, because the caller has already built the rows and the alternative
    is rebuilding them. Every field is ``None`` for an account with no limit
    recorded — the flag says which, so a screen never reads a blank as a
    decision somebody made.
    """
    if not rows:
        return
    ids = [str(r.get("customer_id")) for r in rows]
    customers = session.scalars(
        select(models.Customer).where(
            models.Customer.organization_id == org,
            models.Customer.customer_id.in_(ids))).all()
    exposures = _exposures(session, org, list(customers))
    for row in rows:
        e = exposures.get(str(row.get("customer_id")))
        row["credit_status"] = e.status if e else credit.NO_LIMIT
        row["has_limit"] = bool(e and e.has_limit)
        row["credit_limit"] = (float(e.limit) if e and e.limit is not None
                               else None)
        row["over_by"] = (float(e.over_by) if e and e.over_by is not None
                          else None)
        row["outstanding"] = float(e.outstanding) if e else None


def _settlement_books(session: Session, principal: Principal,
                      settled: list[payments.Settlement]) -> list[dict]:
    """The same settlements, read per salesperson instead of per account.

    Scoped through ``_customers_in_scope``, which is the credit screen's join
    and therefore ``ownership.owners`` — never ``Customer.assigned_user_id``.
    An account handed over by hand lives in the typed table, and reading the
    column would file its settlements under whoever Zoho last had on an
    invoice while the account directory showed it under the person who now
    owns it.

    A salesperson sees their own book and no further, the same scope
    ``/credit`` applies to owner-keyed rows. The settlements are filtered to
    the accounts in scope *before* grouping, so their own figure is computed
    from their own accounts rather than from a book they cannot see, and no
    "unassigned" bucket appears holding everybody else's.

    Days-to-pay, not DSO — ``insight/payments`` and
    ``state/reducers/receivables`` both record why the ratio's denominator does
    not exist in this platform.
    """
    org = principal.organization_id
    customers, owners = _customers_in_scope(session, principal)
    in_scope = {c.customer_id for c in customers}
    people = memberships.users_in(session, org)
    return payments.by_owner(
        [s for s in settled if s.party_id in in_scope],
        {cid: owner.user_id for cid, owner in owners.items()
         if cid in in_scope},
        {u.user_id: u.name for u in people})


def _agreed_terms(session: Session, org: str) -> dict[str, vendor_terms.Term]:
    """Every supplier term somebody typed, keyed by vendor id.

    Absent means "no agreement on record", which is a different claim from "we
    agreed to whatever Zoho assumed" — see ``insight/terms.shifts``.
    """
    return {
        row.vendor_id: vendor_terms.Term(days=row.days, basis=row.basis)
        for row in session.scalars(
            select(models.VendorPaymentTerm).where(
                models.VendorPaymentTerm.organization_id == org)).all()
    }


def _open_bills(session: Session, org: str) -> list[vendor_terms.Bill]:
    """The bills a re-dating can move: attributable, and still owed.

    Scoped to bills with a balance for the same reason the fold is — a settled
    bill is not money that will move, and including it would let old documents
    drag a supplier's shift away from the one their open book actually needs.
    """
    rows = session.scalars(
        select(models.BillDoc).where(
            models.BillDoc.organization_id == org,
            models.BillDoc.vendor_id.is_not(None))).all()
    return [
        vendor_terms.Bill(vendor_id=b.vendor_id, document_date=b.date,
                          stated_due=b.due_date, amount=float(b.balance or 0))
        for b in rows if (b.balance or 0) > 0
    ]


def _bill_settlements(session: Session, org: str,
                      vendor_id: Optional[str] = None,
                      terms: Optional[dict[str, vendor_terms.Term]] = None,
                      ) -> tuple[list[payments.Settlement], int]:
    """Bill payment applications, and how many of them belong to nobody.

    The mirror of ``_settlements`` and deliberately the same grain, so both
    sides reach ``payments.build`` as the same kind of row. The count comes back
    beside the list because a bill payment can carry no vendor — money we
    genuinely sent, to a supplier the contact pull never returned — and dropping
    it silently would make the vendor list look shorter than the book is.

    **The due date is the agreed one where we have recorded an agreement.** This
    is what stops the correction being counted twice: if Zoho filed a bill under
    net-30 and the real term is net-45, then a payment made on day 40 is five
    days *early*, not ten days late. Measuring lateness against the ERP's date
    and then separately correcting that date in the projection would push the
    same fortnight into the schedule twice.
    """
    terms = terms if terms is not None else _agreed_terms(session, org)
    stmt = select(models.BillPaymentApplication).where(
        models.BillPaymentApplication.organization_id == org)
    if vendor_id:
        stmt = stmt.where(models.BillPaymentApplication.vendor_id == vendor_id)
    rows = session.scalars(stmt).all()

    def due(row: models.BillPaymentApplication) -> Optional[date]:
        term = terms.get(row.vendor_id or "")
        return term.due(row.bill_date) if term else row.bill_due_date

    return [
        payments.Settlement(
            party_id=row.vendor_id or "",
            document_ref=row.bill_external_ref,
            document_number=row.bill_number,
            document_date=row.bill_date,
            due_date=due(row),
            paid_on=row.paid_on,
            amount=float(row.amount_applied or 0),
        )
        for row in rows if row.vendor_id
    ], sum(1 for row in rows if not row.vendor_id)


@router.get("/payments")
def payment_behaviour(
        group: Optional[groups.ResolvedGroup] = Depends(group_scope.customer_group),
        principal: Principal = Depends(current_principal),
        session: Session = Depends(get_session)) -> dict:
    """How long customers take to pay. Receivables — no cost, so every role.

    The per-account list is the whole book for every role, unchanged. The
    per-salesperson roll-up beside it is scoped to the reader's own book when
    they are a salesperson — see ``_settlement_books`` — because that is the
    scope this router already applies to anything keyed by who owns an account.

    **``group`` narrows the settlements before they are built, not the rows
    after.** This screen's headline figures — the typical days to pay, the
    bands, the share settling late — are medians and proportions over the list
    ``payments.build`` is handed. Filtering its output would leave those
    describing the whole book under a chip naming a segment, which is the
    failure the group filter exists to avoid rather than one it may commit.
    """
    org, snapshot, th = _labels_only(session, principal)
    as_of = _as_of(snapshot) or clock.today(th.timezone)

    receipts = session.scalars(
        select(models.PaymentReceipt).where(
            models.PaymentReceipt.organization_id == org)).all()
    settled = _settlements(session, org)
    if group is not None:
        members = set(group.entity_ids)
        # ``party_id`` rather than a customer field: a Settlement is the same
        # shape on both sides of the book and names the role, which this call
        # site has to respect even though the party here is always a customer.
        settled = [s for s in settled if s.party_id in members]
        # The advance and unapplied counters below are receipt-level and carry
        # a customer, so they are narrowed with the same set rather than left
        # whole — two figures on one screen counted over different populations
        # is the thing being prevented.
        receipts = [r for r in receipts if r.customer_id in members]
    if not receipts and not settled:
        # Not "no sales history": the sales may be entirely there, and what is
        # missing is a payment against them.
        return _no_data(th, "payment behaviour",
                        missing="customer payment", group=group,
                        synced=_books_have_sales(session, org))

    result = payments.build(
        settled, snapshot.customer_names, as_of,
        advances=sum(1 for r in receipts if r.is_advance),
        unapplied_total=float(sum(r.unapplied_amount or 0 for r in receipts)))
    # How slowly they pay, beside how far past their line they are. Two facts
    # about one account that used to live on two screens: "69 days typical" is
    # an observation, and "₹8 lakh over the limit we gave them" is what makes it
    # a decision. Joined onto the row rather than listed again — the full list,
    # including accounts that have never settled anything, is `/credit`, and a
    # second copy of it here would be a second answer to one question.
    _annotate_with_credit(session, org, result.get("customers") or [])
    # Who pays slowly is a list of names to act on, and two accounts sharing a
    # name across two books are two different conversations with two different
    # people. Same projection as every other list.
    companies = Companies(session, org)
    companies.stamp(result.get("customers") or [],
                    index_of(session, org, models.Customer), by="customer_id")
    result["sources_differ"] = companies.count > 1
    # What each credit status means, so the row can be read without the reader
    # inferring a rule nobody stated.
    result["credit_statuses"] = credit.STATUSES
    # The same settlements, one level up: whose book the slow money is in. A
    # per-account list answers "who do I call"; this answers "whose terms are
    # not holding", which is a different conversation with a different person.
    result["by_owner"] = _settlement_books(session, principal, settled)
    return _envelope(
        result, th=th, group=group_scope.ref(group),
        empty_reason=(None if result["customers"] else
                      (group_scope.empty_note(group, "settled invoice")
                       or "Payments have synced, but none of them is applied to "
                          "an invoice yet — so there is no invoice date to "
                          "measure from. Advances are counted separately above.")))


@router.get("/payables")
def payable_behaviour(group: Optional[groups.ResolvedGroup] =
                      Depends(group_scope.vendor_group),
                      principal: Principal = Depends(require_manager_or_owner),
                      session: Session = Depends(get_session)) -> dict:
    """How long *we* take to pay, per supplier. Manager and above.

    Scoped like ``/supply`` rather than like ``/payments``, and the asymmetry is
    the rule this router already applies rather than a new one: what we owe a
    supplier is purchase cost by another name, and the platform does not put
    cost in front of a salesperson. Which customers pay us slowly is a call
    list; which suppliers we are stringing along is a commercial position.

    Computed by the same code as the receivable side — see ``insight/payments``
    for why there is one module and not two — with the vocabulary and the prose
    switched by ``payments.PAYABLE``.

    ``?group=`` narrows to a set of vendors, and it narrows the settlements
    rather than the vendor list that comes back. The headline here is a *median*
    days-to-pay and the bands below it are proportions, both taken over the
    settlements handed to ``payments.build`` — trim the rows afterwards and
    those two figures go on describing the whole book under a chip naming the
    import principals.
    """
    org, _snapshot, th = _labels_only(session, principal)
    as_of = clock.today(th.timezone)

    vendors = {v.vendor_id: v for v in session.scalars(
        select(models.Vendor).where(models.Vendor.organization_id == org)).all()}
    agreed = _agreed_terms(session, org)
    settled, unattributed = _bill_settlements(session, org, terms=agreed)
    made = session.scalars(
        select(models.VendorPaymentDoc).where(
            models.VendorPaymentDoc.organization_id == org)).all()
    if not made and not settled:
        return _no_data(th, "payment behaviour towards suppliers",
                        missing="supplier payment",
                        synced=_books_have_sales(session, org), group=group)
    if group is not None:
        keep = set(group.entity_ids)
        vendors = {vid: v for vid, v in vendors.items() if vid in keep}
        settled = [s for s in settled if s.party_id in keep]

    result = payments.build(
        settled, {vid: v.name for vid, v in vendors.items()}, as_of,
        side=payments.PAYABLE,
        # The term to be judged against: ours where we recorded one, the ERP's
        # otherwise. This is the comparison the screen exists for, and it needs
        # both numbers — a measured median alone cannot be late.
        terms={vid: vendor_terms.effective_days(agreed.get(vid),
                                                v.payment_terms_days)
               for vid, v in vendors.items()},
        unattributed=unattributed)
    # Which of those terms is an agreement somebody typed and which is what
    # Zoho happened to hold. Without this the screen would present a number
    # from the nearest dropdown entry as though it had been negotiated.
    for row in result.get("vendors") or []:
        term = agreed.get(str(row.get("vendor_id")))
        row["terms_agreed"] = term is not None
        row["terms_basis"] = term.basis if term else vendor_terms.NET
        row["zoho_terms_days"] = (
            vendors[row["vendor_id"]].payment_terms_days
            if row["vendor_id"] in vendors else None)
    companies = Companies(session, org)
    companies.stamp(result.get("vendors") or [],
                    index_of(session, org, models.Vendor), by="vendor_id")
    result["sources_differ"] = companies.count > 1
    result["bases"] = vendor_terms.BASIS_LABELS
    return _envelope(
        result, th=th, group=group_scope.ref(group),
        empty_reason=(None if result["vendors"] else
                      (group_scope.empty_note(group, "settled bill")
                       or "Payments out have synced, but none of them is "
                          "applied to a bill yet — so there is no bill date to "
                          "measure from. A sync run before bill breakdowns "
                          "were read will fill this in on its next pass.")))


@router.get("/customer-financing")
def customer_financing(principal: Principal = Depends(require_manager_or_owner),
                       session: Session = Depends(get_session)) -> dict:
    """What each customer earns after the cost of waiting to be paid.

    Manager and above, scoped like ``/payables`` and ``/quote-pricing``, and
    here the reason is not an analogy: this screen is margin by construction.
    Every row is gross profit minus a rupee charge levied at the organization's
    cost of capital, and both halves are RESTRICTED — remove them and there is
    nothing left but a days-to-pay column ``/payments`` already serves at every
    role. So the endpoint refuses rather than serving an emptied version of
    itself, which is the same call ``/cash-cycle`` makes.

    The join itself is ``insight/financing``; nothing is computed here. The two
    reads are the persisted metric rows and the same payment applications
    ``/payments`` measures, so neither half is recomputed for this screen.
    """
    org, snapshot, th = _labels_only(session, principal)
    as_of = clock.today(th.timezone)

    metrics = session.scalars(
        select(models.CustomerItemMetric).where(
            models.CustomerItemMetric.organization_id == org)).all()
    if not metrics:
        return _no_data(th, "profitability after financing cost",
                        missing="customer metrics",
                        synced=_books_have_sales(session, org))

    result = financing.build(
        metrics=metrics, settlements=_settlements(session, org),
        names=snapshot.customer_names, as_of=as_of, thresholds=th)
    # Two different empty states, and conflating them is the mistake `_no_data`
    # was split to stop: an unset rate is one person typing one number, and a
    # thin book is nothing anybody can do today.
    if not result["rate_set"]:
        empty = ("No annual cost of capital is set, so nothing here can be "
                 "computed. Set it in Settings — the reading refuses rather "
                 "than charging receivables at a rate nobody chose.")
    elif not result["measurable"]:
        empty = ("Customer metrics have been computed, but no account has both "
                 "a margin and a settled payment history inside the window, so "
                 "there is nothing to charge financing against yet.")
    else:
        empty = None
    return _envelope(result, th=th, empty_reason=empty)


def _last_days_to_pay(settled: list[payments.Settlement]) -> dict[str, int]:
    """Each invoice's days-to-pay at the moment it was finally settled.

    Read from ``payments.Settlement``, never recomputed — that property is the
    one owner of "paid on, minus the invoice date" and a second subtraction here
    is how this screen and ``/payments`` would start disagreeing about one
    invoice.

    The *latest* application, because an invoice settled in three instalments is
    not paid until the last one lands. Taking the first would report the day the
    customer started paying as the day the cash arrived.
    """
    latest: dict[str, payments.Settlement] = {}
    for s in settled:
        held = latest.get(s.document_ref)
        if held is None or s.paid_on > held.paid_on:
            latest[s.document_ref] = s
    return {ref: s.days_to_pay for ref, s in latest.items()}


def _order_dates(session: Session, org: str) -> dict[str, date]:
    """Every sales order this platform holds, by the id its ERP gave it."""
    return {
        row.external_ref: row.date
        for row in session.scalars(
            select(models.SalesOrderDoc).where(
                models.SalesOrderDoc.organization_id == org)).all()
    }


def _cycles(session: Session, org: str,
            names: dict[str, str]) -> list[order_to_cash.Cycle]:
    """Every invoice, with its orders joined on and its settlement read off.

    Assembled here rather than in ``commercial/`` because it is four indexed
    reads and a join; the module it feeds does the measuring and touches no
    session, which is the split every other view in this router uses.
    """
    links: dict[str, list[models.InvoiceSalesOrderLink]] = {}
    for link in session.scalars(
            select(models.InvoiceSalesOrderLink).where(
                models.InvoiceSalesOrderLink.organization_id == org)).all():
        links.setdefault(link.invoice_external_ref, []).append(link)

    orders = _order_dates(session, org)
    paid = _last_days_to_pay(_settlements(session, org))

    out: list[order_to_cash.Cycle] = []
    for inv in session.scalars(
            select(models.InvoiceDoc).where(
                models.InvoiceDoc.organization_id == org)).all():
        mine = links.get(inv.external_ref, [])
        dated = [orders[link.sales_order_external_ref] for link in mine
                 if link.sales_order_external_ref in orders]
        out.append(order_to_cash.Cycle(
            invoice_ref=inv.external_ref,
            invoice_number=inv.number,
            customer_id=inv.customer_id,
            customer_label=(names.get(inv.customer_id or "")
                            or inv.customer_id or "Unattributed"),
            invoice_date=inv.date,
            # The earliest of them, per the module's stated rule — never the
            # one Zoho flagged primary.
            order_date=(min(dated) if dated else None),
            orders_linked=len(mine),
            order_numbers=tuple(
                link.sales_order_number or link.sales_order_external_ref
                for link in mine),
            days_to_pay=paid.get(inv.external_ref),
            # `None` stays `None`: an invoice whose source states no balance
            # cannot be called settled, and 0 would say it was collected.
            outstanding=(None if inv.balance is None else inv.balance > 0),
        ))
    return out


@router.get("/order-to-cash")
def order_to_cash_cycle(principal: Principal = Depends(current_principal),
                        session: Session = Depends(get_session)) -> dict:
    """How long an order takes to become cash, split into whose wait it is.

    Dates and day counts only — no cost, no price, no margin — so every role
    sees it, on the same rule ``/payments`` follows.
    """
    org, snapshot, th = _labels_only(session, principal)
    as_of = _as_of(snapshot) or clock.today(th.timezone)

    rows = _cycles(session, org, snapshot.customer_names)
    if not rows:
        return _no_data(th, "the order-to-cash cycle", missing="invoice",
                        synced=_books_have_sales(session, org))

    result = order_to_cash.build(rows, as_of)
    # Two accounts sharing a name across two books are two conversations. Same
    # projection every other list in this router uses.
    companies = Companies(session, org)
    companies.stamp(result.get("invoices") or [],
                    index_of(session, org, models.Customer), by="customer_id")
    result["sources_differ"] = companies.count > 1
    return _envelope(
        result, th=th,
        empty_reason=(None if result["coverage"]["with_order"] else
                      "Invoices have synced, but none of them names a sales "
                      "order — so the order-to-invoice half of the cycle cannot "
                      "be measured. A sync run before invoice order references "
                      "were read will fill this in on its next pass."))


# ── quotes: what was won, what was lost, and whether price is the reason ────
#
# Two endpoints, split exactly the way ``/payments`` and ``/payables`` are, and
# for the same reason rather than a new one. A win rate carries no cost — how
# often this customer says yes is a fact about a relationship a salesperson
# owns, and they see their own. Where a losing price sat against the price that
# wins, and what margin the two carry, is commercial position: it compares one
# customer's price with another's, which is the thing a salesperson is not
# given anywhere else in this router either.


#: Answered, and still in flight. Named rather than written inline twice: the
#: screen shows both lists and they must not disagree about which is which.
_DECIDED = ("WON", "LOST")
_AWAITING = ("DRAFT", "SENT")


def _assigned_customer_ids(session: Session,
                           principal: Principal) -> Optional[frozenset[str]]:
    """The accounts this principal is narrowed to, or ``None`` for the book.

    ``None`` and an empty set are different answers and the caller must be able
    to tell them apart: ``None`` is "no narrowing applies", an empty set is "a
    salesperson who holds no accounts", and collapsing the second into the first
    would hand them the whole book. Both quote reads below take the same set for
    the same reason ``_scoped_outcomes`` states — a count taken outside the
    scope leaks the size of a book the reader cannot see.

    The ids come from ``_customers_in_scope``, which resolves ownership through
    ``commercial/ownership`` — not from a filter on ``Customer.assigned_user_id``,
    which is what this used to do and what every screen that reads that column
    directly gets wrong. ``assigned_user_id`` is Zoho's derived answer, rewritten
    by ``_sync_assignments`` from the salesperson on the last invoice; a manager
    handing an account over writes a ``CustomerAccountOwner`` row that beats it.
    Reading the column alone therefore hides a reassigned account from the person
    it was given to and leaves it visible to the person it was taken from —
    verbatim the failure ``authz.can_view_customer`` says the ownership rule
    exists to prevent, and two disagreeing answers to "whose book is this" in one
    file.
    """
    if not principal.is_salesperson:
        return None
    customers, _owners = _customers_in_scope(session, principal)
    return frozenset(c.customer_id for c in customers)


def _scoped_outcomes(session: Session, org: str, principal: Principal,
                     statuses: tuple[str, ...],
                     group: Optional[groups.ResolvedGroup] = None,
                     ) -> list[models.QuoteOutcome]:
    """Every quote in these states this principal may see, and nothing else.

    A salesperson is narrowed to their own accounts, the same rule
    ``/api/v1/accounts`` and ``_require_visible_customer`` apply — a win rate is
    theirs to see, but the book's is not, and an unscoped list here would be a
    way around the account scoping everywhere else. The scope is applied here
    rather than at each caller for the same reason: a count taken outside it
    leaks the size of the book a salesperson cannot see.

    Quotes whose customer never resolved are included when *they* recorded the
    outcome. Those are usually a walk-in or a name typed slightly differently,
    and dropping them would quietly remove a salesperson's own losses from
    their own denominator.

    ``group`` narrows further, never wider: it is a second ``where`` on the same
    query, so it can only remove rows the visibility clause already allowed. It
    also removes the unattributed quotes above — deliberately. A quote with no
    customer on it belongs to no set of customers, and counting it inside one
    would put a walk-in in the aerospace book's denominator.
    """
    stmt = select(models.QuoteOutcome).where(
        models.QuoteOutcome.organization_id == org,
        models.QuoteOutcome.status.in_(statuses))
    mine = _assigned_customer_ids(session, principal)
    if mine is not None:
        stmt = stmt.where(
            models.QuoteOutcome.customer_id.in_(mine)
            | (models.QuoteOutcome.customer_id.is_(None)
               & (models.QuoteOutcome.updated_by_user_id == principal.user_id)))
    if group is not None:
        stmt = stmt.where(
            models.QuoteOutcome.customer_id.in_(list(group.entity_ids)))
    return list(session.scalars(stmt).all())


def _line_value(row: models.QuoteDecision) -> Decimal:
    """What this line was quoted at, in money.

    ``line_revenue`` where the engine computed one; quantity × price otherwise.
    A line with neither is worth zero to this sum and is counted nowhere else,
    which is correct: it is a line nobody put a price on.
    """
    if row.line_revenue is not None:
        return Decimal(row.line_revenue)
    if row.quoted_unit_price is None:
        return Decimal("0")
    return Decimal(row.quantity or 0) * Decimal(row.quoted_unit_price)


def _decided_quotes(decided: list[quote_service.OutcomeOfRecord],
                    lines_by_quote: dict[str, list[models.QuoteDecision]],
                    customer_names: dict[str, str],
                    principal_of: dict[str, str],
                    line_of: dict[str, str],
                    erp_values: Optional[dict[str, tuple[Decimal, int]]] = None,
                    numbers: Optional[dict[str, str]] = None,
                    ) -> list[outcomes_view.DecidedQuote]:
    """Decided quotes and their priced lines, as the grain the view computes on.

    A quote with no snapshot behind it is skipped rather than counted at zero.
    That is a quote somebody marked won or lost without ever recording what it
    was priced at — real, and it belongs in a data-quality note rather than in a
    denominator where it would drag every value figure down. The one exception
    is a quote the ERP holds priced lines for — whoever decided it, the ERP
    or a person recording an ERP-raised quote from the worklist: Σ of those
    line amounts (``_erp_line_values`` — pre-tax, the grain ``line_revenue``
    is) is what was put in front of the customer, so it counts at that value,
    with no margin — a number nobody here priced cannot carry one. (The
    wallet's lost asks still value from snapshots alone; that asymmetry is
    recorded in the plan rather than papered over here.)

    Which way a quote went, when, and why come off the outcome of record, never
    off the row alone: a row still reading SENT whose document the ERP marked
    accepted is a win here, source ERP. A quote raised and decided in the ERP
    has no row at all, and its document names the customer instead.
    """
    out = []
    for rec in decided:
        if rec.decided_on is None:
            continue
        row = rec.human
        party = row if row is not None else rec.erp
        quote_id = row.quote_id if row is not None else None
        lines = lines_by_quote.get(quote_id or "") or []
        line_count = len(lines)
        if lines:
            value = sum((_line_value(ln) for ln in lines), Decimal("0"))
            # Only a fully-costed quote carries a profit. See ``DecidedQuote``.
            profits = [ln.gross_profit for ln in lines]
            gross_profit = (sum((Decimal(p) for p in profits), Decimal("0"))
                            if all(p is not None for p in profits) else None)
        elif rec.erp is not None and (erp_values or {}).get(rec.erp.quote_document_id) is not None:
            (value, line_count), gross_profit = erp_values[rec.erp.quote_document_id], None
        else:
            continue
        won = rec.status is QuoteOutcomeStatus.WON
        out.append(outcomes_view.DecidedQuote(
            quote_id=quote_id,
            # Readable: the number the quote goes by (``_quote_numbers``), or the
            # ERP's own for a quote it raised, which is what a person can search
            # for in their own book.
            reference=((numbers or {}).get(quote_id or "")
                       or quote_id
                       or (rec.erp.number or rec.erp.external_ref if rec.erp else None)
                       or row.quote_document_ref
                       or row.quote_outcome_id),
            # Unique: an ERP quote number is a per-company sequence, so two
            # connected books both issue ``EST-1041`` and keying the grid on the
            # number puts two different quotes under one id — the same defect
            # the null ``quote_id`` caused, one level up. The company qualifies
            # it, exactly as it qualifies every other pointer on this branch,
            # and ``quote_outcome_id`` is the last resort so it cannot be blank.
            row_id=(quote_id
                    or (f"{rec.erp.connection_id}:{rec.erp.external_ref}"
                        if rec.erp else None)
                    or row.quote_outcome_id),
            customer_id=party.customer_id or "",
            customer_label=(customer_names.get(party.customer_id or "")
                            or party.customer_ref or "Unattributed"),
            won=won,
            ever_sent=rec.ever_sent,
            loss_reason=("" if won
                         else (rec.loss_reason or LOSS_REASON_NOT_RECORDED)),
            decided_on=rec.decided_on,
            lines=line_count,
            value=value,
            gross_profit=gross_profit,
            source=rec.source.value if rec.source else "",
            principals=tuple(sorted({principal_of[ln.product_id]
                                     for ln in lines
                                     if ln.product_id in principal_of})),
            product_lines=tuple(sorted({line_of[ln.product_id]
                                        for ln in lines
                                        if ln.product_id in line_of})),
            # Passed through exactly as recorded. The grouping and the display
            # form are the view's job — normalising on the way in would leave
            # the router owning half of a rule stated in ``competitor_key``,
            # and a won quote carrying a winner's name would be a fact about
            # nobody, so it is dropped here rather than filtered downstream.
            lost_to=("" if won else (rec.lost_to or "")),
        ))
    return out


def _priced_lines(decided: list[quote_service.OutcomeOfRecord],
                  lines_by_quote: dict[str, list[models.QuoteDecision]],
                  product_names: dict[str, str],
                  paid_before: dict[tuple[str, str], Decimal],
                  ) -> list[outcomes_view.PricedLine]:
    """The per-line grain the price comparison needs, and nothing else.

    Separate from ``_decided_quotes`` because it is a different question at a
    different grain: how often we win is counted per quote, what we quoted is
    observed per line. Folding both into one loader would put the line grain in
    front of the win rate, which is the mistake the module docstring exists to
    prevent.

    Won or lost is the outcome of record, as it is one function up. The row's
    own status still reads SENT on a quote the customer accepted in the ERP, and
    reading it filed those winning prices among the losing ones. A quote with no
    row here has no priced snapshot either, so it adds no line.
    """
    out = []
    for rec in decided:
        row = rec.human
        if row is None:
            continue
        won = rec.status is QuoteOutcomeStatus.WON
        for line in lines_by_quote.get(row.quote_id) or []:
            if not line.product_id or line.quoted_unit_price is None:
                continue
            out.append(outcomes_view.PricedLine(
                quote_id=row.quote_id,
                product_id=line.product_id,
                product_label=product_names.get(line.product_id,
                                                line.product_ref or line.product_id),
                quantity_band=line.quantity_band or "",
                unit_price=Decimal(line.quoted_unit_price),
                won=won,
                customer_id=row.customer_id or "",
                customer_paid=paid_before.get(
                    (row.customer_id or "", line.product_id)),
            ))
    return out


def _quote_facets(session: Session, org: str, th):
    """product_id → principal, and product_id → line of the business.

    Both resolved through the one place each already lives, so this screen and
    the mix grid cannot disagree about whose product an item is or what kind of
    thing it is.
    """
    principal_of = _principal_of_product(session, org)
    vendor_of = _principal_ids(principal_of)
    lines_of = _category_of(session, org, th, vendor_of)
    return (principals.names_of(principal_of, _vendor_names(session, org)),
            vendor_of,
            {pid: r.category for pid, r in lines_of.items() if r.known})


@dataclass
class _QuoteEvidence:
    """What both quote endpoints load before they diverge.

    Extracted after a duplicate scan flagged the six-line preamble in both:
    the scoping rule, which snapshot each line belongs to, and which of them are
    the latest — three things that must be identical on the two screens or the
    win rate and the price analysis will disagree about the same quote.
    """

    org: str
    snapshot: Any
    th: Any
    as_of: date
    #: The outcome of record for every decided quote — the one answer
    #: ``quote_service.decide`` gives, which is what sorts a quote into this or
    #: into ``awaiting``. Quotes only the ERP holds are in here too.
    decided: list[quote_service.OutcomeOfRecord]
    awaiting: list[models.QuoteOutcome]
    lines_by_quote: dict[str, list[models.QuoteDecision]]
    #: What each quote made here is called. See ``_quote_numbers``.
    numbers: dict[str, str]
    principal_names: dict[str, str]
    quotes: list[outcomes_view.DecidedQuote]
    #: The accounts the ERP's own quotes were narrowed to, ``None`` for the book.
    erp_customer_ids: Optional[frozenset[str]] = None


def _records_of(session: Session, org: str,
                rows: list[models.QuoteOutcome],
                ) -> dict[str, quote_service.OutcomeOfRecord]:
    """The outcome of record for each human row, keyed by the row's own id —
    ``quote_service.records_for_rows``, which joins a platform quote's row
    through its newest confirmed document and an ERP-raised quote's row
    through the reference it names. One name here so both readers in this
    file ask the same function."""
    return quote_service.records_for_rows(session, org, rows)


def _quote_numbers(session: Session, org: str,
                   rows: list[models.QuoteOutcome],
                   records: dict[str, quote_service.OutcomeOfRecord],
                   ) -> dict[str, str]:
    """What a person calls each quote made here, keyed by its id.

    The number on the document in the books where there is one, since that is
    what the customer quotes back, else the workspace's own ``QB-0001``. A quote
    neither knows is left out and goes by its id.
    """
    ids = {r.quote_id for r in rows if r.quote_id}
    if not ids:
        return {}
    drafts = {quote_id: number for quote_id, number in session.execute(
        select(models.QuoteDraft.quote_id, models.QuoteDraft.number)
        .where(models.QuoteDraft.organization_id == org,
               models.QuoteDraft.quote_id.in_(ids)))}
    in_books = {r.quote_id: records[r.quote_outcome_id].erp.number for r in rows
                if r.quote_id and records[r.quote_outcome_id].erp is not None}
    return {qid: name for qid in ids
            if (name := in_books.get(qid) or drafts.get(qid))}


def _erp_line_values(session: Session, org: str, docs: list[models.QuoteDoc],
                     ) -> dict[str, tuple[Decimal, int]]:
    """Σ of each ERP document's *priced* line amounts and how many there are,
    keyed by its id.

    The value a decided quote counts at when this platform holds no snapshot
    for it. Pre-tax line amounts, summed — the same grain as ``line_revenue``
    on a snapshot — never the header's ``total``, which is the ERP's
    tax-inclusive figure for the whole document and would sit beside pre-tax
    revenue in one sum. A line the ERP never priced is left out, never added
    as zero; a document with no priced line at all has no value here and
    stays out of every sum, counted as unpriced.
    """
    refs = {d.external_ref for d in docs}
    if not refs:
        return {}
    by_key: dict[tuple[str, Optional[str]], list[str]] = defaultdict(list)
    for d in docs:
        by_key[(d.external_ref, d.connection_id)].append(d.quote_document_id)
    out: dict[str, tuple[Decimal, int]] = {}
    for ref, connection_id, amount, priced in session.execute(
            select(models.ErpQuoteLine.quote_ref, models.ErpQuoteLine.connection_id,
                   func.sum(models.ErpQuoteLine.amount), func.count())
            .where(models.ErpQuoteLine.organization_id == org,
                   models.ErpQuoteLine.quote_ref.in_(refs),
                   models.ErpQuoteLine.amount.is_not(None))
            .group_by(models.ErpQuoteLine.quote_ref,
                      models.ErpQuoteLine.connection_id)):
        for quote_document_id in by_key.get((ref, connection_id), ()):
            out[quote_document_id] = (Decimal(str(amount)), priced)
    return out


def _quote_evidence(session: Session, principal: Principal,
                    group: Optional[groups.ResolvedGroup] = None,
                    ) -> _QuoteEvidence:
    org, snapshot, th = _labels_only(session, principal)
    # One read of every row this reader may see, then the outcome of record
    # sorts them: a quote the ERP marked accepted is decided here too, not
    # "awaiting an answer" on this screen and won on the ERP tab.
    rows = _scoped_outcomes(session, org, principal, _DECIDED + _AWAITING, group)
    records = _records_of(session, org, rows)
    awaiting = [r for r in rows if not records[r.quote_outcome_id].decided]
    lines_by_quote = quote_service.lines_as_sent(
        session, org, [r.quote_id for r in rows])
    # And the quotes raised and decided in the ERP, which have no row to read.
    # Narrowed as ``_scoped_outcomes`` narrows: the reader's accounts, then the
    # group, each only ever removing.
    scope = _assigned_customer_ids(session, principal)
    if group is not None:
        members = frozenset(group.entity_ids)
        scope = members if scope is None else scope & members
    decided = [records[r.quote_outcome_id] for r in rows
               if records[r.quote_outcome_id].decided]
    decided += quote_book_view.decided_only_in_the_erp(session, org,
                                                       customer_ids=scope)
    principal_names, principal_of, line_of = _quote_facets(session, org, th)
    # The ERP's priced lines, for the decided quotes this platform never
    # snapshotted — one query, only for the rows that need it.
    erp_values = _erp_line_values(session, org, [
        rec.erp for rec in decided if rec.erp is not None
        and not (rec.human and lines_by_quote.get(rec.human.quote_id or ""))])
    numbers = _quote_numbers(session, org, rows, records)
    return _QuoteEvidence(
        org=org, snapshot=snapshot, th=th, as_of=clock.today(th.timezone),
        decided=decided, awaiting=awaiting, lines_by_quote=lines_by_quote,
        numbers=numbers, principal_names=principal_names,
        quotes=_decided_quotes(decided, lines_by_quote, snapshot.customer_names,
                               principal_of, line_of, erp_values, numbers),
        erp_customer_ids=scope)


@router.get("/quote-outcomes")
def quote_outcomes(months: int = Query(12, ge=1, le=36),
                   group: Optional[groups.ResolvedGroup] =
                   Depends(group_scope.customer_group),
                   principal: Principal = Depends(current_principal),
                   session: Session = Depends(get_session)) -> dict:
    """How often quotes are won, sliced the ways this business asks.

    Every role. Nothing in the response is derived from cost: counts, rates,
    quoted values, the loss mix and the competitor rollup beside it. The margin
    behind those losses is the other endpoint.

    The competitor half is here rather than there on purpose. Who is taking the
    business is a name, a count of lost quotes and the value that went with
    them — the same class of fact as a win rate, and nothing in it can be
    inverted into what we paid for anything. What it costs us to lose those
    quotes is a different question and stays behind ``/quote-pricing``.

    ``?group=`` narrows to a set of customers, and it bounds the quotes rather
    than the rows that come back — a win rate is a ratio, and one computed over
    the book and listed beside a segment's quotes is a number about neither.
    ``/quote-pricing`` takes the same parameter because it is the panel *below
    this one on the same page*: half a page scoped is two answers on one screen.
    """
    ev = _quote_evidence(session, principal, group)
    org, snapshot, th, as_of = ev.org, ev.snapshot, ev.th, ev.as_of
    awaiting, lines_by_quote, quotes = ev.awaiting, ev.lines_by_quote, ev.quotes

    result = outcomes_view.build(
        quotes, as_of=as_of,
        customer_names=snapshot.customer_names,
        principal_names=ev.principal_names,
        product_line_names={c: cat.LABELS[c] for c in cat.ORDER},
        months=months, open_quotes=len(awaiting))
    # The quotes still waiting for an answer, so the screen that reads the win
    # rate is also the screen an outcome is recorded on. Kept out of every
    # figure above — a quote nobody has answered is not a loss.
    result["awaiting"] = [
        {
            "quote_id": row.quote_id,
            "reference": ev.numbers.get(row.quote_id or "") or row.quote_id,
            "customer_id": row.customer_id,
            "customer_label": (snapshot.customer_names.get(row.customer_id or "")
                               or row.customer_ref or "Unattributed"),
            "status": row.status,
            "sent_at": row.sent_at.isoformat() if row.sent_at else None,
            "lines": len(lines_by_quote.get(row.quote_id) or []),
            "value": float(sum((_line_value(ln) for ln
                                in lines_by_quote.get(row.quote_id) or []),
                               Decimal("0"))),
            # Through ``quote_service`` rather than off the table directly:
            # a DRAFT row naming an ERP document may be recorded WON, and a
            # button list that did not know that would offer Lost and not Won
            # for a quote the API accepts either way.
            "allowed_next": sorted(
                s.value for s in quote_service.allowed_transitions(
                    QuoteOutcomeStatus(row.status),
                    names_erp_document=bool(row.quote_document_ref))),
        }
        for row in sorted(awaiting, key=lambda r: r.updated_at, reverse=True)
    ]
    # Two books can hold a customer of the same name, and two quotes to "the
    # same" account are then two different conversations. Same projection as
    # every other list in this router.
    companies = Companies(session, org)
    companies.stamp(result["customers"],
                    index_of(session, org, models.Customer), by="key")
    result["sources_differ"] = companies.count > 1
    #: Quotes decided without a priced snapshot behind them — real, and named
    #: rather than silently absent from the counts above.
    result["unpriced_quotes"] = len(ev.decided) - len(quotes)
    #: Of the quotes counted, the ones the ERP decided rather than a person:
    #: the customer accepted or declined the document there and nobody here
    #: recorded why. Real decisions, counted — and named, because a loss with
    #: no reason is one the loss mix cannot learn from.
    result["erp_decided_quotes"] = sum(1 for q in quotes if q.source == "ERP")
    #: Quotes in the books nobody has said the end of — the Unanswered list, in
    #: this reader's scope. In neither count above, and named because the books
    #: record a win far more readily than a loss: a rate with none of these
    #: beside it reads as complete when it is not.
    result["unanswered_in_books"] = len(unrecorded_view.build(
        session, org, as_of=as_of, customer_names=snapshot.customer_names,
        customer_ids=ev.erp_customer_ids))
    return _envelope(
        result, th=th, group=group_scope.ref(group),
        empty_reason=(None if quotes else
                      (group_scope.empty_note(group, "decided quote")
                       or "No quote has been marked won or lost yet. Record an "
                          "outcome on a quote and its result appears here — a "
                          "win rate is not computed until "
                          f"{outcomes_view.MIN_DECIDED_QUOTES} quotes have "
                          "been decided.")))


@router.get("/quote-pricing")
def quote_pricing(group: Optional[groups.ResolvedGroup] =
                  Depends(group_scope.customer_group),
                  principal: Principal = Depends(require_manager_or_owner),
                  session: Session = Depends(get_session)) -> dict:
    """Where a losing price sat, against what wins and against what they paid.

    Manager and above, and scoped that way for the reason ``/payables`` is:
    this compares one customer's price against another's and reads the margin
    behind both. A win rate is a fact about a relationship; where the margin
    sits on the ones we lose is a commercial position.

    Empty is a legitimate answer here and a common one. Most products will not
    have been quoted often enough on both sides to compare, and a book with a
    thin quote history produces nothing at all — which is the honest reply to
    "are we losing on price" when the evidence cannot say.

    ``?group=`` for the reason ``/quote-outcomes`` takes it: this is the panel
    below that one on the same page, and a page-level scope that reached one of
    them would be a control that looked applied to both.
    """
    ev = _quote_evidence(session, principal, group)

    # What each customer has historically paid, from the metrics layer that
    # already computes it. Recomputing a price history here would be a second
    # answer to a question ``commercial/metrics`` has one answer to.
    paid_before = {
        (row.customer_id, row.product_id): Decimal(row.current_sell_price)
        for row in session.scalars(metric_scope.metrics_for(
            ev.org,
            customers=group.entity_ids if group is not None else None)).all()
        if row.current_sell_price is not None
    }

    lines = _priced_lines(ev.decided, ev.lines_by_quote,
                          ev.snapshot.product_names, paid_before)

    result = outcomes_view.pricing(ev.quotes, lines, as_of=ev.as_of)
    return _envelope(
        result, th=ev.th, group=group_scope.ref(group),
        empty_reason=(None if result["comparisons"] else
                      group_scope.empty_note(group, "decided quote") or
                      "No product has been quoted often enough on both sides to "
                      "compare: a comparison needs "
                      f"{outcomes_view.MIN_PRICE_OBSERVATIONS} won and "
                      f"{outcomes_view.MIN_PRICE_OBSERVATIONS} lost quotes of "
                      "the same item at the same quantity band. The margin "
                      "figures above are computed over every fully-costed "
                      "quote and do not need that."))


@router.get("/unrecorded-quotes")
def unrecorded_quotes(limit: int = Query(50, ge=1, le=500),
                      principal: Principal = Depends(current_principal),
                      session: Session = Depends(get_session)) -> dict:
    """The quotes the ERP holds no outcome for, in the order worth asking about.

    Every role, and for the same reason ``/quote-outcomes`` is: nothing in the
    response is derived from cost. ``value`` is each quote's own selling total —
    the number that went to the customer — and the rest is dates, the ERP's own
    status word and counts of them. A salesperson is narrowed to their own
    accounts by the same rule the win rate applies.

    Thin, by rule. The grouping, the ranking and every count come from
    ``commercial/insight/unrecorded``; this maps the query parameter, applies
    role scope and slices the page. The slice is here rather than there on
    purpose: ``totals`` is taken over the whole list, so the headline says how
    big the pile is and ``listed`` says how much of it is on the page.

    ``/quote-outcomes`` answers "how often do we win"; this answers "which of
    the ones nobody wrote down is worth a person's afternoon". They are separate
    endpoints because the first is a rate over answered quotes and this is a
    worklist over unanswered ones, and folding the second into the first would
    put a two-hundred-row list inside a summary.
    """
    org, snapshot, th = _labels_only(session, principal)
    as_of = clock.today(th.timezone)
    rows = unrecorded_view.build(
        session, org, as_of=as_of,
        customer_names=snapshot.customer_names,
        customer_ids=_assigned_customer_ids(session, principal))

    result = dict(unrecorded_view.totals(rows))
    result["quotes"] = [row.to_dict() for row in rows[:limit]]
    result["listed"] = len(result["quotes"])
    result["as_of"] = as_of.isoformat()
    #: The order the list is in, published so a reader can recompute it rather
    #: than infer it. See the module docstring for why it is a lexicographic
    #: sort over two named quantities and not a score.
    result["group_order"] = list(unrecorded_view.GROUP_ORDER)
    return _envelope(
        result, th=th,
        empty_reason=(None if rows else
                      "Every quote this book holds has an outcome the ERP "
                      "recorded, or no quotes have been synced yet. This list "
                      "is the ones with neither a win nor a loss against them — "
                      "silence, which is never read as a loss."))


@router.get("/quote-book")
def quote_book_list(limit: int = Query(200, ge=1, le=1000),
                    principal: Principal = Depends(current_principal),
                    session: Session = Depends(get_session)) -> dict:
    """Every quote the ERP raised, newest first.

    The plain listing ``erp_quotes`` did not have. ``/unrecorded-quotes`` next
    door filters to ``outcome == UNRECORDED``, and it was the only reader — so a
    book whose quotes the ERP had mostly marked accepted or invoiced synced
    correctly and showed up nowhere, and somebody who had just connected their
    books read that as a broken sync.

    Every role, for the reason ``/unrecorded-quotes`` is: nothing here is
    derived from cost. ``value`` is each quote's own selling total, and the rest
    is dates, the ERP's own status word and the outcome read off it. A
    salesperson is narrowed to their own accounts by the same rule, and is sent
    a field the ERP's administrator added only where an owner has said they may
    be (``erp_fields``): nothing else here could be a cost, and one of those can.

    Thin, by rule. The read, the ordering and the counts are
    ``commercial/insight/quote_book``; this maps the page size, applies role
    scope and slices. The slice is here rather than there so ``totals`` is taken
    over the whole book and the headline can say how much of it is not on the
    page.
    """
    org, snapshot, th = _labels_only(session, principal)
    companies = Companies(session, org)
    rows = quote_book_view.build(
        session, org,
        customer_names=snapshot.customer_names,
        customer_ids=_assigned_customer_ids(session, principal),
        companies=companies)

    result = dict(quote_book_view.totals(rows))
    # Whether a company badge is information or noise is the screen's decision
    # and it needs this number to make it: with one connected company every
    # badge says the same thing, and a column of identical badges is decoration
    # that costs width.
    result["companies"] = companies.count
    fields = erp_fields.readable_by(session, org,
                                    management=principal.is_manager_or_owner)
    result["quotes_listed"] = [row.to_dict(fields=fields) for row in rows[:limit]]
    result["listed"] = len(result["quotes_listed"])
    return _envelope(
        result, th=th,
        empty_reason=(None if rows else
                      "No quotes have reached the platform from your ERP yet. "
                      "Reading them needs a permission older connections were "
                      "never asked for — if a sync has run, Data & connection "
                      "reports whether the quote stage was refused."))


@router.get("/quote-book/{quote_ref:path}/lines")
def quote_book_lines(quote_ref: str,
                     connection: str = Query("", description=(
                         "The connected company whose book raised this quote. An ERP reference is unique only inside one book; omitted, the reference is read as before, which is correct while it names one quote.")),
                     principal: Principal = Depends(current_principal),
                     session: Session = Depends(get_session)) -> dict:
    """What was on one quote the ERP raised.

    Per quote rather than on every row of the book: 114 quotes with their lines
    is a payload nobody reads most of, and the breakdown is wanted only when
    somebody opens one.

    Scoped through the book itself rather than by querying the lines directly.
    A salesperson who may not see the quote may not see its lines, and deriving
    that twice is how the two answers drift — so this asks the list whether this
    principal can see this quote, and 404s when it cannot. A 404 rather than a
    403 on purpose: whether a quote exists in a book you cannot read is itself
    something you should not learn.

    ``lines: []`` is ambiguous on its own — a quote with no lines and a quote
    whose breakdown has not been pulled look identical — so ``lines_held`` says
    which. A resumed sync updates every header and no breakdown, so this is a
    real state rather than a transient one.
    """
    org, snapshot, th = _labels_only(session, principal)
    # Scoped *and* qualified through the book. A reference this reader may see
    # in one connected company is not one they may see in another, so the pair
    # is what the visibility set holds — and a caller that names a company it
    # cannot see is answered by the same 404 as one that names nothing real.
    visible = {
        (q.quote_document_ref, (q.origin or {}).get("connection_id"))
        for q in quote_book_view.build(
            session, org, customer_names={},
            customer_ids=_assigned_customer_ids(session, principal),
            companies=Companies(session, org))
    }
    # Exactly one document, or none. A bare reference two connected books
    # both hold used to pass this guard and come back as both quotes' lines
    # interleaved under one document — a breakdown matching no quote anybody
    # holds. It is the same 404 as a reference naming nothing, the rule
    # ``quote_diagnosis.assess_erp_quote`` applies to the same pair: picking
    # either would serve a document the reader is not looking at.
    candidates = [cid for ref, cid in visible
                  if ref == quote_ref and (not connection or cid == connection)]
    if len(candidates) != 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such quote")
    company = candidates[0]

    # Qualified by the book the reference resolved to, named or not, so the
    # lines are that document's even where the caller gave the bare form.
    rows = quote_book_view.lines_for(session, org, quote_ref=quote_ref,
                                     connection_id=company)
    return _envelope(
        {"quote_document_ref": quote_ref,
         "connection_id": company,
         "lines": [row.to_dict() for row in rows],
         "lines_held": bool(rows)},
        th=th,
        # Both reasons, because the message used to name one and a reader who
        # acted on it got nowhere. A sync refreshes a quote it already holds
        # without re-reading the breakdown, *and* a pull only covers quotes
        # raised inside its date window — so "run a sync" is not advice unless
        # it says which sync. The sync screen's Quotes row carries the number
        # that tells the two apart.
        empty_reason=(None if rows else LINES_NOT_READ))


@router.get("/cashflow")
def cash_projection(weeks: int = Query(cashflow.WEEKS, ge=1, le=26),
                    principal: Principal = Depends(require_manager_or_owner),
                    session: Session = Depends(get_session)) -> dict:
    """What the committed book does to cash, week by week.

    Manager and above. The inflow half is receivables and would be fine for a
    salesperson, but the outflow half is what we owe suppliers — purchase cost
    by another name, in exactly the sense that scopes ``/supply``. A projection
    with one side removed would net to a number that is not the answer to any
    question, so the whole endpoint is scoped rather than half of it stripped.

    Every figure is an obligation already entered into. Reads three folded
    states and does no arithmetic here — the money lives in ``insight/cashflow``
    and the routing lives here.

    The last two reads are the payment histories, which are what turn one line
    into a range: each party's own days-late distribution, measured from settled
    documents, so the same committed book can be placed on the timeline at the
    speed money has actually moved rather than the speed the terms claim. Both
    directions now — how customers pay us, and how we pay suppliers. Measured
    per party, and absent for a party with too little history; see
    ``payments.lag`` for why that is left absent rather than defaulted.
    """
    org, _snapshot, th = _labels_only(session, principal)
    on = latest_as_of(session, org, CASH_SCHEDULE)
    if on is None:
        # The projection is folded from receivables and payables state, not read
        # from sales lines, so a synced book with no open invoices lands here.
        return _no_data(th, "a cash projection",
                        missing="receivable or payable")
    agreed = _agreed_terms(session, org)
    settled_bills, _unattributed = _bill_settlements(session, org, terms=agreed)
    projection = cashflow.project(
        state_engine.load(session, org, CASH_SCHEDULE, on),
        state_engine.load(session, org, COMMITMENTS, on),
        state_engine.load(session, org, RECEIVABLES, on),
        # The state's own build date, not today: a projection dated today from a
        # fold that last ran on Friday would silently age its own first bucket
        # into the overdue column over the weekend.
        as_of=on, weeks=weeks,
        lags=payments.lags(_settlements(session, org)),
        payable_lags=payments.lags(settled_bills),
        # Read from the bills rather than the fold, because the fold has already
        # aggregated away the individual due dates a re-dating needs to measure
        # itself against. The money still comes from the fold — this only says
        # how far each supplier's week moves.
        term_shifts=vendor_terms.shifts(_open_bills(session, org), agreed))
    # The route that arrived at the datum, over the same number of weeks the
    # projection looks forward. Read at the payment grain rather than from the
    # settlements above: those are documents being cleared, and three kinds of
    # real cash — an advance, an unapplied receipt, a payment to a supplier who
    # never resolved — have no document row to be counted on. See
    # ``cashflow.actual``.
    projection["actual"] = cashflow.actual(
        _cash_movements(session, org), as_of=on, weeks=weeks)
    return _envelope(projection, th=th)


# ── the cash conversion cycle ───────────────────────────────────────────────
#
# One endpoint, five reads, and every one of them bounded by what the series can
# actually use. The arithmetic is in ``insight/cycle``; what lives here is the
# resolution the module deliberately does not do — turning a customer, a vendor
# and an item into the connected company whose balance sheet they belong to.
#
# **Which master decides the book, and why it differs per leg.** A document is
# filed in the book of the party it names: an invoice in its customer's, a bill
# in its vendor's. Stock and cost of sales are both facts about the shelf, so
# both are filed by the *item's* book — that keeps DIO's numerator and
# denominator on one side of the same wall, which is the pair a ratio has to
# agree about. On a real book these coincide; where a master carries no
# connection at all the row is counted out and reported, never filed under a
# fourth heading that belongs to no company.

#: How far back the cycle can be asked for. The upper bound is not shyness about
#: the arithmetic — it is that the stock leg cannot predate the platform, so a
#: longer request buys a longer row of refusals rather than a longer trend.
CYCLE_MIN_MONTHS = 3
CYCLE_MAX_MONTHS = 24


def _book_of(index: dict[str, Any], entity_id: Optional[str]) -> str:
    """The connected company one master record belongs to.

    An empty string for anything unresolvable, which is not a book id and so
    matches no entity — the row is counted as unattributed rather than landing
    in whichever series happens to be first.
    """
    record = index.get(str(entity_id or "")) if entity_id else None
    return getattr(record, "connection_id", None) or "" if record else ""


def _stock_days(session: Session, org: str, since: date,
                until: date) -> list[date]:
    """The last day stock was observed in each month, **per connected company**.

    Two queries rather than one, and the split is what keeps this endpoint
    affordable: ``stock_snapshots`` holds a row per item per day, so a year of
    daily observation over a three-thousand-item master is over a million rows
    and the series needs a couple of dozen of those days. The dates come back
    from an index; only the chosen days' rows are then read.

    Deliberately the *last* day inside each month and never the nearest day
    before it — ``insight/cycle`` refuses a month it has no observation for, and
    handing it a neighbouring month's shelf here would defeat that refusal from
    outside the module.

    **Per company, and that is not a refinement.** Taking the last day per month
    across the organization discards a book's own observation whenever another
    book happened to be observed later in the same month, and the symptom is a
    month reported as unobserved that was observed — a refusal manufactured by
    the query rather than by the data. Two books syncing on the same schedule
    hide it completely; one book syncing a day later exposes it.
    """
    rows = session.execute(
        select(models.StockSnapshot.as_of, models.Product.connection_id)
        .join(models.Product,
              models.Product.product_id == models.StockSnapshot.product_id)
        .where(models.StockSnapshot.organization_id == org,
               models.StockSnapshot.as_of >= since,
               models.StockSnapshot.as_of <= until)
        .distinct()).all()
    last: dict[tuple[str, int, int], date] = {}
    for day, connection_id in rows:
        key = (connection_id or "", day.year, day.month)
        if key not in last or day > last[key]:
            last[key] = day
    # The union. Each book then takes the latest of *its own* rows inside a
    # month, which `insight/cycle._inventory` already does — so a day chosen for
    # one company is simply invisible to a company with nothing on it.
    return sorted(set(last.values()))


def _sold_lines(snapshot, products: dict[str, Any]) -> list[cycle.Sold]:
    """Every sale line with what it cost, or honestly without.

    ``economics.line_economics`` is the one definition of what a sold line cost
    and it is reused rather than re-derived — a cycle that costed its lines by a
    second rule would disagree with every margin figure in the product about the
    same invoice.
    """
    costs = agg_group(snapshot.costs, lambda c: c.product_id)
    for rows in costs.values():
        rows.sort(key=lambda c: c.date)
    return [
        cycle.Sold(
            book=_book_of(products, row.product_id),
            date=row.date,
            revenue=Decimal(row.line_revenue),
            cogs=economics.line_economics(row, costs.get(row.product_id, [])).cogs,
        )
        for row in snapshot.sales
    ]


def _cycle_inputs(session: Session, org: str, snapshot, *, as_of: date,
                  months: int) -> dict[str, Any]:
    """The five reads a cycle-derived screen needs, resolved to their books.

    Two endpoints ask the same question of the same tables — the cycle itself,
    and what it costs in ``insight/capital`` — and the resolution here is the
    part neither module does. A second copy of it would be a second opinion
    about which company a document is filed under, and the two screens would
    disagree about one entity's receivable with nothing on either saying why.

    ``months`` is how many month-end points the caller will *replay*, not how
    many it will show. The stock-day span is derived from it, so a caller that
    needs leading months — ``/capital`` needs two, to average over a full window
    at its earliest reported point — has to ask for them here as well.
    """
    books = {c["connection_id"]: c["label"] for c in _companies(session, org)}

    customers = index_of(session, org, models.Customer)
    vendors = index_of(session, org, models.Vendor)
    products = index_of(session, org, models.Product)

    invoices = [
        cycle.Document(book=_book_of(customers, row.customer_id), date=row.date,
                       ref=row.external_ref, total=Decimal(row.total or 0))
        for row in session.scalars(
            select(models.InvoiceDoc).where(
                models.InvoiceDoc.organization_id == org)).all()
        # A draft or voided invoice was never a receivable. The same set the
        # receivables fold refuses, applied to the reconstruction so the two
        # cannot disagree about what a customer owed.
        if str(row.status or "").lower() not in receivables_reducer.NOT_OWED
    ]
    receipts = [
        cycle.Applied(book=_book_of(customers, row.customer_id), on=row.paid_on,
                      document_ref=row.invoice_external_ref,
                      amount=Decimal(row.amount_applied or 0))
        for row in session.scalars(
            select(models.PaymentApplication).where(
                models.PaymentApplication.organization_id == org)).all()
    ]
    # The third term, and the reason ``CreditNoteApplication`` exists. Left out,
    # the reconstructed receivable is overstated by exactly the credit issued —
    # in the direction that flatters collection performance.
    credits = [
        cycle.Applied(book=_book_of(customers, row.customer_id),
                      on=row.applied_on,
                      document_ref=row.invoice_external_ref,
                      amount=Decimal(row.amount_applied or 0))
        for row in session.scalars(
            select(models.CreditNoteApplication).where(
                models.CreditNoteApplication.organization_id == org)).all()
    ]
    bills = [
        cycle.Document(book=_book_of(vendors, row.vendor_id), date=row.date,
                       ref=row.external_ref, total=Decimal(row.total or 0))
        for row in session.scalars(
            select(models.BillDoc).where(
                models.BillDoc.organization_id == org)).all()
    ]
    bill_payments = [
        cycle.Applied(book=_book_of(vendors, row.vendor_id), on=row.paid_on,
                      document_ref=row.bill_external_ref,
                      amount=Decimal(row.amount_applied or 0))
        for row in session.scalars(
            select(models.BillPaymentApplication).where(
                models.BillPaymentApplication.organization_id == org)).all()
    ]

    span = periods.months_back(as_of, months + cycle.WINDOW_MONTHS - 1)
    days = _stock_days(session, org, span[0].start, span[-1].end)
    held = [
        cycle.Held(book=_book_of(products, row.product_id), on=row.as_of,
                   units=Decimal(row.on_hand or 0),
                   unit_cost=(Decimal(row.purchase_rate)
                              if row.purchase_rate is not None else None))
        for row in (session.scalars(
            select(models.StockSnapshot).where(
                models.StockSnapshot.organization_id == org,
                models.StockSnapshot.as_of.in_(days))).all() if days else [])
        # A service or non-inventory line has no shelf to sit on, and counting
        # it as nothing on hand would drag the valuation down with rows that
        # were never stock.
        if row.tracked
    ]

    return {"invoices": invoices, "receipts": receipts, "credits": credits,
            "bills": bills, "bill_payments": bill_payments,
            "sold": _sold_lines(snapshot, products), "held": held,
            "books": books}


def _cycle_empty_reason(inputs: dict[str, Any]) -> Optional[str]:
    """Why a cycle-derived screen has nothing on it — the state, not a shrug.

    One function rather than one per endpoint, because both screens are empty
    for exactly the same two reasons and a reader sent to re-run a sync that
    had already worked is the failure ``_no_data`` was split up over.
    """
    if not inputs["books"]:
        return ("No Zoho company is connected, so there is no entity to "
                "compute a cycle for. Connect one from Data & connection.")
    if not inputs["invoices"] and not inputs["bills"]:
        return ("No invoice or bill has been synced yet, so there is nothing "
                "to reconstruct a receivable or a payable from. Run a sync "
                "from Data & connection.")
    return None


@router.get("/cash-cycle")
def cash_conversion_cycle(
        months: int = Query(cycle.DEFAULT_MONTHS,
                            ge=CYCLE_MIN_MONTHS, le=CYCLE_MAX_MONTHS),
        principal: Principal = Depends(require_manager_or_owner),
        session: Session = Depends(get_session)) -> dict:
    """DIO + DSO − DPO per legal entity, at every month end.

    Manager and above, and scoped for the same reason ``/supply`` and
    ``/cashflow`` are: two of the three legs are denominated in what stock cost
    — the payable side is purchase cost by another name, and the inventory leg
    is the shelf valued at what was paid for it. Removing them would leave a
    composite that is not the answer to any question, so the endpoint is scoped
    rather than half of it stripped.

    Reads the line grain rather than a fold. The month-end positions are
    replayed from dated documents and their applications, which is the whole
    reason ``state/reducers/receivables`` can go on refusing to hold them.
    """
    org, snapshot, th = _context(session, principal)
    as_of = _as_of(snapshot) or clock.today(th.timezone)
    inputs = _cycle_inputs(session, org, snapshot, as_of=as_of, months=months)

    result = cycle.build(**inputs, as_of=as_of, thresholds=th, months=months)
    return _envelope(result, th=th,
                     empty_reason=_cycle_empty_reason(inputs),
                     as_of=as_of.isoformat(),
                     sources_differ=len(inputs["books"]) > 1)


@router.get("/capital")
def capital_employed(
        months: int = Query(cycle.DEFAULT_MONTHS,
                            ge=CYCLE_MIN_MONTHS, le=CYCLE_MAX_MONTHS),
        principal: Principal = Depends(require_manager_or_owner),
        session: Session = Depends(get_session)) -> dict:
    """Capital standing in the cycle, what it returns, and what growth costs.

    Manager and owner only, scoped exactly as ``/payables`` and
    ``/quote-pricing`` are and for a stronger reason than either. Every figure
    on it embeds cost twice over: the denominator is the shelf valued at what
    was paid for it plus a receivable less a payable, and the numerator is gross
    profit. There is no version of this screen with the economics removed — what
    would be left is a day count, which ``/cash-cycle`` already is — so an
    honest 403 beats a page stripped to nothing.

    The arithmetic is in ``insight/capital``; the reads are shared with
    ``/cash-cycle`` through ``_cycle_inputs`` so the two screens cannot come to
    different conclusions about one book's receivable. Two extra month ends are
    replayed and then dropped: the earliest month shown averages capital over
    its own three-month window, and a series cut at that month would refuse its
    own opening points for a reason that is an artefact of the request.
    """
    org, snapshot, th = _context(session, principal)
    as_of = _as_of(snapshot) or clock.today(th.timezone)
    replayed = months + cycle.WINDOW_MONTHS - 1
    inputs = _cycle_inputs(session, org, snapshot, as_of=as_of, months=replayed)

    result = capital.build(
        replays=cycle.replay(**inputs, as_of=as_of, thresholds=th,
                             months=replayed),
        sold=inputs["sold"], as_of=as_of, thresholds=th, months=months)
    return _envelope(result, th=th,
                     empty_reason=_cycle_empty_reason(inputs),
                     as_of=as_of.isoformat(),
                     sources_differ=len(inputs["books"]) > 1)


#: How many names a dead-stock row can usefully carry. Beyond this the column
#: stops being a call list and starts being a wall of text.
_BUYERS_SHOWN = 6


def _recent_buyers(session: Session, org: str,
                   names: dict[str, str]) -> dict[str, tuple[str, ...]]:
    """Who last bought each item, most recent first.

    One grouped query rather than a scan: the previous version loaded every
    sale line in the organization and folded them in Python to answer a
    question the database can answer with an index.
    """
    rows = session.execute(
        select(models.SalesTxn.product_id, models.SalesTxn.customer_id,
               func.max(models.SalesTxn.date))
        .where(models.SalesTxn.organization_id == org)
        .group_by(models.SalesTxn.product_id, models.SalesTxn.customer_id)).all()
    seen: dict[str, list[tuple[date, str]]] = {}
    for product_id, customer_id, last in rows:
        seen.setdefault(product_id, []).append((last, customer_id))
    return {
        pid: tuple(label_for(names, cid, kind="customer")
                   for _when, cid in sorted(pairs, reverse=True)[:_BUYERS_SHOWN])
        for pid, pairs in seen.items()
    }


@router.get("/stock")
def stock_position(item_group: Optional[groups.ResolvedGroup] =
                   Depends(group_scope.item_group),
                   principal: Principal = Depends(current_principal),
                   session: Session = Depends(get_session)) -> dict:
    """What is on the shelf, and which of it is a problem.

    Reads the folded INVENTORY state rather than the lines. Every number this
    screen shows — what is on hand, how much has moved, when it last sold, what
    it last cost — was computed once by the state fold at the end of the sync,
    with a thresholds version stamped on it. Before this, the screen loaded the
    organization's entire trading history on every request and re-derived all of
    it in Python: the "dashboard as calculation engine" the evolution exists to
    remove.

    Two dates, and they are different questions. ``as_of`` is the last day the
    business traded, which is what idle days are measured against and what the
    screen reports. ``state_on`` is the day the state was last built. A stale
    build shows stale stock and says when it was taken, which is the honest
    failure; guessing today would show an empty shelf.

    ``?group=`` narrows the shelf to a set of items. The bound goes on the state
    *before* the lines are projected, so the counts, the KPIs and the band
    filters are all computed inside the group — "38 lines are dead stock" has to
    mean 38 of the drills, not 38 of the book with the rest of the list hidden.
    """
    org, snapshot, th = _labels_only(session, principal)
    as_of = _as_of(snapshot) or clock.today(th.timezone)
    with_cost = principal.role in (Role.SALES_MANAGER, Role.OWNER)

    state_on = state_engine.latest_as_of(session, org, INVENTORY)
    if state_on is None:
        return _envelope(
            {}, th=th, group=group_scope.ref(item_group),
            empty_reason=("Stock has not been folded into business state yet. "
                          "It is built at the end of every sync — run one, and "
                          "this screen fills in."))
    states = state_engine.load(session, org, INVENTORY, state_on)
    if item_group is not None:
        # Named `item_group` rather than `items`, which this function already
        # uses for the product index thirty lines below. Two different sets of
        # items in one scope is how the wrong one gets passed.
        keep = set(item_group.entity_ids)
        states = {pid: v for pid, v in states.items() if pid in keep}

    lines = stock.lines_from_state(
        states,
        labels=snapshot.product_names,
        # Who has bought this item, most recent buyer first. The answer to "who
        # do I call about this", which is the only thing that turns a dead-stock
        # row into a phone call — and it is operational, so every role gets it.
        #
        # Not in the state: it is a fact about a (product, customer) pair, and
        # INVENTORY is keyed by product. Grouped in the database instead of by
        # loading every line and grouping in Python.
        buyers=_recent_buyers(session, org, snapshot.customer_names),
        with_cost=with_cost)

    carrying = stock.Carrying(annual_pct=th.carrying_cost_annual_pct,
                              dead_days=th.dead_stock_days,
                              slow_days=th.slow_stock_days,
                              rate_is_published=th.carrying_rate_is_published)
    result = stock.build(lines, as_of, carrying, with_cost=with_cost)
    if not with_cost:
        result["unavailable"].append({
            "series": "inventory_value_and_carrying_rate",
            "kind": absence.WITHHELD,
            "reason": ("What the stock cost and what rate it is carried at are "
                       "management information. What it costs you to keep it "
                       "each month is not — that is the number this screen is "
                       "for, and it is on every row."),
        })
        # And what each line *returns* on that cash, which is the other question
        # about the same shelf. Named here rather than only on the endpoint that
        # refuses, because this is the screen a salesperson actually opens: a
        # missing column with no explanation beside it reads as a defect.
        result["unavailable"].append(gmroi.withheld())
    # Which connected company each item belongs to. An item master is per
    # company — the same part number is a different row in each book — so a
    # shelf pooled across three companies needs to say which shelf.
    companies = Companies(session, org)
    items = index_of(session, org, models.Product)
    companies.stamp(result.get("items") or [], items, by="product_id")
    for group in result.get("groups") or []:
        companies.stamp(group.get("items") or [], items, by="product_id")
    result["sources_differ"] = companies.count > 1
    return _envelope(
        result, th=th, group=group_scope.ref(item_group),
        empty_reason=(None if lines else
                      (group_scope.empty_note(item_group, "stock-tracked item")
                       or "Nothing in the item master is stock-tracked, so "
                          "there is no shelf to report on.")))


# ── GMROI: what each line returns on the cash it ties up ────────────────────
#
# Manager and owner only, and permanently. GMROI is gross profit ÷ purchase cost
# with nothing else in it, so there is no version of this screen with the
# economics removed — the role split therefore runs around it rather than through
# it, which is the same reason `/supply` is scoped this way. A salesperson is not
# left with a blank column: `/stock` carries `gmroi.withheld()` in its
# `unavailable` list, which is the screen they do open about the same shelf.


def _stock_observations(session: Session, org: str, *, since: date,
                        until: date,
                        products: Optional[list[str]] = None,
                        ) -> list[gmroi.Observation]:
    """Every stock reading in the window, as the GMROI denominator reads them.

    Bounded by date on both sides, which is safe here in the way `CLAUDE.md`
    means it: the readings outside the window cannot enter an average taken over
    the window, and `window_for` derives the effective span from the rows it is
    given. The bound is the same one the ratio itself applies.

    ``products`` bounds it to a group's items. ``None`` is no group and ``[]``
    is a group nobody is in — the second matches nothing, which is the right
    answer and not the same as the first.

    ``ix_stock_org_asof`` is the index this runs on.
    """
    q = (select(models.StockSnapshot.product_id, models.StockSnapshot.as_of,
                models.StockSnapshot.on_hand,
                models.StockSnapshot.purchase_rate,
                models.StockSnapshot.tracked)
         .where(models.StockSnapshot.organization_id == org,
                models.StockSnapshot.as_of >= since,
                models.StockSnapshot.as_of <= until))
    if products is not None:
        q = q.where(models.StockSnapshot.product_id.in_(products))
    return [
        gmroi.Observation(
            product_id=product_id, as_of=as_of,
            on_hand=(Decimal(on_hand) if on_hand is not None else None),
            purchase_rate=(Decimal(purchase_rate)
                           if purchase_rate is not None else None),
            # A service has no shelf, and the module names that as undefined
            # rather than as a zero holding — the same reading
            # ``stock.lines_from_state`` takes of the flag.
            tracked=bool(tracked))
        for product_id, as_of, on_hand, purchase_rate, tracked
        in session.execute(q).all()
    ]


@router.get("/gmroi")
def gmroi_position(months: int = Query(12, ge=1, le=36),
                   item_group: Optional[groups.ResolvedGroup] =
                   Depends(group_scope.item_group),
                   principal: Principal = Depends(require_manager_or_owner),
                   session: Session = Depends(get_session)) -> dict:
    """Gross margin return on inventory investment, by item and by principal.

    Two grains, one request: a brand's figure is Σ gross profit ÷ Σ average
    inventory over its own items, so the items have to be computed anyway and
    returning them separately would mean two round trips that could disagree
    about the window.

    **The window is derived, not asserted.** ``months`` is a request; what comes
    back is the span the stock snapshots actually cover, with gross profit summed
    over exactly that span. Below ``gmroi.MIN_OBSERVED_DAYS`` days of readings the
    response carries no figures at all and says why — a GMROI computed from four
    stock readings is not a GMROI.

    Anchored on today rather than on the last trade date, unlike ``/stock``. The
    two dates answer different questions and here it is the shelf that is being
    measured: readings continue while the book is quiet, and anchoring on the
    last sale would clip the most recent of them out of the average.

    ``?group=`` narrows to a set of items, and it narrows the *snapshot* rather
    than the result. A principal's GMROI is Σ gross profit ÷ Σ average inventory
    over its own items, so a ratio computed over the whole book and then listed
    for three of its rows would be three correct-looking numbers about a
    different shelf. The stock readings are bounded with it, because they are
    that ratio's denominator.
    """
    ids = item_group.entity_ids if item_group is not None else None
    org, snapshot, th = _context(
        session, principal,
        **({"sales_for_products": ids, "costs_for_products": ids}
           if ids is not None else {}))
    today = clock.today(th.timezone)
    requested_days = months * 30

    observations = _stock_observations(
        session, org, since=today - timedelta(days=requested_days), until=today,
        products=ids)
    if not observations:
        return _no_data(
            th, "GMROI", missing="stock reading",
            synced=_books_have_sales(session, org), group=item_group)

    result = gmroi.build(
        sales=snapshot.sales, costs=snapshot.costs,
        observations=observations,
        labels=snapshot.product_names,
        # The documented cascade — bill vendor first, item manufacturer second —
        # rather than ``Product.manufacturer`` read here. A third of this master
        # is untagged and the bill side has a horizon; either alone leaves far
        # more unattributed, and ``principals.py`` owns which is which.
        attribution=_principal_of_product(session, org),
        as_of=today, requested_days=requested_days, thresholds=th)

    # An item master is per connected company, so the same part number is a
    # different row with its own shelf in each book.
    companies = Companies(session, org)
    items = index_of(session, org, models.Product)
    companies.stamp(result.get("skus") or [], items, by="product_id")
    result["sources_differ"] = companies.count > 1
    return _envelope(
        result, th=th, group=group_scope.ref(item_group),
        empty_reason=(None if result["measurable"] else
                      (group_scope.empty_note(item_group, "stock reading")
                       or result["window"]["shortfall"])))


@router.get("/pass-through")
def pricing_pass_through(
        customer_id: Optional[str] = Query(None),
        principal: Principal = Depends(require_manager_or_owner),
        session: Session = Depends(get_session)) -> dict:
    """How much of a cost move each account's realised price absorbed.

    The magnitude behind ``items_cost_not_passed``. That count says a
    pass-through gap exists; this says how big it is, which is the difference
    between an account with pricing power and one where we are a price-taker.

    **Manager and owner only, and there is no salesperson-safe version.** The
    ratio is computed against cost movement, so handing it over with the price
    move beside it hands over the cost move by division. The same call
    ``/gmroi`` makes, for the same reason.

    Recomputed live rather than read from ``customer_item_metrics``: the
    persisted row keeps ``cost_change_pct`` but not the baseline the movement
    was measured against, nor how many distinct cost points stood behind it —
    and without the second of those, an item bought at one price forever is
    indistinguishable from one whose supplier held steady. Those are different
    refusals and the whole view rests on telling them apart.

    Benchmarks are switched off for this run. The peer table is the expensive
    half of a whole-book compute and nothing here reads it.

    ``customer_id`` bounds the compute to one account. Optional because "which
    of my accounts absorbs its cost increases" is a book-wide question, and a
    screen that could only answer it one customer at a time would not answer it.
    """
    org, snapshot, th = _labels_only(session, principal)
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "pass-through")

    computed, reference = compute_for(
        session, org, th=th, as_of=as_of, with_benchmarks=False,
        customer_ids=({customer_id} if customer_id else None))
    if not computed:
        return _no_data(th, "pass-through",
                        synced=_books_have_sales(session, org))

    lines_of = _category_of(session, org, th)
    result = pass_through_view.build(
        [
            pass_through_view.from_metrics(
                c.metrics,
                label=(snapshot.product_names.get(c.metrics.product_id)
                       or f"Unnamed item (id {c.metrics.product_id})"),
                resolution=lines_of.get(c.metrics.product_id))
            for c in computed
        ],
        customer_names=snapshot.customer_names, as_of=reference, thresholds=th)

    # Per connected company, like every other customer list: one firm buying
    # from two of the books is two relationships, and its pass-through in each
    # is measured against that book's own purchase costs.
    companies = Companies(session, org)
    companies.stamp(result["customers"], index_of(session, org, models.Customer),
                    by="customer_id")
    result["sources_differ"] = companies.count > 1
    return _envelope(
        result, th=th,
        empty_reason=(None if result["counts"]["items_measured"] else
                      ("Nothing on this book has both a material cost move and "
                       "a price charged against it in the window, so there is "
                       "no pass-through to measure yet. Every row says which of "
                       "the four reasons applies to it.")),
        catalogue=cat.coverage_report(lines_of))


def _bills_by_vendor(session: Session,
                     org: str) -> dict[Optional[str], supply.VendorBills]:
    """Bills read per supplier, and how many of them drew a vendor credit.

    Counted here rather than in ``supply.py`` for the reason the orders above
    are: this file does the querying and ``commercial/`` does the judging. What
    it must not do is decide anything — the floor below which a clean record
    proves nothing is derived in ``supply.min_bills_for_a_credit_rate`` from the
    book's own rate, and this function hands over counts only.

    **Credited bills are counted distinctly.** One vendor credit is routinely
    spread over several bills and one bill can draw several credits — the
    Kennametal document ``11-procurement.md`` opens covers eight bills — so
    counting applications instead of bills would report a supplier as having
    more corrections than it sent invoices.

    A bill with no ``vendor_id`` is kept under ``None`` rather than dropped: it
    is still a bill this book received, so it belongs in the denominator the
    book-wide rate is computed from. It matches no supplier row on the screen,
    which is the honest outcome.
    """
    counts = dict(session.execute(
        select(models.BillDoc.vendor_id, func.count())
        .where(models.BillDoc.organization_id == org)
        .group_by(models.BillDoc.vendor_id)).all())
    credited = dict(session.execute(
        select(models.BillDoc.vendor_id,
               func.count(func.distinct(models.BillDoc.bill_id)))
        .join(models.VendorCreditApplication,
              (models.VendorCreditApplication.bill_external_ref
               == models.BillDoc.external_ref)
              & (models.VendorCreditApplication.organization_id
                 == models.BillDoc.organization_id))
        .where(models.BillDoc.organization_id == org)
        .group_by(models.BillDoc.vendor_id)).all())
    return {vid: supply.VendorBills(vendor_id=vid, bills=n,
                                    credited_bills=credited.get(vid, 0))
            for vid, n in counts.items()}


def _supplier_order(po: models.PurchaseOrderDoc,
                    vendors: dict[str, models.Vendor]) -> supply.SupplierOrder:
    return supply.SupplierOrder(
        vendor_id=po.vendor_id,
        vendor_label=(vendors[po.vendor_id].name if po.vendor_id in vendors
                      # An order whose supplier the vendor pull did not return
                      # is still an order. Named honestly rather than dropped
                      # or attributed to somebody else.
                      else "Supplier not in the contact list"),
        number=po.number,
        ordered_on=po.date,
        expected_on=po.expected_date,
        received_on=po.received_on,
        pending_qty=(float(po.pending_qty) if po.pending_qty is not None else None),
        ordered_qty=(float(po.ordered_qty) if po.ordered_qty is not None else None),
        total=(float(po.total) if po.total is not None else None),
        status=po.status or "",
        received_status=po.received_status,
    )


def _item_cost_ranges(session: Session, org: str) -> list[supply.ItemCostRange]:
    """How far each repeat-bought item's unit cost has ranged, per supplier.

    One ``GROUP BY`` over ``cost_records``, and the aggregation is in SQL on
    purpose. ``cost_records`` is bill-*line* grain — a book with a few thousand
    items and a few years of bills holds tens of thousands of rows — and this
    endpoint would otherwise pull all of them on every request to compute one
    ratio per pair. ``HAVING count > 1`` also drops the majority of the
    catalogue at the database: on this book most items are bought once, and a
    single purchase has no movement to report.

    ``min``/``max`` rather than the ordered series, and
    ``ItemCostRange``'s docstring says what that costs: a spread cannot
    distinguish one annual revision from a price that bounces every order.
    Fetching the series for every pair to answer the second question is a cost
    this screen has not been asked to pay.

    Rows with no ``vendor_id`` group under ``None`` and match no supplier on the
    screen. Kept rather than filtered in SQL, because a bill from a supplier the
    vendor pull did not return is still a real cost — the same reasoning the
    column's own docstring gives for leaving it null instead of guessing.
    """
    rows = session.execute(
        select(models.CostRecord.vendor_id,
               models.CostRecord.product_id,
               func.count(),
               func.min(models.CostRecord.unit_cost),
               func.max(models.CostRecord.unit_cost))
        .where(models.CostRecord.organization_id == org)
        .group_by(models.CostRecord.vendor_id, models.CostRecord.product_id)
        .having(func.count() >= supply.MIN_PURCHASES_FOR_A_MOVE)).all()
    return [
        supply.ItemCostRange(vendor_id=vendor_id, product_id=product_id,
                             purchases=n, lowest=Decimal(str(low)),
                             highest=Decimal(str(high)))
        for vendor_id, product_id, n, low, high in rows
        if low is not None and high is not None
    ]


@router.get("/supply")
def supplier_position(
        group: Optional[groups.ResolvedGroup] = Depends(group_scope.vendor_group),
        principal: Principal = Depends(require_manager_or_owner),
        session: Session = Depends(get_session)) -> dict:
    """Suppliers, open orders and measured lead times.

    Manager and above: supplier spend is purchase cost by another name, and
    the platform does not put cost in front of a salesperson.

    **``group`` narrows to a set of suppliers**, and every figure below is then
    computed within it — concentration is concentration *inside the group*, not
    the book's concentration with the other rows hidden. That distinction is
    what makes this a server-side filter rather than one in the browser: the
    company filter beside it hides rows and deliberately never touches a total,
    because a total it re-scoped would be making a different claim than the one
    the server computed. Re-computing here is how this one earns the right to.
    """
    org, _snapshot, th = _labels_only(session, principal)
    as_of = clock.today(th.timezone)

    vendors = {v.vendor_id: v for v in session.scalars(
        select(models.Vendor).where(models.Vendor.organization_id == org)).all()}
    if group is not None:
        allowed = set(groups.narrow(list(vendors), group))
        vendors = {vid: v for vid, v in vendors.items() if vid in allowed}
    rows = session.scalars(
        select(models.PurchaseOrderDoc)
        .where(models.PurchaseOrderDoc.organization_id == org)).all()
    if group is not None:
        # An order whose supplier is not in the group is not this answer's, and
        # neither is one whose supplier the vendor pull never returned: the
        # branch below names those honestly when the whole book is in view, and
        # "not in the contact list" cannot be said to be inside a group.
        rows = [po for po in rows if po.vendor_id in vendors]
    if not rows:
        if (note := group_scope.empty_note(group, "purchase order")) is not None:
            return _envelope({"suppliers": [], "open_orders": []}, th=th,
                             empty_reason=note, group=group_scope.ref(group))
        # `group=` even though this branch is only reached when there is none:
        # the key has to be on the way out either way, or a caller learns to
        # read "absent" as "unscoped" — which is the same value and a different
        # claim. The branch above answers the scoped case.
        return _no_data(th, "vendor orders",
                        missing="purchase order", group=group)

    orders = [
        _supplier_order(po, vendors)
        for po in rows
    ]
    # The agreed term where one was recorded, the ERP's otherwise. A supplier
    # screen quoting terms the ERP could only approximate would disagree with
    # the payables screen about the same relationship.
    agreed = _agreed_terms(session, org)
    effective = {
        vid: vendor_terms.effective_days(agreed.get(vid), v.payment_terms_days)
        for vid, v in vendors.items()
    }
    result = supply.build(
        orders, as_of,
        terms_by_vendor={vid: days for vid, days in effective.items()
                         if days is not None},
        bills_by_vendor=_bills_by_vendor(session, org),
        cost_ranges=_item_cost_ranges(session, org))
    # A supplier is per connected company too: the same vendor invoicing two of
    # the books is two rows, and concentration read across them without saying
    # so would look like one dependency where there are two relationships.
    companies = Companies(session, org)
    companies.stamp(result.get("suppliers") or [], vendors, by="vendor_id")
    companies.stamp(result.get("open_orders") or [], vendors, by="vendor_id")
    result["sources_differ"] = companies.count > 1
    return _envelope(result, th=th, empty_reason=None,
                     group=group_scope.ref(group))


# ── relationship bonds ──────────────────────────────────────────────────────
#
# The one screen that looks at both sides of the book at once, so the role split
# runs through the middle of it rather than around it.
#
# The customer half contains no cost and no margin — recency, regularity,
# catalogue spread, revenue share and payment behaviour — so every role sees it.
# The supplier half is denominated in *spend*, which is purchase cost by another
# name, so a salesperson's response has no supplier half at all. Omitted by the
# server, not hidden by the browser: there is nothing in the payload to read out
# of a network tab, which is the same rule ``/supply`` follows.

#: Wider than ``MAX_MONTHS`` on purpose. The comparison screens cap at a year
#: because a period compared against one more than a year old is comparing two
#: different businesses; a bond is the opposite question — whether a tie has
#: held — and two years is the shortest span that shows one forming or decaying.
BOND_MIN_MONTHS = 6
BOND_MAX_MONTHS = 36


def _purchases(session: Session, org: str) -> list[principals.Purchase]:
    """Every cost line that names a supplier.

    The join that makes principal-level analysis possible at all: a sale is a
    customer buying an *item*, and only the purchase side knows who this book
    paid for it.
    """
    return [
        principals.Purchase(product_id=product_id, vendor_id=vendor_id,
                            amount=float((qty or 0) * (unit_cost or 0)))
        for product_id, vendor_id, qty, unit_cost in session.execute(
            select(models.CostRecord.product_id, models.CostRecord.vendor_id,
                   models.CostRecord.qty, models.CostRecord.unit_cost)
            .where(models.CostRecord.organization_id == org,
                   models.CostRecord.vendor_id.is_not(None))).all()
    ]


def _vendor_names(session: Session, org: str) -> dict[str, str]:
    return {v.vendor_id: v.name for v in session.scalars(
        select(models.Vendor).where(models.Vendor.organization_id == org)).all()}


def _principal_of_product(session: Session, org: str,
                          ) -> dict[str, principals.Principal]:
    """Each item's principal for **sales** — the bill first, the maker second.

    Sales only, and the boundary is the point. Anything reconciling against a
    principal's own statement — spend, sole-source, target progress — reads
    ``models.CostRecord.vendor_id`` directly and never comes through here. See
    ``commercial/principals.py`` for why the two must not be chained.
    """
    makers = {
        product_id: manufacturer
        for product_id, manufacturer in session.execute(
            select(models.Product.product_id, models.Product.manufacturer)
            .where(models.Product.organization_id == org)).all()
    }
    return principals.resolve_all(makers, _purchases(session, org),
                                  _vendor_names(session, org))


def _principal_ids(resolved: dict[str, principals.Principal]) -> dict[str, str]:
    """product_id → principal_id, dropping the items nothing could attribute."""
    return {product_id: p.principal_id
            for product_id, p in resolved.items() if p.known}


def _bound_by(visible: Optional[list[str]],
              group: Optional[groups.ResolvedGroup]) -> Optional[list[str]]:
    """A company bound and a group bound, composed — as an intersection.

    Three endpoints take both. ``None`` on the left is "every company", so a
    group alone becomes the bound; a list on the left is one company's ids, and
    the group narrows *within* it through ``groups.narrow``, which cannot widen.
    A group says which part of what you may see you are looking at, and handing
    back a company the connection filter excluded would be a labelling feature
    making a scoping decision.

    ``None`` out means no bound at all. An empty list out is a real bound
    meaning nothing matches — an empty group, or a group that shares no member
    with the chosen company — and reading it as "no filter" would answer a
    question about an empty set with the whole book.
    """
    if group is None:
        return visible
    if visible is None:
        return list(group.entity_ids)
    return groups.narrow(visible, group)


def _customers_of_connection(session: Session, org: str,
                             connection_id: Optional[str]) -> Optional[list[str]]:
    """The customers belonging to one connected company, or None for all.

    ``SalesTxn`` carries no connection — a sale is keyed on the organization,
    the customer and the item — so the company a line belongs to is the
    company its *customer* was synced from. Scoping the snapshot therefore
    means scoping the customer set, which is exactly the bound
    ``load_snapshot`` already takes.

    None rather than a list when no company is chosen, because an empty list is
    a real bound meaning "no customers at all" and would silently empty the
    screen instead of showing everything.
    """
    if not connection_id:
        return None
    return [
        row for (row,) in session.execute(
            select(models.Customer.customer_id).where(
                models.Customer.organization_id == org,
                models.Customer.connection_id == connection_id)).all()
    ]


def _vendors_of_connection(session: Session, org: str,
                           connection_id: Optional[str]) -> Optional[list[str]]:
    """The suppliers belonging to one connected company, or None for all.

    The purchase-side mirror of ``_customers_of_connection``, and a separate
    function rather than a parameterised one because the two are not
    interchangeable: a bound built from customers would silently return nothing
    on the supply half, which reads as "this company buys from nobody" instead
    of as a mistake.
    """
    if not connection_id:
        return None
    return [
        row for (row,) in session.execute(
            select(models.Vendor.vendor_id).where(
                models.Vendor.organization_id == org,
                models.Vendor.connection_id == connection_id)).all()
    ]


def _companies(session: Session, org: str) -> list[dict]:
    """The companies a screen can scope itself to, with how many customers each
    has actually traded with.

    Read from the connections rather than from the rows on screen. A filter
    built from row provenance disappears exactly when it is most needed: a book
    synced before connections were stamped, or by a run that did not pass one,
    leaves every row's origin null and the control silently never renders —
    which is what happened here. The connection list is the truth about which
    companies exist; the counts then say which of them have anything to show.
    """
    counts = dict(session.execute(
        select(models.Customer.connection_id, func.count())
        .where(models.Customer.organization_id == org,
               models.Customer.connection_id.is_not(None))
        .group_by(models.Customer.connection_id)).all())
    from ..domain.origin import fallback_company_label

    return [
        {"connection_id": c.connection_id,
         "label": c.label or fallback_company_label(
             getattr(c, "connector", None) or "zoho", c.zoho_organization_id),
         "customers": counts.get(c.connection_id, 0)}
        for c in session.scalars(
            select(models.ZohoConnection).where(
                models.ZohoConnection.organization_id == org)
            .order_by(models.ZohoConnection.label)).all()
    ]


def _revenue_by_product(snapshot) -> dict[str, float]:
    """What each item has sold, for weighting a coverage figure by money.

    A coverage report counted in items says "38% unattributed" whether those
    items sell nothing or carry a third of the book. Every report built on this
    leads with the revenue version for that reason.
    """
    revenue: dict[str, float] = {}
    for row in snapshot.sales:
        revenue[row.product_id] = (revenue.get(row.product_id, 0.0)
                                   + float(row.line_revenue))
    return revenue


def _category_of(session: Session, org: str, th,
                 vendor_of: Optional[dict[str, str]] = None,
                 ) -> dict[str, cat.Resolution]:
    """Every product's line of the business, resolved once per request.

    One place, so the mix grid, the bond strip's lanes and the coverage facet
    cannot disagree about what an item is — three resolutions of one taxonomy is
    three answers waiting to happen.
    """
    products = session.scalars(
        select(models.Product).where(models.Product.organization_id == org)).all()
    overrides = {
        row.product_id: row.category
        for row in session.scalars(
            select(models.ItemCategoryOverride).where(
                models.ItemCategoryOverride.organization_id == org)).all()
    }
    return cat.resolve_all(products, th, overrides=overrides,
                           vendor_of=vendor_of if vendor_of is not None
                           else _principal_ids(_principal_of_product(session, org)))


def _customer_bonds(session: Session, principal: Principal, snapshot,
                    th, as_of: date, months: int,
                    lines_of: dict[str, cat.Resolution]) -> dict:
    """Trade lines and settled invoices → one bond per customer."""
    lines = [
        bonds.TradeLine(
            counterparty_id=row.customer_id,
            date=row.date,
            amount=float(row.line_revenue),
            item_id=row.product_id,
            # One invoice is one document however many lines it has — the same
            # rule ``aggregates.order_dates`` applies, for the same reason.
            document_ref=str((row.source_ref or {}).get("record_id")
                             or row.external_ref),
            category=_line_of(lines_of, row.product_id),
        )
        for row in snapshot.sales
    ]
    settled = _settlements(session, principal.organization_id)
    return bonds.build(
        lines, snapshot.customer_names, as_of, side=bonds.CUSTOMER,
        thresholds=th, categories_sold=cat.ORDER,
        reliability=bonds.reliability_from_payments(settled),
        signal_thresholds=load_signal_thresholds(), months=months)


def _line_of(lines_of: dict[str, cat.Resolution], product_id: str) -> Optional[str]:
    found = lines_of.get(product_id)
    return found.category if found else None


def _vendor_bonds(session: Session, org: str,
                  lines_of: dict[str, cat.Resolution],
                  th, as_of: date, months: int,
                  only: Optional[Iterable[str]] = None) -> dict:
    """Bill lines and purchase orders → one bond per supplier.

    Bill lines rather than bill headers: breadth is "how much of the catalogue
    do they actually supply", which only exists at line grain. That is what
    ``cost_records.vendor_id`` was added for — before it, this question needed
    the bill id split back out of a composite ``external_ref``.

    ``only`` bounds it to a group of vendors, on the query rather than on the
    bonds that come out: every facet here is measured against the counterparties
    read, so a supplier that is 40% of the import principals is not 40% of the
    book and must not be drawn as if it were.
    """
    vendor_q = select(models.Vendor).where(models.Vendor.organization_id == org)
    cost_q = (select(models.CostRecord.vendor_id, models.CostRecord.product_id,
                     models.CostRecord.date, models.CostRecord.qty,
                     models.CostRecord.unit_cost, models.CostRecord.source_ref,
                     models.CostRecord.external_ref)
              .where(models.CostRecord.organization_id == org,
                     models.CostRecord.vendor_id.is_not(None)))
    if only is not None:
        ids = list(only)
        vendor_q = vendor_q.where(models.Vendor.vendor_id.in_(ids))
        cost_q = cost_q.where(models.CostRecord.vendor_id.in_(ids))
    vendors = {v.vendor_id: v for v in session.scalars(vendor_q).all()}
    cost_rows = session.execute(cost_q).all()
    lines = [
        bonds.TradeLine(
            counterparty_id=r.vendor_id,
            date=r.date,
            amount=float((r.qty or 0) * (r.unit_cost or 0)),
            item_id=r.product_id,
            document_ref=str((r.source_ref or {}).get("record_id")
                             or r.external_ref),
            category=_line_of(lines_of, r.product_id),
        )
        for r in cost_rows
    ]

    # Reliability comes from orders, not from bills: a bill is what arrived, and
    # "did they leave an order hanging" is only answerable from the order.
    orders = [
        _supplier_order(po, vendors)
        for po in session.scalars(
            select(models.PurchaseOrderDoc)
            .where(models.PurchaseOrderDoc.organization_id == org)).all()
    ]
    built = bonds.build(
        lines, {vid: v.name for vid, v in vendors.items()}, as_of,
        side=bonds.VENDOR, thresholds=th, categories_sold=cat.ORDER,
        reliability=bonds.reliability_from_supply(
            orders, as_of, stale_after_days=supply.STALE_ORDER_DAYS),
        signal_thresholds=load_signal_thresholds(), months=months)
    # An empty supplier half has two quite different causes, and a screen that
    # cannot tell them apart shows a blank panel for both. "Nothing bought yet"
    # is a fact about the business; "bills exist but none names a supplier" is a
    # fact about the sync, and it has a fix somebody can act on.
    built["empty_reason"] = _why_no_vendor_bonds(session, org, lines)

    # What we still owe them, past due — the other half of a supplier bond, and
    # the half that cannot go in the score. ``bonds.unavailable`` says why: a
    # bill carries a balance and no payment date, so this is answerable for
    # today and not reconstructible for a past month.
    overdue = _overdue_to_vendors(session, org, as_of)
    for row in built["bonds"]:
        row["overdue_payable"] = overdue.get(row["counterparty_id"], 0.0)
    return built


def _why_no_vendor_bonds(session: Session, org: str, lines: list) -> Optional[str]:
    """Which kind of empty the supplier half is, in the words a fix needs."""
    if lines:
        return None
    total = session.scalar(
        select(func.count()).select_from(models.CostRecord)
        .where(models.CostRecord.organization_id == org)) or 0
    if total == 0:
        return ("No vendor bill has been synced yet, so there is no purchase "
                "relationship to measure.")
    return (f"{total} bill line(s) are on record, but none of them names a "
            "vendor. Cost lines only started carrying their vendor recently — "
            "re-run a full sync and this fills in.")


def _overdue_to_vendors(session: Session, org: str, as_of: date) -> dict[str, float]:
    """Balance still owed on bills whose due date has passed, per supplier."""
    out: dict[str, float] = {}
    for row in session.scalars(
            select(models.BillDoc).where(
                models.BillDoc.organization_id == org,
                models.BillDoc.vendor_id.is_not(None),
                models.BillDoc.due_date.is_not(None),
                models.BillDoc.due_date < as_of)).all():
        balance = float(row.balance or 0)
        if balance > 0:
            out[row.vendor_id] = out.get(row.vendor_id, 0.0) + balance
    return out


@router.get("/bonds")
def relationship_bonds(
        months: int = Query(bonds.DEFAULT_MONTHS,
                            ge=BOND_MIN_MONTHS, le=BOND_MAX_MONTHS),
        group: Optional[groups.ResolvedGroup] = Depends(group_scope.customer_group),
        vendor_set: Optional[groups.ResolvedGroup] =
        Depends(group_scope.vendor_group_as_vendors),
        principal: Principal = Depends(current_principal),
        session: Session = Depends(get_session)) -> dict:
    """How strong each tie is, and how it got that way.

    **Two group bounds, because this is two screens in one response.** The
    customer side and the supplier side are measured by the same code and
    returned together, so one parameter would have to mean a different kind of
    set depending on which half the reader was looking at. ``?group=`` is the
    customer set and ``?vendors=`` the supplier set; either, both or neither.

    Both bound the read. Every facet a bond publishes — share, breadth,
    reliability — is measured against the counterparties actually read, so
    narrowing afterwards would rank a segment's members against the whole
    book's dividing lines.
    """
    org, snapshot, th = _context(
        session, principal,
        **({"sales_for_customers": group.entity_ids} if group else {}))
    as_of = _as_of(snapshot) or clock.today(th.timezone)
    with_suppliers = principal.role in (Role.SALES_MANAGER, Role.OWNER)
    lines_of = _category_of(session, org, th)

    customers = _customer_bonds(session, principal, snapshot, th, as_of, months,
                                lines_of)
    vendors = (_vendor_bonds(session, org, lines_of, th, as_of, months,
                             only=vendor_set.entity_ids if vendor_set else None)
               if with_suppliers else None)

    # A counterparty is per connected company: the same firm trading with two of
    # the books is two relationships with two different people, and one bond
    # drawn across both would claim a closeness neither half has. Same rule
    # ``/supply`` applies to suppliers, applied to both sides here.
    companies = Companies(session, org)
    companies.stamp(customers["bonds"], index_of(session, org, models.Customer),
                    by="counterparty_id")
    if vendors is not None:
        companies.stamp(vendors["bonds"],
                        index_of(session, org, models.Vendor),
                        by="counterparty_id")

    empty = None
    if not customers["bonds"] and not (vendors or {}).get("bonds"):
        empty = (group_scope.empty_note(group, "trade")
                 or group_scope.empty_note(vendor_set, "purchase")
                 or "Nothing has been traded yet, so there is no relationship "
                    "to measure. Connect a Zoho company and run a sync.")
    return _envelope(
        {"customers": customers, "vendors": vendors}, th=th,
        empty_reason=empty, as_of=as_of.isoformat(),
        group=group_scope.ref(group), vendors_group=group_scope.ref(vendor_set),
        sources_differ=companies.count > 1,
        supplier_side_visible=with_suppliers,
        # How well the catalogue is placed. Rendered rather than hidden: a
        # coverage facet computed over a half-categorised catalogue understates
        # every customer's breadth, and the reader has to know that.
        catalogue=cat.coverage_report(lines_of),
        lines=cat.lines(),
        unavailable=(bonds.unavailable(
            bonds.CUSTOMER,
            has_reliability=any(b["facets"]["reliability"] is not None
                                for b in customers["bonds"]))
            + (bonds.unavailable(
                bonds.VENDOR,
                has_reliability=any(b["facets"]["reliability"] is not None
                                    for b in vendors["bonds"]))
               if vendors else [])))


# ── product mix: which lines each customer takes, and which they do not ─────
#
# Every role. The grid is revenue and dates — no cost, no margin — and the whole
# point of it is a conversation a salesperson has, so 403-ing them out of it
# would be removing the feature to protect a field it does not contain.
#
# The cross-sell ordering added beside it does not change that, and the test is
# the one CLAUDE.md §1 states rather than a glance at the field names: could a
# recipient who may not see cost invert anything here to recover it? Every
# figure in `cross_sell` is a count of customers, a share of one count by
# another, or a number of days between two invoice dates. None of them is
# denominated in money, none of them moves when a purchase price moves, and no
# rule in it has a boundary anywhere near cost — so there is nothing to walk.
# Had the ranking been by rupees at stake, which is the version this
# deliberately refuses to compute, it would have belonged behind
# `require_manager_or_owner` instead.
@router.get("/mix")
def product_mix(months: int = Query(12, ge=3, le=36),
                by: str = Query(mix.BY_CATEGORY,
                                pattern=f"^({mix.BY_CATEGORY}|{mix.BY_VENDOR})$"),
                connection_id: Optional[str] = Query(None),
                group: Optional[groups.ResolvedGroup] =
                Depends(group_scope.customer_group),
                principal: Principal = Depends(current_principal),
                session: Session = Depends(get_session)) -> dict:
    """Who takes which lines — or which principals — and where the gaps are.

    Two pivots, one grid. "Who has never bought coolant" and "who has never
    bought a single Sandvik item" are the same conversation with different
    people, and an authorised distributor needs both.

    ``connection_id`` scopes the whole grid to one connected company, **on the
    server**, and that is the difference between this and the row filter every
    other list uses. `CompanyFilter` hides rows and says so — it deliberately
    never restates a total, because the platform pools companies on purpose and
    a control that silently re-scoped an aggregate would be claiming something
    the server did not compute.

    On this screen the aggregates *are* the screen. "112 customers do not take
    cutting tools" and "75 of 171 buy from only one line" are the output; a
    filter that hid rows underneath them would leave both headline numbers
    describing a book the reader is no longer looking at. So the bound goes
    into the snapshot and every figure is recomputed for that company — which
    is also the only reading that is true, since one firm buying from two of
    the books is two relationships and a line SLS has never sold them is not a
    gap in 4U.

    ``?group=`` is the same kind of bound and composes with it by
    **intersection**, through ``groups.narrow`` rather than by replacing the
    connection's list. A group narrows what somebody is looking at and never
    what they may see — the company scope is the second thing it must not
    widen, and the shape of that mistake is that it looks like it is filtering
    correctly.
    """
    bound = _bound_by(
        _customers_of_connection(session, principal.organization_id,
                                 connection_id),
        group)
    org, snapshot, th = _context(session, principal, sales_for_customers=bound)
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "product mix", group=group)

    principal_of = _principal_of_product(session, org)
    vendor_of = _principal_ids(principal_of)
    lines_of = _category_of(session, org, th, vendor_of)

    if by == mix.BY_VENDOR:
        # Makers that matched no vendor row are principals too, and ``names_of``
        # is what can name them — a ``maker:`` key is deliberately absent from
        # the Vendor table, so a screen reading that table alone would render an
        # id where a principal's name belongs.
        names = principals.names_of(principal_of, _vendor_names(session, org))
        # Only principals whose product this book has actually *sold* become
        # columns. A supplier on the contact list nobody has traded is not a
        # line anybody has failed to sell, and a column of pure whitespace would
        # invent a hundred opportunities.
        traded = {vendor_of.get(row.product_id) for row in snapshot.sales}
        columns = [mix.Column(pid, name) for pid, name in
                   sorted(names.items(), key=lambda kv: kv[1])
                   if pid in traded]
        key_of = vendor_of
    else:
        columns = [mix.Column(c, cat.LABELS[c]) for c in cat.ORDER]
        key_of = {pid: r.category for pid, r in lines_of.items()}

    result = mix.build(
        [
            mix.MixLine(customer_id=row.customer_id, date=row.date,
                        amount=float(row.line_revenue),
                        key=key_of.get(row.product_id) or "")
            for row in snapshot.sales
        ],
        snapshot.customer_names, as_of, thresholds=th,
        columns=columns, dimension=by, months=months)

    # And the order to work the gaps in. `rank` annotates each gap with the
    # sequence the base adopted its lines in and re-sorts them; it reads the
    # grid it is handed and computes nothing the grid does not already publish,
    # so a reader can check any share on it against the cells beside it. On the
    # response rather than behind its own endpoint because a ranking of gaps is
    # meaningless without the gaps: two calls could disagree about the window,
    # the company scope or the pivot, and the ordering would then be describing
    # a grid the reader is not looking at.
    sequence = adoption.rank(result, thresholds=th)

    # Per connected company, like every other list: the same firm buying from
    # two of the books is two relationships, and a coverage gap read across
    # both would show a line as missing that one of them already sells them.
    companies = Companies(session, org)
    companies.stamp(result["customers"], index_of(session, org, models.Customer),
                    by="customer_id")
    # Popped unconditionally, then chosen between. `_envelope` spreads `data`
    # last, so a key left on `result` wins over the argument — an `empty_reason`
    # popped in only one branch of a conditional is a group's note silently
    # overwritten by the grid's own.
    reason = result.pop("empty_reason", None)
    if not result["customers"]:
        reason = group_scope.empty_note(group, "sales history") or reason
    return _envelope(
        result, th=th, group=group_scope.ref(group), empty_reason=reason,
        sources_differ=companies.count > 1,
        catalogue=cat.coverage_report(lines_of),
        principals=principals.coverage_report(principal_of,
                                              _revenue_by_product(snapshot)),
        lines=cat.lines(),
        # The companies this grid can be scoped to, and which one it currently
        # is. Returned with the data rather than fetched separately so the
        # picker and the numbers under it can never describe different books.
        companies=_companies(session, org),
        scoped_to=connection_id,
        cross_sell=sequence,
        # Both modules' refusals, because the screen now makes both kinds of
        # claim. `adoption`'s are the ones a reader is most likely to want
        # answered — "so what is that gap worth" — and dropping them because
        # `mix` already refuses something adjacent is how a refusal stops being
        # read where the claim is made.
        unavailable=mix.unavailable() + adoption.unavailable())


# ── share of wallet: how much of their spend comes here ─────────────────────
#
# The counterpart to `/dependency`, and deliberately shaped nothing like it.
# Dependency measures *our* exposure to a customer and is a fact. This measures
# *their* reliance on us, which the platform cannot see directly — so the answer
# is a band with its basis named, or a refusal saying what would produce one.
#
# Revenue, quoted values and published tender figures only. No cost and no
# margin are read, so this is visible to every role.


def _lost_asks(session: Session, org: str,
               customer_id: str) -> list[wallet.LostAsk]:
    """Quotes this customer did not give us, valued from their own snapshots.

    The value is that of the lines they were last sent (``lines_as_sent``) —
    what was actually put in front of the customer, already frozen against the
    day it was priced. Every row the quote ever wrote used to be summed, so one
    re-priced three times was lost three times over. Re-pricing today's catalogue
    to value a quote lost in March would be valuing a thing that never happened.

    ``line_revenue`` only. The snapshot also holds cost, COGS and margin, and
    none of the three is touched here — which is what keeps this endpoint
    readable by a salesperson.
    """
    # Every row on the account, then the outcome of record picks the losses:
    # a quote the ERP recorded as declined is a lost ask here too, with no
    # reason and therefore on neither side of the went-elsewhere split.
    rows = session.scalars(
        select(models.QuoteOutcome).where(
            models.QuoteOutcome.organization_id == org,
            models.QuoteOutcome.customer_id == customer_id)).all()
    records = _records_of(session, org, rows)
    lost = [r for r in rows
            if records[r.quote_outcome_id].status is QuoteOutcomeStatus.LOST]
    values = _values_as_sent(session, org, [r.quote_id for r in lost])

    out: list[wallet.LostAsk] = []
    for row in lost:
        rec = records[row.quote_outcome_id]
        value = values.get(row.quote_id)
        if value is None:
            # A lost quote with no priced snapshot behind it has no value to
            # put in a denominator. Skipped rather than counted at zero: zero
            # would say the competitor won nothing, which shrinks their side
            # and overstates ours.
            continue
        # Classification stays in the enum — one definition of what counts as a
        # competitor's rupee. A NULL reason predates the vocabulary and is
        # genuinely unknown, which is not the same as CUSTOMER_CANCELLED: it
        # maps to None and is excluded from both sides, never folded into
        # "nobody bought it".
        went_elsewhere = (QuoteLossReason(rec.loss_reason).went_elsewhere
                          if rec.loss_reason else None)
        out.append(wallet.LostAsk(
            quote_id=row.quote_id, value=value,
            decided_on=rec.decided_on,
            went_elsewhere=went_elsewhere))
    return out


def _quoted_revenue(session: Session, org: str, customer_id: str) -> Decimal:
    """Value of this customer's quotes that were recorded as won.

    The numerator of quote coverage. Won quotes rather than all quotes: what is
    being measured is how much of the revenue on the book passed through the
    quote screen, and a lost quote produced no revenue to have covered.
    """
    won = session.scalars(
        select(models.QuoteOutcome.quote_id).where(
            models.QuoteOutcome.organization_id == org,
            models.QuoteOutcome.customer_id == customer_id,
            models.QuoteOutcome.status == QuoteOutcomeStatus.WON.value)).all()
    return sum(_values_as_sent(session, org, won).values(), Decimal("0"))


def _values_as_sent(session: Session, org: str,
                    quote_ids: Iterable[Optional[str]]) -> dict[str, Decimal]:
    """What each quote came to as the customer last had it. A quote with no
    priced line is absent rather than nought."""
    out: dict[str, Decimal] = {}
    for quote_id, lines in quote_service.lines_as_sent(session, org, quote_ids).items():
        priced = [ln.line_revenue for ln in lines if ln.line_revenue is not None]
        if priced:
            out[quote_id] = sum((Decimal(v) for v in priced), Decimal("0"))
    return out


def _tender_observations(session: Session, org: str,
                         customer_id: str) -> list[wallet.TenderObservation]:
    rows = session.scalars(
        select(models.TenderResult).where(
            models.TenderResult.organization_id == org,
            models.TenderResult.customer_id == customer_id)).all()
    return [wallet.TenderObservation(
        tender_ref=r.tender_ref, tendered=Decimal(str(r.tendered_value)),
        won=Decimal(str(r.won_value)) if r.won_value is not None else None,
        closed_on=r.closed_on, source=r.source) for r in rows]


@router.get("/wallet/{customer_id}")
def share_of_wallet(customer_id: str,
                    principal: Principal = Depends(current_principal),
                    session: Session = Depends(get_session)) -> dict:
    """What share of this customer's tooling spend comes here, and on what basis.

    Most customers will come back UNKNOWN, and that is the correct answer rather
    than a gap to be filled. `insight/dependency.py` says why: the platform sees
    what a customer buys here and nothing of what they buy elsewhere. What this
    endpoint adds is the cases where evidence *does* exist — published tender
    quantities, or enquiries recorded as lost to a named competitor — and a
    refusal that names the specific missing thing for the rest.
    """
    org, snapshot, th = _labels_only(session, principal)
    customer = _require_visible_customer(session, customer_id, principal)
    as_of = clock.today(th.timezone)

    revenue = session.scalar(
        select(func.sum(models.SalesTxn.line_revenue))
        .where(models.SalesTxn.organization_id == org,
               models.SalesTxn.customer_id == customer_id)) or 0

    estimate = wallet.estimate(
        customer_id, as_of, thresholds=th,
        revenue=Decimal(str(revenue)),
        quoted_revenue=_quoted_revenue(session, org, customer_id),
        lost_asks=_lost_asks(session, org, customer_id),
        tenders=_tender_observations(session, org, customer_id),
        # No declaration source is wired yet. The field that held one fed the
        # incentive engine's RSI, was supplied by the salesperson it paid, and
        # was weighted to zero for that reason — so `DECLARED` stays reachable
        # in the ladder and unreachable from here until there is a place to
        # record a declaration that is not inside a pay formula.
        declaration=None)

    return _envelope(
        estimate.to_dict(), th=th,
        customer={"customer_id": customer_id, "label": customer.name},
        ladder=[{"basis": b, "meaning": wallet.BASIS_MEANING[b]}
                for b in wallet.LADDER],
        unavailable=wallet.unavailable())


class TenderResultRequest(BaseModel):
    """One published tender, as somebody read it off the portal."""

    tender_ref: str
    customer: str = ""
    tendered_value: Decimal
    won_value: Optional[Decimal] = None
    closed_on: date
    awarded_on: Optional[date] = None
    categories: list[str] = Field(default_factory=list)
    source: str = ""
    note: Optional[str] = None


@router.post("/tenders", status_code=status.HTTP_201_CREATED)
def record_tender(body: TenderResultRequest,
                  principal: Principal = Depends(require_manager_or_owner),
                  session: Session = Depends(get_session)) -> dict:
    """Record what a tender asked for and what we took of it.

    Manager-and-above: this is the denominator of a measured share, and a
    denominator anybody can type is a share anybody can move.

    ``source`` is required. The whole claim of this rung is that both figures
    come from a document that can be looked up, and a row nobody can trace back
    is a guess with a bid number on it — which is worse than an honest UNKNOWN,
    because it looks measured.
    """
    org, _, th = _labels_only(session, principal)
    ref = body.tender_ref.strip()
    if not ref:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "A tender needs its published reference")
    if not body.source.strip():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "A tender needs a source — the portal URL or the document it was "
            "read from. A measured share whose measurement cannot be looked up "
            "is not measured.")
    if body.tendered_value <= 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "The tendered value must be what the document "
                            "published, and it cannot be zero or negative")
    if body.won_value is not None and body.won_value > body.tendered_value:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "More was won than was tendered, which cannot be right and would "
            "put this customer above 100% share")
    unknown = [c for c in body.categories if c not in cat.LABELS]
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"Not a line of the business: {', '.join(unknown)}")

    # The Quote Builder's own tolerant matcher, reached through the one
    # delegating entry point (CLAUDE.md §2). A second matcher here would make a
    # customer resolvable on the quote screen and not in this one, which is a
    # bug nobody can reproduce.
    customer = (quote_service.resolve_customer(session, org, body.customer.strip())
                if body.customer.strip() else None)

    row = session.scalar(
        select(models.TenderResult).where(
            models.TenderResult.organization_id == org,
            models.TenderResult.tender_ref == ref))
    if row is None:
        row = models.TenderResult(organization_id=org, tender_ref=ref,
                                  tendered_value=body.tendered_value,
                                  closed_on=body.closed_on)
        session.add(row)
    else:
        # The published value is evidence and is not edited to reconcile a
        # share. Everything an award teaches later is; the document is not.
        if body.tendered_value != row.tendered_value:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"{ref} is already recorded with a tendered value of "
                f"{row.tendered_value}. That figure is what the published "
                "document said, so it is not editable — correct it by "
                "deleting the row if it was mistyped.")

    row.customer_id = customer.customer_id if customer else None
    row.customer_ref = body.customer.strip()[:255]
    row.won_value = body.won_value
    row.awarded_on = body.awarded_on
    row.categories = list(body.categories)
    row.source = body.source.strip()[:512]
    row.note = body.note
    row.recorded_by_user_id = principal.user_id
    session.commit()

    return _envelope({
        "tender_ref": row.tender_ref,
        "customer_id": row.customer_id,
        "customer_ref": row.customer_ref,
        "tendered_value": float(row.tendered_value),
        "won_value": float(row.won_value) if row.won_value is not None else None,
        "closed_on": row.closed_on.isoformat(),
        "awarded_on": row.awarded_on.isoformat() if row.awarded_on else None,
        "categories": row.categories,
        "source": row.source,
        "resolved": customer is not None,
    }, th=th)


# ── dependency: what this book leans on, at both ends ───────────────────────
#
# The customer half is revenue and counts — no cost — so every role reads it.
# The supplier half is denominated in purchase spend and carries each
# principal's target, so it is manager-and-above and is omitted from a
# salesperson's response rather than hidden in it.


def _sole_source_counts(session: Session, org: str) -> dict[str, int]:
    """Items only ever supplied by one vendor, counted per vendor.

    Derived from the same cost lines the rest of this reads rather than from the
    ``SUPPLIER`` state, because that fold is keyed per (vendor, item) and this
    needs the inverse — how many *items* have a single supplier. The rule is the
    one ``state/opportunities/supplier.py`` states: one supplier on record is
    not evidence that no other exists, which is why the count travels with the
    caveat rather than as a recommendation.
    """
    suppliers: dict[str, set[str]] = {}
    for product_id, vendor_id in session.execute(
            select(models.CostRecord.product_id, models.CostRecord.vendor_id)
            .where(models.CostRecord.organization_id == org,
                   models.CostRecord.vendor_id.is_not(None))).all():
        suppliers.setdefault(product_id, set()).add(vendor_id)
    out: dict[str, int] = {}
    for vendors in suppliers.values():
        if len(vendors) == 1:
            only = next(iter(vendors))
            out[only] = out.get(only, 0) + 1
    return out


def _targets(session: Session, org: str) -> list[dependency.Target]:
    return [
        dependency.Target(
            vendor_id=row.vendor_id, period_start=row.period_start,
            period_end=row.period_end, basis=row.basis,
            amount=float(row.amount or 0), target_id=row.target_id)
        for row in session.scalars(
            select(models.VendorTarget).where(
                models.VendorTarget.organization_id == org)).all()
    ]


@router.get("/dependency")
def book_dependency(connection_id: Optional[str] = Query(None),
                    group: Optional[groups.ResolvedGroup] =
                    Depends(group_scope.customer_group),
                    vendor_set: Optional[groups.ResolvedGroup] =
                    Depends(group_scope.vendor_group_as_vendors),
                    principal: Principal = Depends(current_principal),
                    session: Session = Depends(get_session)) -> dict:
    """Who this book leans on, in both directions.

    ``connection_id`` scopes both halves to one connected company, on the
    server, for the reason the mix grid does: this screen's output is *shares
    of a total*. "Kennametal is 38% of spend" is the sentence somebody acts on,
    and a filter that narrowed the rows while leaving that headline org-wide
    would put one company's list under three companies' arithmetic.

    The two halves take different bounds because the two sides of a book are
    keyed differently. Sales scope by **customer** — a sale belongs to the
    company whose customer bought it. Purchases scope by **vendor** — neither
    ``CostRecord`` nor ``SalesTxn`` carries a connection, but ``Customer`` and
    ``Vendor`` both do, and those are the ends the money is attributed to.

    ``?group=`` and ``?vendors=`` narrow the same two ends to sets somebody
    drew, and each **intersects** with the company bound above it rather than
    replacing it — ``groups.narrow``, which cannot widen. A group says which
    part of what you may see you are looking at; it has no business handing back
    a company the connection filter had excluded.
    """
    of_connection = _customers_of_connection(session, principal.organization_id,
                                             connection_id)
    customer_scope = _bound_by(of_connection, group)
    org, snapshot, th = _context(session, principal,
                                 sales_for_customers=customer_scope)
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "dependency", group=group,
                        vendors_group=vendor_set)

    with_suppliers = principal.role in (Role.SALES_MANAGER, Role.OWNER)
    principal_of = _principal_of_product(session, org)
    vendor_of = _principal_ids(principal_of)
    lines_of = _category_of(session, org, th, vendor_of)
    # A superset of the Vendor table: real suppliers plus the makers that
    # matched none. Purchase-side lookups are unaffected — a ``maker:`` key can
    # never appear in a cost row — so this only names principals the sales side
    # already found.
    vendors = principals.names_of(principal_of, _vendor_names(session, org))

    flows = [
        dependency.Flow(
            customer_id=row.customer_id, product_id=row.product_id,
            date=row.date, revenue=float(row.line_revenue),
            vendor_id=vendor_of.get(row.product_id),
            category=_line_of(lines_of, row.product_id))
        for row in snapshot.sales
    ]
    only_vendors = _bound_by(_vendors_of_connection(session, org, connection_id),
                             vendor_set)
    spend_where = [models.CostRecord.organization_id == org,
                   models.CostRecord.vendor_id.is_not(None)]
    if only_vendors is not None:
        spend_where.append(models.CostRecord.vendor_id.in_(only_vendors))
    spends = [
        dependency.Spend(vendor_id=r.vendor_id, product_id=r.product_id,
                         date=r.date,
                         amount=float((r.qty or 0) * (r.unit_cost or 0)))
        for r in session.execute(
            select(models.CostRecord.vendor_id, models.CostRecord.product_id,
                   models.CostRecord.date, models.CostRecord.qty,
                   models.CostRecord.unit_cost).where(*spend_where)).all()
    ] if with_suppliers else []

    # Targets and sole-source counts narrow with the suppliers they describe.
    # A target left in for a vendor whose spend has been scoped out would show
    # as 0% achieved against a company that never buys from them.
    keep = set(only_vendors) if only_vendors is not None else None
    targets = [t for t in _targets(session, org)
               if keep is None or t.vendor_id in keep] if with_suppliers else []
    sole = {v: n for v, n in _sole_source_counts(session, org).items()
            if keep is None or v in keep} if with_suppliers else {}

    result = dependency.build(
        flows, spends, as_of, thresholds=th,
        vendor_names=vendors, customer_names=snapshot.customer_names,
        targets=targets, sole_source=sole, with_suppliers=with_suppliers)

    # The whole book as one picture, on the same rows the lists were built
    # from — so a band and a row can never disagree about a number.
    result["flow"] = dependency.sankey(
        flows, vendor_names=vendors,
        customer_names=snapshot.customer_names) if with_suppliers else None

    # The receivables half, beside the revenue half rather than on a screen of
    # its own. Every role: a balance is money already billed, so it carries no
    # cost and no margin — the same reason `/payments` is open and `/payables`
    # is not.
    result["receivables"] = _receivables_dependency(session, org, customer_scope)

    companies = Companies(session, org)
    companies.stamp(result["customers"]["rows"],
                    index_of(session, org, models.Customer), by="entity_id")
    companies.stamp(result["receivables"]["rows"],
                    index_of(session, org, models.Customer), by="entity_id")
    if result["vendors"] is not None:
        companies.stamp(result["vendors"]["rows"],
                        index_of(session, org, models.Vendor), by="entity_id")
    return _envelope(
        result, th=th,
        group=group_scope.ref(group), vendors_group=group_scope.ref(vendor_set),
        empty_reason=(None if result["customers"]["rows"] else
                      (group_scope.empty_note(group, "trade")
                       or "Nothing has been traded yet, so there is no exposure "
                          "to measure.")),
        sources_differ=companies.count > 1,
        supplier_side_visible=with_suppliers,
        catalogue=cat.coverage_report(lines_of),
        principals=principals.coverage_report(principal_of,
                                              _revenue_by_product(snapshot)),
        companies=_companies(session, org),
        scoped_to=connection_id)


def _receivables_dependency(session: Session, org: str,
                            scope: Optional[list[str]]) -> dict:
    """The outstanding book, concentrated, beside the revenue half.

    Named from the ``Customer`` table rather than from the sales snapshot: the
    fold is keyed by customer whether or not they traded inside the snapshot's
    window, and a customer who bought nothing this year but still owes for last
    year is precisely a row this figure must not drop or leave unnamed.

    Lags are computed over every settlement in the book, not only those of the
    customers in scope. They are read by id for the five names the concentration
    returns, so narrowing them first would cost a query and change nothing.

    **A fold that has never run is not a book with nothing outstanding.** Both
    produce no rows, and rendered the same way the first would read as "nobody
    owes us anything", which is the benign default the working agreement names.
    ``folded_on`` separates them: absent means the question has not been asked
    yet, and ``empty_reason`` says so instead of a zero.
    """
    on = latest_as_of(session, org, RECEIVABLES)
    folded = _balances(session, org, scope)
    names = {c.customer_id: c.name for c in session.scalars(
        select(models.Customer).where(
            models.Customer.organization_id == org)).all()}
    result = dependency.receivables(
        [dependency.Owing(customer_id=customer_id,
                          outstanding=_money(value, "outstanding"))
         for customer_id, value in folded.items()],
        names=names,
        lags=payments.lags(_settlements(session, org)))
    result["folded_on"] = on.isoformat() if on else None
    result["empty_reason"] = (
        "Invoices have not been folded into the receivables state yet, so what "
        "is outstanding is unknown rather than nothing. Run a sync."
        if on is None else
        None if result["rows"] else
        "Every invoice in this book is settled, so there is no outstanding "
        "position to concentrate.")
    return result


class VendorTermIn(BaseModel):
    """The term actually agreed with one supplier."""

    vendor_id: str = Field(min_length=1)
    days: int = Field(ge=0, le=vendor_terms.MAX_TERM_DAYS)
    basis: str = Field(default=vendor_terms.NET)
    note: Optional[str] = Field(default=None, max_length=512)


@router.put("/vendor-terms", status_code=status.HTTP_200_OK)
def set_vendor_term(body: VendorTermIn,
                    principal: Principal = Depends(require_manager_or_owner),
                    session: Session = Depends(get_session)) -> dict:
    """Record what we actually agreed to pay a supplier in.

    Manager and above, and scoped that way for the same reason ``/payables`` is:
    a payment term is a negotiated commercial position, not a clerical field.

    An upsert on the supplier rather than an insert. A term gets renegotiated,
    and a second row for the same vendor would make "the term" a question about
    which row won — the schedule cannot be drawn from an ambiguous answer.

    Zoho's own value is left exactly as it is. Both are shown on the payables
    screen, because the gap between what the ERP could express and what was
    agreed is the thing this table exists to make visible.
    """
    org = principal.organization_id
    try:
        term = vendor_terms.validate(body.days, body.basis)
    except vendor_terms.InvalidTerm as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    vendor = session.get(models.Vendor, body.vendor_id)
    if vendor is None or vendor.organization_id != org:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such supplier")

    row = session.scalar(
        select(models.VendorPaymentTerm).where(
            models.VendorPaymentTerm.organization_id == org,
            models.VendorPaymentTerm.vendor_id == body.vendor_id))
    if row is None:
        row = models.VendorPaymentTerm(organization_id=org,
                                       vendor_id=body.vendor_id)
        session.add(row)
    row.days = term.days
    row.basis = term.basis
    row.note = body.note
    row.set_by_user_id = principal.user_id
    session.flush()
    return {"vendor_id": row.vendor_id, "days": row.days, "basis": row.basis,
            "note": row.note, "zoho_terms_days": vendor.payment_terms_days}


@router.delete("/vendor-terms/{vendor_id}", status_code=status.HTTP_200_OK)
def clear_vendor_term(vendor_id: str,
                      principal: Principal = Depends(require_manager_or_owner),
                      session: Session = Depends(get_session)) -> dict:
    """Drop the agreement and fall back to what Zoho holds.

    A real operation rather than "set it to Zoho's number": those are different
    states. An agreement that has been withdrawn means the schedule should use
    the ERP's date again, and typing the ERP's current value instead would
    freeze it against a term Zoho may later change.
    """
    org = principal.organization_id
    row = session.scalar(
        select(models.VendorPaymentTerm).where(
            models.VendorPaymentTerm.organization_id == org,
            models.VendorPaymentTerm.vendor_id == vendor_id))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "No agreed term on record for that supplier")
    session.delete(row)
    session.flush()
    return {"vendor_id": vendor_id, "cleared": True}


@router.get("/vendor-terms")
def list_vendor_terms(group: Optional[groups.ResolvedGroup] =
                      Depends(group_scope.vendor_group),
                      principal: Principal = Depends(require_manager_or_owner),
                      session: Session = Depends(get_session)) -> dict:
    """Every supplier, what Zoho holds, and what we agreed.

    Every supplier rather than only those with an agreement: the screen this
    feeds is where somebody goes *to* record one, and a list of the rows already
    filled in is not the list somebody with work to do needs.

    ``group`` narrows to a set of suppliers, on the vendor read. This panel sits
    under the payables settlements on ``/payables``, which carries a vendor
    group — a list of every supplier beneath a chart narrowed to the import
    principals is the page half-scoped.
    """
    org = principal.organization_id
    th = policy.load_for_org(session, org)
    vendor_q = select(models.Vendor).where(models.Vendor.organization_id == org)
    if group is not None:
        vendor_q = vendor_q.where(
            models.Vendor.vendor_id.in_(list(group.entity_ids)))
    vendors = session.scalars(vendor_q).all()
    agreed = _agreed_terms(session, org)
    notes = {
        r.vendor_id: r
        for r in session.scalars(
            select(models.VendorPaymentTerm).where(
                models.VendorPaymentTerm.organization_id == org)).all()
    }
    open_bills = _open_bills(session, org)
    moved = vendor_terms.shifts(open_bills, agreed)
    owed: dict[str, float] = {}
    for b in open_bills:
        owed[b.vendor_id] = owed.get(b.vendor_id, 0.0) + b.amount

    rows = [
        {
            "vendor_id": v.vendor_id, "label": v.name,
            "zoho_terms_days": v.payment_terms_days,
            "agreed_days": agreed[v.vendor_id].days if v.vendor_id in agreed else None,
            "basis": (agreed[v.vendor_id].basis if v.vendor_id in agreed
                      else vendor_terms.NET),
            "note": notes[v.vendor_id].note if v.vendor_id in notes else None,
            # What recording this term actually does to the schedule, so the
            # consequence is visible at the point of editing rather than only
            # on the cash chart afterwards.
            "shift_days": moved[v.vendor_id].days if v.vendor_id in moved else None,
            "shift_exact": (moved[v.vendor_id].exact if v.vendor_id in moved
                            else None),
            "open_bills": moved[v.vendor_id].bills if v.vendor_id in moved else 0,
            "open_value": round(owed.get(v.vendor_id, 0.0), 2),
        }
        for v in vendors
    ]
    # Suppliers we owe most first: a term worth recording is one with money
    # behind it, and an alphabetical list buries those among the dormant.
    rows.sort(key=lambda r: (-r["open_value"], r["label"]))
    companies = Companies(session, org)
    companies.stamp(rows, index_of(session, org, models.Vendor), by="vendor_id")
    return _envelope(
        {"terms": rows, "bases": vendor_terms.BASIS_LABELS,
         "max_days": vendor_terms.MAX_TERM_DAYS},
        th=th, group=group_scope.ref(group),
        empty_reason=(None if rows else
                      (group_scope.empty_note(group, "supplier")
                       or "No suppliers have synced yet, so there is nothing "
                          "to record a term against.")),
        sources_differ=companies.count > 1)


# ── the credit line, and whose book the account is in ───────────────────────
#
# Receivables, so every role. A credit limit and an outstanding balance are
# money already billed — not cost, not margin — and chasing your own overdue
# accounts is the salesperson's job. The contrast is ``/payables``, which is
# manager-and-above because what we owe a supplier is purchase cost by another
# name. Writing a limit is manager-and-above: how much credit an account gets
# is a commercial position, the same as a payment term.
def _credit_limits(session: Session,
                   org: str) -> dict[str, models.CustomerCreditLimit]:
    """Every limit somebody recorded, keyed by customer id.

    Absent means "no limit recorded", which is neither zero nor unlimited — see
    ``insight/credit``. The row itself rather than the amount, because the
    screen shows who set it and what they wrote beside the number.
    """
    return {
        row.customer_id: row
        for row in session.scalars(
            select(models.CustomerCreditLimit).where(
                models.CustomerCreditLimit.organization_id == org)).all()
    }


def _balances(session: Session, org: str,
              customer_ids: Optional[list[str]]) -> dict[str, dict[str, Any]]:
    """What each customer owes, from the receivables fold.

    Read, never recomputed. ``RECEIVABLES`` already folds ``InvoiceDoc.balance``
    — what Zoho says is still owed — and a second sum over invoices here would
    be a second answer to one question, wrong the moment a credit note lands.

    Empty when this database has never been folded, and that is left as empty
    rather than defaulted: a customer whose balance is unknown is not a customer
    who owes nothing.

    ``customer_ids`` of ``None`` means every customer the fold holds, which is
    what the dependency screen asks for when no company is chosen. ``None``
    rather than an empty list for the reason ``_customers_of_connection`` gives:
    an empty list is a real bound meaning "no customers at all".
    """
    on = latest_as_of(session, org, RECEIVABLES)
    if on is None:
        return {}
    wanted = None if customer_ids is None else set(customer_ids)
    return {key: value
            for key, value in state_engine.load(session, org, RECEIVABLES, on).items()
            if (wanted is None or key in wanted)
            and value.get("direction") == "customer"}


def _money(value: dict[str, Any], field: str) -> Decimal:
    """A folded money field back to ``Decimal``. Missing reads as zero here —
    the fold only writes a balance it was told about, and a customer with no
    open invoices has none rather than an unknown one."""
    raw = value.get(field)
    return Decimal(str(raw)) if raw not in (None, "") else Decimal(0)


def _exposures(session: Session, org: str,
               customers: list[models.Customer]) -> dict[str, credit.Exposure]:
    """Every one of these accounts' balance against its limit.

    One place, because both the credit screen and the collections screen ask
    it and two copies would be two ways for the same account to be over by two
    different amounts.
    """
    folded = _balances(session, org, [c.customer_id for c in customers])
    limits = {cid: Decimal(str(row.amount))
              for cid, row in _credit_limits(session, org).items()}
    return credit.exposures(
        [credit.Balance(customer_id=c.customer_id,
                        outstanding=_money(folded.get(c.customer_id, {}),
                                           "outstanding"),
                        overdue=_money(folded.get(c.customer_id, {}),
                                       "overdue_balance"))
         for c in customers],
        limits)


def _customers_in_scope(session: Session, principal: Principal, *,
                        group: Optional[groups.ResolvedGroup] = None,
                        ) -> tuple[list[models.Customer],
                                   dict[str, ownership.Owner]]:
    """The accounts this person may act on, and who owns each of them.

    A salesperson sees their own book and no further — the same scope the
    account directory applies, and the reason ownership had to exist before a
    per-person collections list could. A manager or owner sees the whole
    organization and filters it to a person on the screen.

    Scoped through ``ownership.owners`` rather than by reading
    ``assigned_user_id``: an account handed over by hand lives in the typed
    table, and a filter on the column would leave it in the wrong person's book.

    ``group`` narrows further, **after** the ownership scope and through
    ``groups.narrow``, so the order cannot be got wrong: a group applied first
    and then used as the scope would be a label deciding what somebody may see.
    ``owners`` is returned whole rather than narrowed with the rows — callers
    index into it by the ids they kept, and trimming a lookup table to match a
    filtered list is work that only creates a way for the two to disagree.
    """
    org = principal.organization_id
    rows = session.scalars(
        select(models.Customer).where(
            models.Customer.organization_id == org)).all()
    owners = ownership.owners(session, org, rows)
    if principal.is_salesperson:
        rows = [c for c in rows
                if (owner := owners.get(c.customer_id)) is not None
                and owner.user_id == principal.user_id]
    if group is not None:
        allowed = set(groups.narrow([c.customer_id for c in rows], group))
        rows = [c for c in rows if c.customer_id in allowed]
    return list(rows), owners


@router.get("/credit")
def credit_exposure(
        group: Optional[groups.ResolvedGroup] = Depends(group_scope.customer_group),
        principal: Principal = Depends(current_principal),
        session: Session = Depends(get_session)) -> dict:
    """What every account owes against the limit it was given, and whose it is.

    Every customer, not only those over their limit and not only those with a
    limit at all — this is the screen somebody comes *to* in order to record
    one, and a list of the accounts already assessed is not the list somebody
    with work to do needs. Same reasoning as ``/vendor-terms``.

    Over the limit first, then by what is owed. The question this screen answers
    is "who do I stop shipping to, and who calls them", and that is a rank.
    """
    org, _snapshot, th = _labels_only(session, principal)
    customers, owners = _customers_in_scope(session, principal, group=group)
    if not customers:
        return _envelope(
            {"accounts": [], "statuses": credit.STATUSES,
             "near_limit_share": float(credit.NEAR_LIMIT_SHARE),
             "max_limit": float(credit.MAX_LIMIT),
             "owner_sources": ownership.SOURCE_LABELS,
             "may_set": principal.is_manager_or_owner, "people": []},
            th=th, group=group_scope.ref(group),
            empty_reason=(
                group_scope.empty_note(group, "account")
                or ("No customers are in your book yet, so there is nothing to "
                    "hold a balance against."
                    if principal.is_salesperson else
                    "No customers have synced yet, so there is nothing to hold a "
                    "balance against. Connect a Zoho company and run a sync.")))

    exposures = _exposures(session, org, customers)
    limits = _credit_limits(session, org)
    folded = _balances(session, org, [c.customer_id for c in customers])
    people = {u.user_id: u for u in memberships.users_in(session, org)}

    rows = []
    for c in customers:
        e = exposures[c.customer_id]
        owner = owners.get(c.customer_id)
        limit_row = limits.get(c.customer_id)
        state = folded.get(c.customer_id, {})
        setter = people.get(limit_row.set_by_user_id or "") if limit_row else None
        rows.append({
            "customer_id": c.customer_id, "label": c.name,
            # Absent is not zero and not unlimited. The flag travels beside the
            # number so a screen never has to read `null` as a decision.
            "has_limit": e.has_limit,
            "limit": float(e.limit) if e.limit is not None else None,
            "outstanding": float(e.outstanding),
            "overdue": float(e.overdue),
            "headroom": float(e.headroom) if e.headroom is not None else None,
            "over_by": float(e.over_by) if e.over_by is not None else None,
            "utilisation": (float(e.utilisation)
                            if e.utilisation is not None else None),
            "status": e.status,
            "note": limit_row.note if limit_row else None,
            "set_by": setter.name if setter else None,
            # Whose book it is, and why it is theirs. Both, because "assigned
            # here" and "whoever Zoho had on the last invoice" are different
            # claims and only one of them is somebody's decision.
            "owner_user_id": owner.user_id if owner else None,
            "owner_name": (people[owner.user_id].name
                           if owner and owner.user_id in people else None),
            "owner_source": owner.source if owner else None,
            # What the call is actually about. Free — the fold already holds it.
            "open_invoices": int(state.get("open_invoices") or 0),
            "overdue_invoices": int(state.get("overdue_invoices") or 0),
            "oldest_overdue_due_on": state.get("oldest_overdue_due_on"),
        })
    rows.sort(key=lambda r: (0 if r["status"] == credit.OVER else 1,
                             -(r["over_by"] or 0), -r["outstanding"],
                             r["label"]))

    companies = Companies(session, org)
    companies.stamp(rows, index_of(session, org, models.Customer), by="customer_id")
    over = [r for r in rows if r["status"] == credit.OVER]
    return _envelope(
        {"accounts": rows,
         "statuses": credit.STATUSES,
         "near_limit_share": float(credit.NEAR_LIMIT_SHARE),
         "max_limit": float(credit.MAX_LIMIT),
         "owner_sources": ownership.SOURCE_LABELS,
         "over_limit_count": len(over),
         "over_limit_total": round(sum(r["over_by"] or 0 for r in over), 2),
         "limits_recorded": sum(1 for r in rows if r["has_limit"]),
         # The server answering about this exact request, rather than the
         # browser reconstructing the rule — see `platform/ability.ts`.
         "may_set": principal.is_manager_or_owner,
         "people": ([{"user_id": u.user_id, "name": u.name, "role": u.role}
                     for u in people.values() if u.active]
                    if principal.is_manager_or_owner else [])},
        th=th,
        sources_differ=companies.count > 1,
        group=group_scope.ref(group),
        empty_reason=None)


class CreditLimitIn(BaseModel):
    """The credit extended to one account."""

    customer_id: str = Field(min_length=1)
    #: Zero is a real limit — this account ships against cash. Withdrawing one
    #: is a DELETE, never a zero.
    amount: Decimal = Field(ge=0, le=credit.MAX_LIMIT)
    note: Optional[str] = Field(default=None, max_length=512)


@router.put("/credit-limits", status_code=status.HTTP_200_OK)
def set_credit_limit(body: CreditLimitIn,
                     principal: Principal = Depends(require_manager_or_owner),
                     session: Session = Depends(get_session)) -> dict:
    """Record how much credit this account has.

    Manager and above. Reading a limit is everyone's business — a salesperson
    chasing their own overdue accounts needs it — but deciding one is a
    commercial position, scoped exactly like an agreed payment term.

    An upsert on the customer rather than an insert. A limit gets revised, and a
    second row for the same account would make "the limit" a question about
    which row won; an order cannot be held or released on an ambiguous answer.
    """
    org = principal.organization_id
    try:
        amount = credit.validate(body.amount)
    except credit.InvalidLimit as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    customer = session.get(models.Customer, body.customer_id)
    if customer is None or customer.organization_id != org:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such customer")

    row = session.scalar(
        select(models.CustomerCreditLimit).where(
            models.CustomerCreditLimit.organization_id == org,
            models.CustomerCreditLimit.customer_id == body.customer_id))
    if row is None:
        row = models.CustomerCreditLimit(organization_id=org,
                                         customer_id=body.customer_id)
        session.add(row)
    row.amount = amount
    row.note = body.note
    row.set_by_user_id = principal.user_id
    session.flush()
    return {"customer_id": row.customer_id, "limit": float(amount),
            "has_limit": True, "note": row.note}


@router.delete("/credit-limits/{customer_id}", status_code=status.HTTP_200_OK)
def clear_credit_limit(customer_id: str,
                       principal: Principal = Depends(require_manager_or_owner),
                       session: Session = Depends(get_session)) -> dict:
    """Withdraw the limit. Not the same as setting it to zero.

    A withdrawn limit means nobody has decided what this account may owe, which
    is where most of the book sits. A zero limit means somebody decided it ships
    against cash. Those are different instructions to the person holding the
    order, so they are different states — and the second one would be a standing
    hold on an account nobody meant to stop.
    """
    org = principal.organization_id
    row = session.scalar(
        select(models.CustomerCreditLimit).where(
            models.CustomerCreditLimit.organization_id == org,
            models.CustomerCreditLimit.customer_id == customer_id))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "No credit limit on record for that customer")
    session.delete(row)
    session.flush()
    return {"customer_id": customer_id, "cleared": True, "has_limit": False}


class AccountOwnerIn(BaseModel):
    """Who owns one account."""

    customer_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    note: Optional[str] = Field(default=None, max_length=512)


@router.put("/account-owners", status_code=status.HTTP_200_OK)
def set_account_owner(body: AccountOwnerIn,
                      principal: Principal = Depends(require_manager_or_owner),
                      session: Session = Depends(get_session)) -> dict:
    """Put an account in somebody's book.

    Manager and above: handing an account to a person decides what they see and
    what they are paid on, and a salesperson assigning accounts to themselves is
    not an assignment.

    Zoho's own salesperson is left exactly as it is on ``assigned_user_id``.
    Both are shown, because "assigned here" and "whoever Zoho had on the last
    invoice" are different claims — and because the sync will keep rewriting its
    half, which is the whole reason this is a separate table.
    """
    org = principal.organization_id
    customer = session.get(models.Customer, body.customer_id)
    if customer is None or customer.organization_id != org:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such customer")
    user = session.get(models.User, body.user_id)
    if user is None or user.organization_id != org or not user.active:
        # An account filed under somebody who cannot sign in is invisible to
        # whoever should be acting on it — the same failure the sync refuses.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such active user")

    row = session.scalar(
        select(models.CustomerAccountOwner).where(
            models.CustomerAccountOwner.organization_id == org,
            models.CustomerAccountOwner.customer_id == body.customer_id))
    if row is None:
        row = models.CustomerAccountOwner(organization_id=org,
                                          customer_id=body.customer_id)
        session.add(row)
    row.user_id = user.user_id
    row.note = body.note
    row.set_by_user_id = principal.user_id
    session.flush()
    follow_owner(session, customer)
    return {"customer_id": row.customer_id, "owner_user_id": row.user_id,
            "owner_name": user.name, "owner_source": ownership.TYPED,
            "synced_user_id": customer.assigned_user_id}


@router.delete("/account-owners/{customer_id}", status_code=status.HTTP_200_OK)
def clear_account_owner(customer_id: str,
                        principal: Principal = Depends(require_manager_or_owner),
                        session: Session = Depends(get_session)) -> dict:
    """Withdraw the assignment and fall back to Zoho's salesperson.

    A real operation rather than "assign it to whoever Zoho currently names":
    those are different states. Typing today's synced answer would freeze it
    against a book that keeps moving, and the next invoice would leave the
    account with somebody who no longer sells to them.
    """
    org = principal.organization_id
    row = session.scalar(
        select(models.CustomerAccountOwner).where(
            models.CustomerAccountOwner.organization_id == org,
            models.CustomerAccountOwner.customer_id == customer_id))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "That account has no assignment on record")
    session.delete(row)
    session.flush()
    customer = session.get(models.Customer, customer_id)
    if customer is not None:
        follow_owner(session, customer)
    fell_back = ownership.effective(None,
                                    customer.assigned_user_id if customer else None)
    return {"customer_id": customer_id, "cleared": True,
            "owner_user_id": fell_back.user_id if fell_back else None,
            "owner_source": fell_back.source if fell_back else None}


class SlabIn(BaseModel):
    """One rung of the scheme attached to a target: buy this much, earn this rate."""

    threshold: Decimal = Field(ge=0)
    #: A ratio — ``0.025`` is two and a half percent. Bounded here only against
    #: nonsense; ``schemes.validate`` owns what a *set* of them may mean.
    rate: Decimal = Field(gt=0, le=1)


class TargetIn(BaseModel):
    """One principal's number for one period, and what hitting it pays."""

    vendor_id: str = Field(min_length=1)
    period_start: date
    period_end: date
    amount: Decimal = Field(ge=0)
    basis: str = Field(default=dependency.ON_PURCHASE)
    note: Optional[str] = Field(default=None, max_length=512)
    #: The whole scheme, every time. A PUT states the target's full state, so an
    #: empty list clears the scheme rather than leaving whatever was there —
    #: a partial write here would make "the rebate" a question about which
    #: request last touched which rung.
    slabs: list[SlabIn] = Field(default_factory=list, max_length=schemes.MAX_SLABS)


@router.put("/targets", status_code=status.HTTP_200_OK)
def set_vendor_target(body: TargetIn,
                      principal: Principal = Depends(require_manager_or_owner),
                      session: Session = Depends(get_session)) -> dict:
    """Record what a principal expects, for one period, and what hitting it pays.

    An upsert on (vendor, period, basis) rather than an insert: a target gets
    revised, and a second row for the same quarter would make "the target" a
    question about which row won.

    The scheme travels with the target rather than having a write path of its
    own. A rebate with no number to hit is not a scheme, and two endpoints would
    let one be saved without the other — which is how a screen ends up showing a
    rate against a period nobody set. The slab set is **replaced** on every
    write, for the same reason the target row is: what arrives is the whole
    state, so a rung that was removed is gone rather than surviving because
    nothing mentioned it.
    """
    org = principal.organization_id
    if body.basis not in (dependency.ON_PURCHASE, dependency.ON_SALES):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "basis must be PURCHASE or SALES")
    if body.period_end < body.period_start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "the period ends before it starts")
    vendor = session.get(models.Vendor, body.vendor_id)
    if vendor is None or vendor.organization_id != org:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such supplier")
    # Validated before anything is written, so a scheme that cannot mean a
    # rebate does not leave a target behind it with the old slabs deleted.
    scheme: Optional[schemes.Scheme] = None
    if body.slabs:
        try:
            scheme = schemes.validate((s.threshold, s.rate) for s in body.slabs)
        except schemes.InvalidScheme as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                str(e)) from e

    row = session.scalar(
        select(models.VendorTarget).where(
            models.VendorTarget.organization_id == org,
            models.VendorTarget.vendor_id == body.vendor_id,
            models.VendorTarget.period_start == body.period_start,
            models.VendorTarget.period_end == body.period_end,
            models.VendorTarget.basis == body.basis))
    if row is None:
        row = models.VendorTarget(
            organization_id=org, vendor_id=body.vendor_id,
            period_start=body.period_start, period_end=body.period_end,
            basis=body.basis)
        session.add(row)
    row.amount = body.amount
    row.note = body.note
    row.set_by_user_id = principal.user_id
    session.flush()

    _replace_slabs(session, org, row.target_id, scheme,
                   set_by_user_id=principal.user_id)
    session.flush()
    return {"target_id": row.target_id, "vendor_id": row.vendor_id,
            "amount": float(row.amount), "basis": row.basis,
            "period_start": row.period_start.isoformat(),
            "period_end": row.period_end.isoformat(),
            "slabs": [] if scheme is None else scheme.to_dict()["slabs"]}


def _replace_slabs(session: Session, org: str, target_id: str,
                   scheme: Optional[schemes.Scheme], *,
                   set_by_user_id: Optional[str]) -> None:
    """The scheme on one target, as the rows that say it. Replaced, not merged."""
    for old in session.scalars(
            select(models.VendorSchemeSlab).where(
                models.VendorSchemeSlab.target_id == target_id)).all():
        session.delete(old)
    # Flushed between the delete and the insert or the unique constraint on
    # (target, threshold) fires against rows this statement is about to remove.
    session.flush()
    for slab in (scheme.slabs if scheme else ()):
        session.add(models.VendorSchemeSlab(
            organization_id=org, target_id=target_id,
            threshold_amount=slab.threshold, rate=slab.rate,
            set_by_user_id=set_by_user_id))


def _schemes_by_target(session: Session, org: str) -> dict[str, schemes.Scheme]:
    """Every scheme on record, keyed by the target it hangs off.

    Read back through ``schemes.validate`` rather than assembled directly: the
    ordering and the rising-rate rule are properties of a scheme, not of the
    write path, and a row edited in the database by hand should surface as a
    refusal rather than as a quietly wrong rebate.
    """
    rungs: dict[str, list[tuple[Decimal, Decimal]]] = {}
    for row in session.scalars(
            select(models.VendorSchemeSlab).where(
                models.VendorSchemeSlab.organization_id == org)).all():
        rungs.setdefault(row.target_id, []).append(
            (Decimal(row.threshold_amount), Decimal(row.rate)))
    out: dict[str, schemes.Scheme] = {}
    for target_id, pairs in rungs.items():
        try:
            out[target_id] = schemes.validate(pairs)
        except schemes.InvalidScheme:
            log.warning("scheme on target %s is not readable; omitted", target_id)
    return out


@router.get("/targets")
def list_vendor_targets(principal: Principal = Depends(require_manager_or_owner),
                        session: Session = Depends(get_session)) -> dict:
    """Every target on record with its scheme, newest period first."""
    org = principal.organization_id
    vendors = {v.vendor_id: v.name for v in session.scalars(
        select(models.Vendor).where(models.Vendor.organization_id == org)).all()}
    rows = session.scalars(
        select(models.VendorTarget)
        .where(models.VendorTarget.organization_id == org)
        .order_by(models.VendorTarget.period_start.desc())).all()
    by_target = _schemes_by_target(session, org)
    return {
        "targets": [
            {"target_id": r.target_id, "vendor_id": r.vendor_id,
             "vendor_label": vendors.get(r.vendor_id, r.vendor_id),
             "period_start": r.period_start.isoformat(),
             "period_end": r.period_end.isoformat(),
             "basis": r.basis, "amount": float(r.amount or 0), "note": r.note,
             # The editor reads this back to fill its rows, so a revision starts
             # from what is stored rather than from an empty form that would
             # clear the scheme on save.
             "slabs": ([] if r.target_id not in by_target
                       else by_target[r.target_id].to_dict()["slabs"])}
            for r in rows
        ],
        "vendors": [{"vendor_id": vid, "label": name}
                    for vid, name in sorted(vendors.items(), key=lambda kv: kv[1])],
        "bases": [{"basis": b, "label": label}
                  for b, label in dependency.BASIS_LABEL.items()],
    }


@router.delete("/targets/{target_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_vendor_target(target_id: str,
                         principal: Principal = Depends(require_manager_or_owner),
                         session: Session = Depends(get_session)) -> None:
    row = session.get(models.VendorTarget, target_id)
    if row is None or row.organization_id != principal.organization_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such target")
    # The scheme goes with it. A rebate whose target no longer exists is not
    # merely untidy — it is unreachable, since every read of a scheme starts
    # from the target it hangs off.
    _replace_slabs(session, row.organization_id, target_id, None,
                   set_by_user_id=principal.user_id)
    session.delete(row)


# ── principal schemes: what hitting the number is worth ─────────────────────
#
# Manager and above, and for the same reason ``/supply`` and ``/payables`` are:
# purchase spend is cost by another name, and a rebate is a percentage of it.
# Scoped by the role rather than by field-stripping because there is nothing
# left of this screen once the money is removed.
#
# The target half is not recomputed here. ``dependency.progress_of`` owns
# actual-against-target, pace and the run rate that closes the gap; this
# endpoint calls it and adds the two things it deliberately does not do — what
# the scheme pays, and where the period lands if the book keeps buying at the
# rate it has.


def _purchase_lines(session: Session, org: str) -> list[tuple[str, date, Decimal, str]]:
    """Every cost line that names a supplier: (vendor, date, amount, bill).

    Money as ``Decimal`` all the way from the column, because a rebate is a rate
    times this sum and the number it produces has to agree with a principal's
    own statement to the paise.

    The bill reference is the ``bill_id`` half of ``CostRecord.external_ref``,
    which ``ingestion/normalize.normalize_bill`` writes as ``bill:line``. It is
    evidence rather than money: a fortnight of purchasing whose whole total came
    off one order is not a rate, and the projection floor needs to be able to
    see that.
    """
    return [
        (r.vendor_id, r.date,
         Decimal(r.qty or 0) * Decimal(r.unit_cost or 0),
         (r.external_ref or "").split(":")[0])
        for r in session.execute(
            select(models.CostRecord.vendor_id, models.CostRecord.date,
                   models.CostRecord.qty, models.CostRecord.unit_cost,
                   models.CostRecord.external_ref)
            .where(models.CostRecord.organization_id == org,
                   models.CostRecord.vendor_id.is_not(None))).all()
    ]


@router.get("/schemes")
def principal_schemes(principal: Principal = Depends(require_manager_or_owner),
                      session: Session = Depends(get_session)) -> dict:
    """Every live target with its rebate: secured, at stake, and where it lands.

    Only the periods ``as_of`` falls inside. A quarter that closed in March is
    settled — the principal has paid or has not — and a wall of finished periods
    would bury the one thing this screen exists for, which is the number still
    winnable this quarter.

    Which target is live is ``dependency.current_target``'s answer, not a second
    one: the shortest covering period wins, so a quarter set inside an annual
    number is what gets chased.
    """
    org, snapshot, th = _context(session, principal)
    as_of = _as_of(snapshot)
    if as_of is None:
        return _no_data(th, "target progress")

    targets = _targets(session, org)
    live = {t.vendor_id: t for t in
            (dependency.current_target(vendor_id, targets, as_of)
             for vendor_id in {t.vendor_id for t in targets})
            if t is not None}
    if not live:
        return _envelope(
            {"rows": [], "at_stake_total": 0.0, "as_of": as_of.isoformat()},
            th=th,
            empty_reason=("No principal has a target covering today. Nothing in "
                          "Zoho holds one, so they are typed in — add this "
                          "quarter's numbers and their schemes and this fills "
                          "in."))

    purchases = _purchase_lines(session, org)
    # Sell-through targets are measured on sales of that maker's product, which
    # is the one figure here that runs through the manufacturer fallback. That
    # is correct and it is stated in ``commercial/principals.py``: what a
    # sell-through target measures *is* sales of their product. A purchase
    # target never touches this map.
    needs_sales = any(t.basis == dependency.ON_SALES for t in live.values())
    vendor_of = (_principal_ids(_principal_of_product(session, org))
                 if needs_sales else {})

    by_target = _schemes_by_target(session, org)
    names = _vendor_names(session, org)
    rows = []
    for vendor_id, target in live.items():
        on_purchase = target.basis == dependency.ON_PURCHASE
        if on_purchase:
            lines = [(amount, bill) for vid, day, amount, bill in purchases
                     if vid == vendor_id and target.covers(day)]
        else:
            lines = [(Decimal(s.line_revenue),
                      (s.source_ref or {}).get("record_id") or s.external_ref)
                     for s in snapshot.sales
                     if vendor_of.get(s.product_id) == vendor_id
                     and target.covers(s.date)]
        # Σ amount, never an average of anything: a target is a total and the
        # rebate is a rate on that total.
        actual = sum((amount for amount, _ in lines), Decimal("0"))
        documents = len({ref for _, ref in lines if ref})

        rows.append({
            "vendor_id": vendor_id,
            "label": names.get(vendor_id) or f"Unnamed supplier (id {vendor_id})",
            "target_id": target.target_id,
            # Actual, pace and the run rate that closes the gap — computed
            # where they already are, not restated here.
            "progress": dependency.progress_of(
                vendor_id, targets, as_of,
                purchased=float(actual) if on_purchase else 0.0,
                sold=0.0 if on_purchase else float(actual)),
            "rebate": schemes.outlook(
                target, by_target.get(target.target_id or ""),
                actual=actual, documents=documents, as_of=as_of),
        })

    # Behind pace first: the wall answers "where does this month go", and that is
    # only true if the principal furthest off their own pace leads it.
    rows.sort(key=lambda r: ((r["progress"] or {}).get("achieved") or 0.0)
              - ((r["progress"] or {}).get("period_elapsed") or 0.0))
    companies = Companies(session, org)
    companies.stamp(rows, index_of(session, org, models.Vendor), by="vendor_id")
    return _envelope(
        {"rows": rows,
         # What the quarter is worth if every principal's next rung is reached.
         # A sum of uplifts, so nothing already secured is counted into it.
         "at_stake_total": round(sum(r["rebate"]["at_stake"] or 0.0
                                     for r in rows), 2),
         "as_of": as_of.isoformat()},
        th=th,
        empty_reason=None,
        sources_differ=companies.count > 1,
        floors={"min_elapsed_days": schemes.MIN_ELAPSED_DAYS,
                "min_documents": schemes.MIN_DOCUMENTS})


# ── the catalogue: which line each item belongs to ──────────────────────────
#
# The last mile of category coverage. Three of the four sources resolve
# themselves — an override, the catalogue's own word, the tariff code, the
# supplier's dominant line — and whatever is left needs a person. This is where
# that person works.
#
# Manager and above: placing an item in a line is policy, and it moves every
# figure on the mix grid and the coverage facet on every bond.
#
# **Ordered by the money running through the item, not alphabetically.** A
# catalogue has thousands of items and almost nobody will place them all; the
# useful property is that placing the first ten closes most of the gap, and that
# is only true if the list leads with the ones revenue actually flows through.


@router.get("/catalogue")
def catalogue_lines(unplaced_only: bool = Query(True),
                    group: Optional[groups.ResolvedGroup] =
                    Depends(group_scope.item_group),
                    principal: Principal = Depends(require_manager_or_owner),
                    session: Session = Depends(get_session)) -> dict:
    """Every item's line, where it came from, and what it is worth placing.

    **``group`` narrows to a set of items**, and the coverage figures below are
    then that group's — "of the items in this group, what share of the revenue
    is unplaced". That is the whole reason the snapshot is bounded by
    ``sales_for_products`` rather than filtered afterwards: the denominator has
    to move with the numerator, and a percentage computed over the whole book
    and printed under a group's name is the shape of wrong number that comes
    with an explanation attached.

    The bound is safe *here* in a way it would not be on a customer screen —
    see ``load_snapshot``, which spells out what a sales-by-product bound does
    to a per-customer figure. Nothing on this screen is per customer.
    """
    org, snapshot, th = _context(
        session, principal,
        **({"sales_for_products": group.entity_ids} if group is not None else {}))
    principal_of = _principal_of_product(session, org)
    vendor_of = _principal_ids(principal_of)
    lines_of = _category_of(session, org, th, vendor_of)

    overrides = {
        row.product_id: row for row in session.scalars(
            select(models.ItemCategoryOverride).where(
                models.ItemCategoryOverride.organization_id == org)).all()
    }
    revenue: dict[str, float] = {}
    for row in snapshot.sales:
        revenue[row.product_id] = revenue.get(row.product_id, 0.0) + float(row.line_revenue)

    products = list(session.scalars(
        select(models.Product).where(models.Product.organization_id == org)).all())
    if group is not None:
        # The rows and the coverage denominator have to be the same set. The
        # snapshot above is already bounded to the group; filtering the item
        # list here is the other half, and leaving it out would list the whole
        # catalogue against revenue counted only for the group's part of it.
        allowed = set(groups.narrow([p.product_id for p in products], group))
        products = [p for p in products if p.product_id in allowed]
        lines_of = {pid: r for pid, r in lines_of.items() if pid in allowed}

    rows = []
    for p in products:
        resolved = lines_of.get(p.product_id)
        if resolved is None:
            continue
        if unplaced_only and resolved.known:
            continue
        # Whose product this is, and on what evidence. Both, because "supplier:
        # Kennametal" reads identically whether a bill proves it or the item
        # master merely says so, and somebody correcting a catalogue needs to
        # know which of those they are looking at before they trust it.
        whose = principal_of.get(p.product_id)
        rows.append({
            "product_id": p.product_id,
            "name": p.name,
            "hsn": p.hsn,
            "heading": cat.heading_of(p.hsn),
            "zoho_category": p.category,
            "category": resolved.category,
            "label": cat.LABELS[resolved.category],
            "source": resolved.source,
            "source_label": cat.SOURCE_LABEL[resolved.source],
            "overridden": p.product_id in overrides,
            "note": overrides[p.product_id].note if p.product_id in overrides else None,
            "manufacturer": p.manufacturer,
            "supplier": whose.name if whose and whose.known else None,
            "supplier_source": whose.source if whose else principals.BY_NOTHING,
            "supplier_source_label": principals.SOURCE_LABEL[
                whose.source if whose else principals.BY_NOTHING],
            "revenue": round(revenue.get(p.product_id, 0.0), 2),
        })
    # The biggest first. Placing the item nothing sells is busywork; placing the
    # one a tenth of revenue runs through is the whole job.
    rows.sort(key=lambda r: -r["revenue"])

    unplaced_revenue = sum(
        revenue.get(pid, 0.0) for pid, r in lines_of.items() if not r.known)
    total_revenue = sum(revenue.values())
    return _envelope(
        {"items": rows,
         "lines": cat.lines(),
         "catalogue": cat.coverage_report(lines_of),
         "principals": principals.coverage_report(principal_of, revenue),
         # What placing the rest is worth. A coverage percentage counted in
         # *items* can look alarming while the unplaced ones sell nothing —
         # this is the number that says whether the work matters.
         "unplaced_revenue": round(unplaced_revenue, 2),
         "unplaced_revenue_share": (round(unplaced_revenue / total_revenue, 4)
                                    if total_revenue else None)},
        th=th,
        group=group_scope.ref(group),
        empty_reason=(None if rows else
                      (group_scope.empty_note(group, "item")
                       or ("Every item that has traded is placed in a line."
                           if unplaced_only else
                           "No items have been synced yet."))))


class ItemLineIn(BaseModel):
    category: str = Field(min_length=1)
    note: Optional[str] = Field(default=None, max_length=512)


@router.put("/catalogue/{product_id}")
def set_item_line(product_id: str, body: ItemLineIn,
                  principal: Principal = Depends(require_manager_or_owner),
                  session: Session = Depends(get_session)) -> dict:
    """Place an item in a line by hand. Beats every other source."""
    org = principal.organization_id
    if body.category not in cat.ORDER:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"category must be one of {', '.join(cat.ORDER)}")
    product = session.get(models.Product, product_id)
    if product is None or product.organization_id != org:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such item")

    row = session.scalar(
        select(models.ItemCategoryOverride).where(
            models.ItemCategoryOverride.organization_id == org,
            models.ItemCategoryOverride.product_id == product_id))
    if row is None:
        row = models.ItemCategoryOverride(organization_id=org,
                                          product_id=product_id)
        session.add(row)
    row.category = body.category
    row.note = body.note
    row.set_by_user_id = principal.user_id
    session.flush()
    return {"product_id": product_id, "category": row.category,
            "label": cat.LABELS[row.category], "source": cat.BY_OVERRIDE}


@router.delete("/catalogue/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
def clear_item_line(product_id: str,
                    principal: Principal = Depends(require_manager_or_owner),
                    session: Session = Depends(get_session)) -> None:
    """Drop the override and let the automatic sources speak again."""
    row = session.scalar(
        select(models.ItemCategoryOverride).where(
            models.ItemCategoryOverride.organization_id == principal.organization_id,
            models.ItemCategoryOverride.product_id == product_id))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No override on that item")
    session.delete(row)


# ── the simulator ───────────────────────────────────────────────────────────
class SimulationRequest(BaseModel):
    scenario: str = Field(
        ..., description=("PRICE_CHANGE | MARGIN_FLOOR | CUSTOMER_RECOVERY | "
                          "INVENTORY_CHANGE | SUPPLIER_DELAY"))
    # ── inventory change ────────────────────────────────────────────────────
    #: How much of each line moves, and what it takes to move it. Both are the
    #: user's assumptions; neither is guessed at.
    share_moved: float = Field(1.0, ge=0.0, le=1.0)
    discount: float = Field(0.0, ge=0.0, le=1.0)
    #: Restrict to one band of the shelf — DEAD, SLOW, HEALTHY or UNKNOWN.
    #: Absent means the whole shelf. UNKNOWN is accepted so a scenario can be
    #: run over "too new to judge" deliberately; it is never folded into DEAD,
    #: which is the whole point of the band existing.
    band: Optional[str] = Field(None, pattern="^(DEAD|SLOW|HEALTHY|UNKNOWN)$")
    # ── supplier delay ──────────────────────────────────────────────────────
    delay_days: int = Field(30, ge=1, le=365)
    price_change_pct: Optional[float] = Field(None, ge=-0.9, le=2.0)
    assumed_volume_change: float = Field(0.0, ge=-1.0, le=2.0)
    floor: Optional[float] = Field(None, ge=0.0, lt=1.0)
    #: Who to win back. Empty means everybody who has gone quiet: the customers
    #: the home page counts, whose "Model it" opens this scenario.
    customer_ids: list[str] = Field(default_factory=list)
    recovery_share: float = Field(1.0, ge=0.0, le=1.0)
    # Scope: leaving both unset simulates the whole book.
    customer_id: Optional[str] = None
    product_id: Optional[str] = None


@router.get("/simulate/scenarios")
def scenarios(principal: Principal = Depends(require_manager_or_owner),
              session: Session = Depends(get_session)) -> dict:
    """What can be simulated, and what cannot — with the reason."""
    _org, _snapshot, th = _labels_only(session, principal)
    return _envelope(
        {"available": [
            {"scenario": simulate.PRICE_CHANGE, "label": "Price change",
             "inputs": ["price_change_pct", "assumed_volume_change"]},
            {"scenario": simulate.INVENTORY_CHANGE, "label": "Clear stock",
             "inputs": ["band", "share_moved", "discount"]},
            {"scenario": simulate.SUPPLIER_DELAY, "label": "Supplier delay",
             "inputs": ["delay_days"]},
            {"scenario": simulate.MARGIN_FLOOR, "label": "Lift to a margin floor",
             "inputs": ["floor"]},
            {"scenario": simulate.CUSTOMER_RECOVERY, "label": "Win back customers",
             "inputs": ["customer_ids", "recovery_share"]},
         ],
         "unavailable": [dict(u) for u in simulate.UNAVAILABLE]},
        th=th)


def _state_scenario(session: Session, org: str, th, body: "SimulationRequest",
                    snapshot) -> dict:
    """The two scenarios that read Business State rather than metric rows.

    Loaded here and passed in as plain data, so ``simulate`` stays a set of
    functions of its inputs — the same arrangement the stock screen has with
    ``stock.lines_from_state``, and the reason ``commercial/`` still imports
    neither ``state/`` nor a session.
    """
    on = state_engine.latest_as_of(session, org, INVENTORY)
    if on is None:
        return {"scenario": body.scenario, "empty_reason": (
            "Business state has not been folded yet. It is built at the end of "
            "every sync — run one, and this scenario can be computed.")}
    as_of = _as_of(snapshot) or clock.today(th.timezone)
    carrying = stock.Carrying(annual_pct=th.carrying_cost_annual_pct,
                              dead_days=th.dead_stock_days,
                              slow_days=th.slow_stock_days,
                              rate_is_published=th.carrying_rate_is_published)

    if body.scenario == simulate.INVENTORY_CHANGE:
        states = state_engine.load(session, org, INVENTORY, on)
        shelf = stock.lines_from_state(
            states, labels=snapshot.product_names, buyers={}, with_cost=True)
        # Band the same way the Stock screen does, so a scenario run against
        # "dead stock" covers exactly the rows that screen calls dead.
        if body.band:
            shelf = [ln for ln in shelf if ln.health(as_of, carrying) == body.band]
        return simulate.inventory_change(
            [simulate.ShelfLine(product_id=ln.product_id, label=ln.label,
                                on_hand=ln.on_hand,
                                purchase_rate=ln.purchase_rate,
                                idle_days=ln.idle_days(as_of))
             for ln in shelf],
            monthly_carrying_pct=carrying.monthly_pct,
            share=body.share_moved, discount=body.discount)

    commitments = state_engine.load(session, org, COMMITMENTS, on)
    vendors = {v.vendor_id: v for v in session.scalars(
        select(models.Vendor).where(models.Vendor.organization_id == org)).all()}
    agreed = _agreed_terms(session, org)
    return simulate.supplier_delay(
        [simulate.OpenCommitment(
            vendor_id=key,
            label=(vendors[key].name if key in vendors
                   # An order whose supplier the vendor pull did not return is
                   # still an order. Named honestly rather than dropped.
                   else "Supplier not in the contact list"),
            open_orders=int(value.get("open_purchase_orders") or 0),
            open_value=float(value.get("open_purchase_value") or 0),
            oldest_open_on=value.get("oldest_open_purchase_on"),
            # The agreed term where one exists. "What if we delayed suppliers
            # by N days" is only answerable against the terms we are actually
            # on, not the ones the ERP's dropdown could express.
            payment_terms_days=vendor_terms.effective_days(
                agreed.get(key),
                getattr(vendors.get(key), "payment_terms_days", None)))
         for key, value in commitments.items()
         if value.get("direction") == "supplier"],
        days=body.delay_days, as_of=as_of)


def _quiet_customers(session: Session, principal: Principal) -> list[str]:
    rows, names, as_of, _folded = _flow_rows(session, principal)
    if as_of is None:
        return []
    quiet = cohorts.dormancy(rows, names, as_of, limit=None)
    return [c["customer_id"] for c in quiet["customers"]]


@router.post("/simulate")
def run_simulation(body: SimulationRequest,
                   principal: Principal = Depends(require_manager_or_owner),
                   session: Session = Depends(get_session)) -> dict:
    """Deterministic scenario arithmetic. Same inputs, same answer, every time."""
    org, snapshot, th = _labels_only(session, principal)

    # The two state-backed scenarios come first: they read folded state rather
    # than CustomerItemMetric, so loading the metric lines for them would be a
    # scan for nothing.
    if body.scenario in (simulate.INVENTORY_CHANGE, simulate.SUPPLIER_DELAY):
        return _envelope(_state_scenario(session, org, th, body, snapshot),
                         th=th)

    lines = simulate.load_lines(session, org, customer_id=body.customer_id,
                                product_id=body.product_id,
                                customer_names=snapshot.customer_names,
                                product_names=snapshot.product_names)
    if not lines:
        return _no_data(th, "this scenario")

    if body.scenario == simulate.PRICE_CHANGE:
        if body.price_change_pct is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "price_change_pct is required for PRICE_CHANGE.")
        result = simulate.price_change(
            lines, pct=body.price_change_pct,
            assumed_volume_change=body.assumed_volume_change)
    elif body.scenario == simulate.MARGIN_FLOOR:
        result = simulate.margin_floor(
            lines, floor=body.floor if body.floor is not None else th.margin_floor)
    elif body.scenario == simulate.CUSTOMER_RECOVERY:
        result = simulate.customer_recovery(
            lines, customer_ids=body.customer_ids or _quiet_customers(
                session, principal),
            recovery_share=body.recovery_share)
    else:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"{body.scenario!r} is not a scenario this platform can compute. "
            "Supported: PRICE_CHANGE, MARGIN_FLOOR, CUSTOMER_RECOVERY, "
            "INVENTORY_CHANGE, SUPPLIER_DELAY.")

    return _envelope(result, th=th,)


# ── the morning read ────────────────────────────────────────────────────────
#
# An assembly, not a computation. Every figure below is produced by the builder
# that the screen owning it already uses, and this endpoint's whole job is to
# load those inputs once and hand the results to `daily.assemble`. The moment
# it starts working a number out for itself is the moment this page and the
# Cash screen can disagree about what "overdue" means.

def _sync_dict(run: Optional[models.SyncRun],
               status: Optional[str] = None) -> Optional[dict]:
    if run is None:
        return None
    return {
        "status": status or run.status,
        "started_at": clock.iso(run.started_at),
        "finished_at": clock.iso(run.finished_at),
    }


def _syncs(session: Session, org: str,
           company: Optional[models.ZohoConnection] = None, name: str = "",
           ) -> tuple[Optional[dict], Optional[dict], daily_view.CompanySync]:
    """The most recent sync, the one before it, and where that leaves the books.

    Two, because the "what moved" band reports the window *between* them: the
    rows the latest run brought in that the run before it had not.

    Of one ``company``: its own runs, and the runs that read every company at
    once and started after it was connected. Such a run records how each
    company's own part of it ended, and that is the word taken here: one company
    refusing its sign-in says nothing about the others. Where the run recorded
    none — it stopped before reaching the company, or is from before this was
    kept — its own status stands. Without ``company``, every run of the
    organization.
    """
    ended_as: Any = models.SyncRun.status
    runs = (select(models.SyncRun)
            .where(models.SyncRun.organization_id == org)
            .order_by(models.SyncRun.started_at.desc()))
    if company is not None:
        ended_as = func.coalesce(
            models.SyncRun.notes[
                (COMPANIES_NOTE, company.connection_id, "status")].as_string(),
            models.SyncRun.status)
        runs = runs.where(or_(
            models.SyncRun.connection_id == company.connection_id,
            and_(models.SyncRun.connection_id.is_(None),
                 models.SyncRun.started_at >= company.created_at)))
    latest = session.scalars(runs.limit(2)).all()
    ended = session.execute(
        runs.add_columns(ended_as)
        .where(models.SyncRun.status.not_in(SYNC_IN_PROGRESS)).limit(1)).first()
    good = session.scalars(runs.where(
        models.SyncRun.status.not_in(SYNC_IN_PROGRESS), ended_as == "OK")
        .limit(1)).first()
    return (
        _sync_dict(latest[0] if latest else None),
        _sync_dict(latest[1] if len(latest) > 1 else None),
        daily_view.CompanySync(
            company=name, last_sync=_sync_dict(*ended) if ended else None,
            good_at=clock.iso(good.finished_at or good.started_at) if good else None,
            running=bool(latest) and latest[0].status in SYNC_IN_PROGRESS))


def _moved_since(session: Session, org: str, since: datetime,
                 companies: Companies,
                 until: Optional[datetime] = None,
                 on_document_dates: bool = False,
                 since_by_company: Optional[dict[str, datetime]] = None) -> dict[str, Any]:
    """What moved in the window, by kind and by company — with two calendars.

    The default reading is keyed on ``created_at`` — when PIE first wrote the
    row. A purchase order dated last week that arrived in this morning's sync
    belongs in this morning's briefing, because it is new to the reader. That
    makes the band "what the platform learned", a different claim from "what
    the business did", and the screen says so.

    ``on_document_dates`` switches to the document's own date, and exists
    because the default reading is wrong for exactly the control that looks
    most natural: somebody pressing **Today** the morning after a first sync
    was shown the entire book, because every row the platform holds was
    "first seen" that day. Technically true, useless, and — worse — it reads
    as data. A person choosing a day means invoices *dated* that day and
    payments *received* that day; the ingest calendar is only the right answer
    when nobody chose one. Customers and items stay on ``created_at`` in both
    modes — a master record has no business date to be counted by — and their
    tiles say "first seen" either way.

    ``since_by_company`` starts each company's ingest window at its own previous
    sync, ``since`` being for rows of none of them. Three companies pulled one
    after another each finish minutes apart, and one window for all three opened
    when the second had finished and counted only the last.

    Counted per company here rather than split out of a builder's list: those
    lists are capped, so a breakdown taken from one would not add up to its own
    headline.
    """
    spec: list[tuple[str, Any, Optional[str], Optional[str]]] = [
        ("invoices", models.InvoiceDoc, "total", "date"),
        # `amount_applied`, not `amount` — the column check below silently
        # dropped the sum for years because the name was guessed wrong, so the
        # "Payments received" tile counted receipts and never said how much.
        ("payments", models.PaymentApplication, "amount_applied", "paid_on"),
        ("purchase_orders", models.PurchaseOrderDoc, "total", "date"),
        # What was offered. Absent from this list until somebody reported a
        # sync as broken because of it: the pull reads quotes and nothing
        # counted them here, so a book with 290 estimates and a connection
        # refused the estimates scope produced the same tiles.
        ("erp_quotes", models.QuoteDoc, "total", "date"),
        ("customers", models.Customer, None, None),
        ("products", models.Product, None, None),
    ]
    out: dict[str, Any] = {}
    for key, model, amount_col, date_col in spec:
        if not hasattr(model, "created_at"):
            continue
        has_conn = hasattr(model, "connection_id")
        cols: list[Any] = [func.count()]
        if amount_col is not None and hasattr(model, amount_col):
            cols.append(func.sum(getattr(model, amount_col)))
        group = [model.connection_id] if has_conn else []
        bounds = [model.organization_id == org]
        if on_document_dates and date_col is not None:
            business_date = getattr(model, date_col)
            bounds.append(business_date >= since.date())
            if until is not None:
                bounds.append(business_date <= until.date())
        else:
            own = since_by_company or {} if has_conn else {}
            bounds.append(or_(
                *(and_(model.connection_id == conn, model.created_at >= start)
                  for conn, start in own.items()),
                and_(or_(model.connection_id.is_(None),
                         model.connection_id.not_in(list(own))) if own else true(),
                     model.created_at >= since)))
            # Inclusive at the top: ``until`` already carries end-of-day when
            # the caller chose a date, so a strict `<` here would drop
            # everything that arrived on the last day of the range asked for.
            if until is not None:
                bounds.append(model.created_at <= until)
        rows = session.execute(
            select(*group, *cols).where(*bounds).group_by(*group)).all()

        total = 0
        amount = 0.0
        by_company: list[dict[str, Any]] = []
        for row in rows:
            values = list(row)
            conn = values.pop(0) if has_conn else None
            count = int(values[0] or 0)
            total += count
            if len(values) > 1:
                amount += float(values[1] or 0)
            by_company.append({
                "company": companies.label_for(conn), "count": count})
        out[key] = {
            "count": total,
            "amount": round(amount, 2) if amount else None,
            "by_company": sorted(by_company, key=lambda r: r["count"], reverse=True),
        }
    return out


@router.get("/daily")
def daily(moved_from: Optional[date] = Query(None),
          moved_to: Optional[date] = Query(None),
          committed_weeks: int = Query(1, ge=1, le=13),
          principal: Principal = Depends(require_manager_or_owner),
          session: Session = Depends(get_session)) -> dict:
    """The morning read.

    ``moved_from``/``moved_to`` set the window the **What moved** band reports
    over — a single day when only ``moved_from`` is given, an inclusive range
    when both are. They govern that band and no other, which is a deliberate
    limit rather than an unfinished one: the remaining bands are not periods.
    An approval is waiting *now*, an invoice is overdue *now*, a commitment
    lands in the seven days *from now*. "What was overdue last Tuesday" would
    mean reconstructing a past state, which this platform does not do — so a
    date control spanning the whole page would return three numbers that either
    ignored it or lied about it.

    ``committed_weeks`` is the **Committed** band's own horizon, and it is a
    separate control because it is a separate axis: forward, on the dates
    documents already carry, rather than backward over when the platform
    learned of a row. It counts weeks because the cash fold is bucketed by ISO
    week — an arbitrary range would have to be answered approximately, which is
    precision the data does not have. Capped at a quarter, past which the
    committed book is mostly empty and the tile stops saying anything.

    Manager and above, for the same reason `/supply` and `/cashflow` are: two
    of its five bands are cash and supplier exposure, which is purchase cost by
    another name. A salesperson's version is the same assembly with those bands
    not built — worth doing, and not done here, because it wants its own pass
    over what a salesperson's morning actually asks.
    """
    org, snapshot, th = _labels_only(session, principal)
    as_of = _as_of(snapshot) or clock.today(th.timezone)
    companies = Companies(session, org)
    last_sync, previous_sync, whole_book = _syncs(session, org)
    by_company = {
        c.connection_id: _syncs(session, org, c, companies.label_for(c.connection_id))
        for c in session.scalars(
            select(models.ZohoConnection)
            .where(models.ZohoConnection.organization_id == org,
                   models.ZohoConnection.enabled.is_(True)))}

    # ── each band's source, loaded the way its own screen loads it ──────────
    cash: dict[str, Any] = {}
    cash_on = latest_as_of(session, org, CASH_SCHEDULE)
    if cash_on is not None:
        cash = cashflow.project(
            state_engine.load(session, org, CASH_SCHEDULE, cash_on),
            state_engine.load(session, org, COMMITMENTS, cash_on),
            state_engine.load(session, org, RECEIVABLES, cash_on),
            as_of=cash_on, weeks=committed_weeks)

    stock_result: dict[str, Any] = {}
    stock_on = state_engine.latest_as_of(session, org, INVENTORY)
    if stock_on is not None:
        stock_result = stock.build(
            stock.lines_from_state(
                state_engine.load(session, org, INVENTORY, stock_on),
                labels=snapshot.product_names, buyers={}, with_cost=True),
            _as_of(snapshot) or clock.today(th.timezone),
            stock.Carrying(annual_pct=th.carrying_cost_annual_pct,
                           dead_days=th.dead_stock_days,
                           slow_days=th.slow_stock_days,
                           rate_is_published=th.carrying_rate_is_published),
            with_cost=True)

    vendors = {v.vendor_id: v for v in session.scalars(
        select(models.Vendor).where(models.Vendor.organization_id == org)).all()}
    po_rows = session.scalars(
        select(models.PurchaseOrderDoc)
        .where(models.PurchaseOrderDoc.organization_id == org)).all()
    supply_result = supply.build(
        [_supplier_order(po, vendors) for po in po_rows],
        as_of) if po_rows else {}

    # Cadence needs the lines, and is the one genuinely expensive read here.
    _org, full, _th = _context(session, principal)
    cadence_result = (
        cadence.build(full.sales, full.customer_names, _as_of(full),
                      thresholds=load_signal_thresholds())
        if _as_of(full) else {})

    # Role-scoped, and the same function the queue and the nav badge use. This
    # was an unscoped `count(*)` over every PENDING request in the organization,
    # so one role's landing page said 3 while the badge said 2 and exactly 1 was
    # decidable: the tile counted an OWNER-authority below-cost request that
    # `approvals.inbox` deliberately keeps out of a manager's queue, and its
    # "Work through these →" therefore landed on a screen where the third item
    # did not exist and could not be made to appear. One number, from one place.
    approvals_pending = approvals.pending_count(session, principal)

    # The same scope the queue itself applies, for the same reason the approvals
    # count above was fixed: this was an org-wide `count(*)` over every OPEN row,
    # and the screen its "Work through these →" opens is not org-wide.
    #
    # The gap today is QUOTE_CONTEXT, which the queue excludes as on-demand quote
    # support rather than an attention item, and which the count included. This
    # endpoint is manager-or-owner only, so the RESTRICTED types are *not* part
    # of the discrepancy — a salesperson never loads this page. That makes the
    # bug smaller than the approvals one it mirrors, and the fix the same shape:
    # a count and the list it promises to count come from one place.
    #
    # It also stops the gap widening on its own. `decision_list_scope` is where
    # role scoping is decided, so a future role that can open this page inherits
    # its scope here rather than needing somebody to remember this line.
    #
    # Counted from the repository's own list rather than by a parallel aggregate
    # query, so the tile cannot drift from the queue: one scope, one reader. The
    # queue is a worklist a person is expected to finish, so its length is
    # bounded by what it is for.
    decisions_by_band: dict[str, int] = {}
    for row in DecisionRepository(session, org).list(
            status=DecisionStatus.OPEN.value, **decision_queue_scope(principal)):
        decisions_by_band[row.priority_band] = decisions_by_band.get(row.priority_band, 0) + 1

    since, until = daily_view.window_since(last_sync, previous_sync,
                                           now=clock.now(),
                                           frm=moved_from, to=moved_to)
    # A chosen day means business dates; no choice means "since the last
    # sync", by ingest. See `_moved_since` for why the two calendars exist.
    moved = (_moved_since(session, org, since, companies, until=until,
                          on_document_dates=moved_from is not None,
                          since_by_company=None if moved_from is not None else {
                              conn: daily_view.window_since(last, previous, now=clock.now())[0]
                              for conn, (last, previous, _) in by_company.items()})
             if since else {})

    return _envelope(
        daily_view.assemble(
            now=clock.now(), as_of=as_of, state_on=cash_on or stock_on,
            last_sync=last_sync,
            companies=[standing for _, _, standing in by_company.values()] or [whole_book],
            approvals_pending=int(approvals_pending),
            decisions_by_band=decisions_by_band, stock=stock_result,
            supply=supply_result, cadence=cadence_result, cash=cash,
            moved=moved, moved_window=(moved_from, moved_to),
            committed_weeks=committed_weeks,
            currency=th.currency),
        th=th)


# ── statutory payment timing ────────────────────────────────────────────────
#
# Two screens over the same book, both manager-or-owner and both scoped that
# way for the reason ``/payables`` is: what we owe a supplier is purchase cost
# by another name, and this platform does not put cost in front of a
# salesperson. The MSME view additionally carries a cost estimate derived from
# the organization's tax rate, which is RESTRICTED in its own right.
#
# Neither endpoint interprets anything. They assemble rows, hand them to a pure
# module in ``commercial/insight`` and map the result — there is no arithmetic
# here, and the figures that come back are dates and amounts rather than a
# position anybody should file a return on.
#
# All of them are gated on the tenant's jurisdiction before anything else,
# including the "no bills yet" check: these statutes are Indian law, and for a
# tenant whose country is not IN — or is not recorded at all — the honest
# answer is a refusal naming that gap, not Indian deadlines with an
# explanation attached and not advice to run a sync that would not help.


def _org_country(session: Session, org: str) -> Optional[str]:
    """The country whose statutes reach this tenant, or ``None`` if unrecorded.

    One reader of the column, because ``None`` here carries meaning — it is
    "not established", which ``commercial/jurisdiction`` turns into a different
    refusal from an unsupported country — and a second call site that read it
    as a plain string would be the place that forgot.
    """
    row = session.get(models.Organization, org)
    return row.country if row is not None else None


def _statute_refusal(session: Session, org: str, rule) -> Optional[str]:
    """Why this organization's country blocks a statutory screen, or ``None``.

    ``rule`` is one of the ``commercial/jurisdiction`` refusal functions — the
    reason text lives there, keyed by country and by statute, so the API and
    any future caller cannot drift into two wordings of the same refusal.
    """
    return rule(_org_country(session, org))


def _statute_refused(reason: str, *, th: Any, empty: dict) -> dict:
    """The refusal, in the shape the screen already understands.

    The same choice ``selffunding._blocked`` and ``withholding.crossings``
    make: the envelope of an answer, with the list keys empty, an explicit
    ``jurisdiction_supported: False``, and ``blocked_by`` naming what is
    missing — so a caller can never mistake "we are not allowed to say" for
    "nothing is wrong".
    """
    return _envelope({"jurisdiction_supported": False, "blocked_by": reason,
                      **empty}, th=th, empty_reason=reason)


def _msme_statuses(session: Session, org: str) -> dict[str, msme.Status]:
    """Every MSME status somebody recorded, keyed by vendor id.

    Absent means UNKNOWN, which ``msme.NO_STATUS`` supplies at the point of
    use. Deliberately not defaulted here: a dict that answered for every vendor
    would hide the difference between a supplier nobody has assessed and one
    that is not in the book at all.
    """
    return {
        row.vendor_id: msme.Status(
            classification=row.classification,
            activity=row.enterprise_activity,
            written_agreement=row.written_agreement,
            agreed_days=row.agreed_days,
            evidence=row.evidence,
            captured_at=(row.captured_at.date() if row.captured_at else None),
        )
        for row in session.scalars(
            select(models.VendorMsmeStatus).where(
                models.VendorMsmeStatus.organization_id == org)).all()
    }


def _unpaid_bills(session: Session, org: str) -> list[msme.OpenBill]:
    """Bills with something still owed on them, whether or not they resolved.

    ``vendor_id`` is not required, unlike ``_open_bills``. A bill from a
    supplier the contact pull never returned is still money owed on a date, and
    dropping it here would take exactly the least visible bills off a list
    whose whole job is to be complete about a deadline.
    """
    rows = session.scalars(
        select(models.BillDoc).where(models.BillDoc.organization_id == org)).all()
    return [
        msme.OpenBill(vendor_id=b.vendor_id, external_ref=b.external_ref,
                      number=b.number, bill_date=b.date, due_date=b.due_date,
                      balance=float(b.balance or 0))
        for b in rows if (b.balance or 0) > 0
    ]


def _vendor_names(session: Session, org: str) -> dict[str, str]:
    return {v.vendor_id: v.name for v in session.scalars(
        select(models.Vendor).where(models.Vendor.organization_id == org)).all()}


@router.get("/msme-watchlist")
def msme_watchlist(principal: Principal = Depends(require_manager_or_owner),
                   session: Session = Depends(get_session)) -> dict:
    """Open bills approaching or past the MSME 45-day deadline.

    Section 43B(h) disallows the deduction for anything still owed to a
    registered micro or small supplier past the section 15 limit, for that
    year. Every input but one was already here; the missing one is the
    supplier's status, which is captured through ``PUT /msme-status`` and is
    never inferred.

    A supplier with no status on record produces a row in the ``gaps`` band
    rather than being quietly dropped, and the amount beside it is what *would*
    be at risk — reported separately and never added to the confirmed total.
    """
    org, _snapshot, th = _labels_only(session, principal)
    refusal = _statute_refusal(session, org, jurisdiction.msme_refusal)
    if refusal is not None:
        return _statute_refused(refusal, th=th, empty={"rows": []})
    as_of = clock.today(th.timezone)

    bills = _unpaid_bills(session, org)
    if not bills:
        return _no_data(th, "supplier payment deadlines", missing="supplier bill",
                        synced=_books_have_sales(session, org))

    # No ``po_receipts``, and deliberately not a stub that returns nothing.
    # Section 15 counts from acceptance, for which a recorded goods receipt is
    # the better proxy — but ``BillDoc`` carries no link to a purchase order,
    # so there is nothing to join on. ``msme.deadline_for`` accepts receipts
    # for when there is, and until then every row reports its
    # ``deadline_start_basis`` as BILL_DATE, which is the true statement about
    # what the date rests on. An always-empty resolver here would look like the
    # feature exists.
    built = msme.watchlist(bills, _msme_statuses(session, org),
                           _vendor_names(session, org), as_of=as_of, th=th)
    Companies(session, org).stamp(built["rows"],
                                  index_of(session, org, models.Vendor),
                                  by="vendor_id")
    return _envelope(
        built, th=th,
        empty_reason=(None if built["rows"] else
                      "No open bill is inside the watch horizon, and none has "
                      "passed its deadline. Suppliers confirmed as outside the "
                      "rule are not listed at all."))


class MsmeStatusIn(BaseModel):
    """What was established about one supplier, and on what evidence."""

    vendor_id: str = Field(min_length=1)
    classification: str = Field(default=MsmeClassification.UNKNOWN.value)
    enterprise_activity: str = Field(default=EnterpriseActivity.UNKNOWN.value)
    # Tri-state on the wire as well as in the column. A client that omits this
    # is saying "not established", which is not the same as sending false.
    written_agreement: Optional[bool] = Field(default=None)
    agreed_days: Optional[int] = Field(default=None, ge=0, le=365)
    evidence: str = Field(default=MsmeEvidence.NONE.value)
    udyam_number: Optional[str] = Field(default=None, max_length=32)
    effective_from: Optional[date] = Field(default=None)
    note: Optional[str] = Field(default=None, max_length=512)


@router.put("/msme-status", status_code=status.HTTP_200_OK)
def set_msme_status(body: MsmeStatusIn,
                    principal: Principal = Depends(require_manager_or_owner),
                    session: Session = Depends(get_session)) -> dict:
    """Record what was established about a supplier's MSME position.

    An upsert on the supplier: a status gets corrected and re-confirmed, and a
    second row would make "their classification" a question about which row
    won.

    Zoho's ``payment_terms`` is untouched and unconsulted. Whether a *written*
    agreement exists is a separate fact from what the ERP's dropdown holds, and
    conflating them is what would push a supplier with no contract from the
    fifteen-day limit to the forty-five-day one.
    """
    org = principal.organization_id
    # Before the vendor lookup: whether the statute reaches this tenant at all
    # is prior to which supplier is being classified under it. A 409 rather
    # than a silent no-op — a captured status that was never stored is exactly
    # the kind of quiet success §1 forbids.
    refusal = _statute_refusal(session, org, jurisdiction.msme_refusal)
    if refusal is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, refusal)
    vendor = session.get(models.Vendor, body.vendor_id)
    if vendor is None or vendor.organization_id != org:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such supplier")
    try:
        checked = msme.validate_status(
            classification=body.classification, activity=body.enterprise_activity,
            written_agreement=body.written_agreement, agreed_days=body.agreed_days,
            evidence=body.evidence)
    except msme.InvalidStatus as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e

    row = session.scalar(
        select(models.VendorMsmeStatus).where(
            models.VendorMsmeStatus.organization_id == org,
            models.VendorMsmeStatus.vendor_id == body.vendor_id))
    if row is None:
        row = models.VendorMsmeStatus(organization_id=org, vendor_id=body.vendor_id)
        session.add(row)
    row.classification = checked.classification
    row.enterprise_activity = checked.activity
    row.written_agreement = checked.written_agreement
    row.agreed_days = checked.agreed_days
    row.evidence = checked.evidence
    row.udyam_number = body.udyam_number
    row.effective_from = body.effective_from
    row.note = body.note
    row.captured_at = clock.now()
    row.set_by_user_id = principal.user_id
    session.flush()

    return {"vendor_id": row.vendor_id, "classification": row.classification,
            "enterprise_activity": row.enterprise_activity,
            "written_agreement": row.written_agreement,
            "agreed_days": row.agreed_days, "evidence": row.evidence,
            "udyam_number": row.udyam_number, "scope": checked.scope,
            "scope_label": msme.SCOPE_LABELS[checked.scope],
            "zoho_terms_days": vendor.payment_terms_days}


@router.get("/msme-capture-backlog")
def msme_capture_backlog(principal: Principal = Depends(require_manager_or_owner),
                         session: Session = Depends(get_session)) -> dict:
    """Which suppliers are worth establishing an MSME status for, in order.

    The watchlist is only as good as its coverage, and coverage is collected by
    a person one supplier at a time. "Go and check four hundred vendors" is
    advice nobody takes, so this ranks the question by what knowing the answer
    is worth: spend, weighted by how often that supplier is already paid past
    the limit.
    """
    org, _snapshot, th = _labels_only(session, principal)
    refusal = _statute_refusal(session, org, jurisdiction.msme_refusal)
    if refusal is not None:
        return _statute_refused(refusal, th=th, empty={"suppliers": []})
    as_of = clock.today(th.timezone)
    limit_days = int(th.msme_default_days)

    spend: dict[str, list[float]] = {}
    for bill in session.scalars(
            select(models.BillDoc).where(
                models.BillDoc.organization_id == org,
                models.BillDoc.vendor_id.is_not(None))).all():
        bucket = spend.setdefault(bill.vendor_id, [0.0, 0.0])
        bucket[0] += float(bill.total or 0)
        bucket[1] += 1

    settled: dict[str, list[int]] = {}
    for row in session.scalars(
            select(models.BillPaymentApplication).where(
                models.BillPaymentApplication.organization_id == org,
                models.BillPaymentApplication.vendor_id.is_not(None))).all():
        counts = settled.setdefault(row.vendor_id, [0, 0])
        counts[1] += 1
        if (row.paid_on - row.bill_date).days > limit_days:
            counts[0] += 1

    spends = [
        msme.VendorSpend(vendor_id=vendor_id, spend=totals[0], bills=int(totals[1]),
                         settled_past_limit=settled.get(vendor_id, [0, 0])[0],
                         settled_total=settled.get(vendor_id, [0, 0])[1])
        for vendor_id, totals in spend.items()
    ]
    built = msme.capture_backlog(spends, _msme_statuses(session, org),
                                 _vendor_names(session, org))
    Companies(session, org).stamp(built["suppliers"],
                                  index_of(session, org, models.Vendor),
                                  by="vendor_id")
    return _envelope(
        {"as_of": as_of.isoformat(), "limit_days": limit_days, **built},
        th=th,
        empty_reason=(None if built["suppliers"] else
                      "Every supplier with purchase history already has an MSME "
                      "status on record."))


@router.get("/withholding-crossings")
def withholding_crossings(principal: Principal = Depends(require_manager_or_owner),
                          session: Session = Depends(get_session)) -> dict:
    """Suppliers crossing the section 194Q threshold this financial year.

    Silent until the organization's own turnover gate is confirmed in Settings
    — that figure spans three legal entities and is not derivable from a
    two-year window of synced documents, and an alert built on an unverified
    gate asserts a duty nobody established applies.
    """
    org, _snapshot, th = _labels_only(session, principal)
    refusal = _statute_refusal(session, org, jurisdiction.withholding_refusal)
    if refusal is not None:
        # Deliberately no ``gate_confirmed`` key here: that flag means "confirm
        # your turnover in Settings", which is advice that cannot help a tenant
        # the statute does not reach.
        return _statute_refused(refusal, th=th, empty={"crossings": []})
    as_of = clock.today(th.timezone)

    purchases = [
        withholding.Purchase(vendor_id=b.vendor_id, date=b.date,
                             amount=float(b.total or 0))
        for b in session.scalars(
            select(models.BillDoc).where(
                models.BillDoc.organization_id == org,
                models.BillDoc.vendor_id.is_not(None))).all()
    ]
    built = withholding.crossings(purchases, _vendor_names(session, org),
                                  as_of=as_of, th=th)
    return _envelope(
        built, th=th,
        empty_reason=(None if built["crossings"] else
                      ("Confirm this entity's prior-year turnover in Settings to "
                       "enable this check."
                       if not built["gate_confirmed"] else
                       "No supplier is near the threshold this financial year.")))


def _sales_on_file_from(session: Session, org: str) -> dict[str, date]:
    """The day each company's sales are on file from, by connection.

    The earliest start date a finished sync of it asked for, because a book read
    from 1 April whose first invoice is dated the 3rd is complete. Its first
    invoice where that is earlier, or where no such sync is on record.
    """
    asked = session.execute(
        select(models.SyncRun.connection_id, func.min(models.SyncRun.since))
        .where(models.SyncRun.organization_id == org,
               models.SyncRun.status == "OK",
               models.SyncRun.connection_id.is_not(None),
               models.SyncRun.since.is_not(None))
        .group_by(models.SyncRun.connection_id)).all()
    sold = session.execute(
        select(models.Customer.connection_id, func.min(models.SalesTxn.date))
        .join(models.SalesTxn,
              models.SalesTxn.customer_id == models.Customer.customer_id)
        .where(models.SalesTxn.organization_id == org,
               models.SalesTxn.line_revenue > 0,
               models.Customer.connection_id.is_not(None))
        .group_by(models.Customer.connection_id)).all()
    out: dict[str, date] = {}
    for connection_id, day in (*asked, *sold):
        out[connection_id] = min(day, out.get(connection_id, day))
    return out


@router.get("/self-funding")
def self_funding(principal: Principal = Depends(require_owner),
                 session: Session = Depends(get_session)) -> dict:
    """Retained profit against the revenue growth it had to pay for.

    Owner only, and not merely manager: this is entity economics — what three
    legal entities kept after tax — rather than a commercial figure a sales
    manager works from. The whole payload is that one comparison, so scoping the
    endpoint is the honest control; stripping fields would leave a screen with
    nothing on it, which `/cashflow` above makes the same call about.

    Silent until confirmed. Retained profit after tax is not derivable from a
    platform that ingests documents rather than a ledger, and `insight/
    selffunding` refuses rather than standing in gross profit — see that module
    for why the substitution would read as good news in every case.

    Revenue comes from the same monthly rows every other period-comparison
    screen reads. A financial year is twelve whole calendar months, so the fold
    answers the same question the lines do — the argument `insight/series` makes
    at length, and the reason there is no bucketing in this function.
    """
    org = principal.organization_id
    th = policy.load_for_org(session, org)

    # The reading folds retained profit over *statutory* financial years —
    # fy_of/fy_bounds, India's April calendar — so it is jurisdictional
    # exactly like the statute screens above and gates the same way. The
    # calendar is the dependency here, not the statutes themselves.
    refusal = _statute_refusal(session, org, jurisdiction.calendar_refusal)
    if refusal is not None:
        return _statute_refused(refusal, th=th, empty={
            "verdict": "UNKNOWN", "confirmed": False, "financial_year": None,
            "missing_entities": [], "confirmed_years": []})

    rows, _names, _as_of, _folded = _flow_rows(session, principal)

    # Only the companies that have actually traded. A connection added this
    # morning has no accounts to close and no revenue in the year, and waiting
    # for its figure would hold the reading back for ever.
    entities = {c["connection_id"]: c["label"]
                for c in _companies(session, org) if c["customers"]}

    built = selffunding.reading(
        rows, entities=entities, on_file_from=_sales_on_file_from(session, org),
        # Today rather than the book's own last trading day: which financial
        # years have *closed* is a fact about the calendar, not about when this
        # business last raised an invoice.
        as_of=clock.today(th.timezone), th=th)
    return _envelope(
        built, th=th,
        empty_reason=(None if built["confirmed"] else built["blocked_by"]))


# ── entity routing: the determinants, side by side ──────────────────────────
#
# One screen, five reads that other screens already do, and no new arithmetic.
# The question it serves — which of three legal entities a customer or a
# principal should sit under — is decided from memory today because the inputs
# have never been on one page. It stays a *surfacing* screen: ``insight/routing``
# says at length why there is no recommended entity here, and the endpoint adds
# nothing to the payload that could be read as one.
#
# Manager and owner only, for the reason ``/capital`` is: the capital block is
# the shelf at what it cost, netted against a payable, with gross profit over
# it. There is no version of this screen with the economics removed that still
# answers the question, so an honest 403 beats a page stripped to nothing.


def _supplier_scopes_by_book(session: Session, org: str,
                             statuses: dict[str, msme.Status]
                             ) -> dict[str, tuple[str, ...]]:
    """Each book's suppliers, as the MSME scope somebody established for them.

    A vendor with no status recorded contributes ``UNKNOWN`` through
    ``msme.NO_STATUS`` rather than being left out. Dropping them would make a
    book with four hundred unclassified suppliers look like one with none, and
    the coverage gap is the finding rather than the absence of one.
    """
    out: dict[str, list[str]] = {}
    for vendor in session.scalars(
            select(models.Vendor).where(
                models.Vendor.organization_id == org)).all():
        out.setdefault(vendor.connection_id or "", []).append(
            statuses.get(vendor.vendor_id, msme.NO_STATUS).scope)
    return {book: tuple(scopes) for book, scopes in out.items()}


def _exposures_by_book(session: Session,
                       org: str) -> dict[str, tuple[credit.Exposure, ...]]:
    """Each book's accounts against their own credit lines.

    Through ``_exposures``, which is where the credit screen and the collections
    screen both get theirs — a third reading of "what do they owe against what
    were they given" is a third answer nobody could reconcile.

    Unscoped by salesperson deliberately, unlike ``_customers_in_scope``: this
    endpoint is manager and owner only, and an entity's credit position is the
    whole book's rather than one person's share of it.
    """
    customers = list(session.scalars(
        select(models.Customer).where(
            models.Customer.organization_id == org)).all())
    exposures = _exposures(session, org, customers)
    out: dict[str, list[credit.Exposure]] = {}
    for customer in customers:
        exposure = exposures.get(customer.customer_id)
        if exposure is not None:
            out.setdefault(customer.connection_id or "", []).append(exposure)
    return {book: tuple(rows) for book, rows in out.items()}


def _statutory_views_by_book(session: Session, org: str, *, as_of: date,
                             th: Any, statuses: dict[str, msme.Status]
                             ) -> tuple[dict[str, dict], dict[str, dict], int]:
    """``withholding.crossings`` and ``msme.watchlist``, per connected company.

    Both builders are called once per book over that book's own bills rather
    than once over the organization's, because both answer a question about a
    *buyer* — the 194Q threshold is per supplier per buyer per year, and the
    section 15 deadline is a debt of one company. Running them organization-wide
    and splitting the rows afterwards would cross a supplier's threshold on
    purchases two different legal entities made, which is the pooling this
    screen exists to avoid.

    A bill is filed in its vendor's book, which is the rule ``_cycle_inputs``
    already applies — a document belongs to the book of the party it names.
    Bills whose vendor carries no connection are counted out and reported rather
    than filed under a company they may not belong to.
    """
    vendors = index_of(session, org, models.Vendor)
    names = _vendor_names(session, org)

    # Counted as one set, not two. Both loops below file a bill into a book and
    # both can fail to; counting only the first understated the caveat while the
    # 43B(h) side quietly dropped rows, and a bill with no vendor at all was
    # filtered out by the query before either could see it. The caveat exists to
    # say what the entity figures do not cover, so it has to count every way a
    # bill escapes them.
    # Keyed on ``external_ref``, which both sides carry: a bill can escape the
    # purchase loop and the open-bill loop, and counting it twice would overstate
    # the caveat as surely as counting it never understated it.
    unplaced: set[str] = set()

    purchases: dict[str, list[withholding.Purchase]] = {}
    for bill in session.scalars(
            select(models.BillDoc).where(
                models.BillDoc.organization_id == org)).all():
        # No vendor on the document: it names no party, so no book can claim it.
        # Previously excluded by the query, which made it invisible rather than
        # unattributed — a statutory exposure counted nowhere and disclosed
        # nowhere.
        if not bill.vendor_id:
            unplaced.add(bill.external_ref)
            continue
        book = _book_of(vendors, bill.vendor_id)
        if not book:
            unplaced.add(bill.external_ref)
            continue
        purchases.setdefault(book, []).append(
            withholding.Purchase(vendor_id=bill.vendor_id, date=bill.date,
                                 amount=float(bill.total or 0)))

    open_bills: dict[str, list[msme.OpenBill]] = {}
    for open_bill in _unpaid_bills(session, org):
        book = (_book_of(vendors, open_bill.vendor_id)
                if open_bill.vendor_id else None)
        if book:
            open_bills.setdefault(book, []).append(open_bill)
        else:
            unplaced.add(open_bill.external_ref)

    crossings = {book: withholding.crossings(rows, names, as_of=as_of, th=th)
                 for book, rows in purchases.items()}
    watchlists = {book: msme.watchlist(rows, statuses, names, as_of=as_of, th=th)
                  for book, rows in open_bills.items()}
    return crossings, watchlists, len(unplaced)


@router.get("/entity-routing")
def entity_routing(principal: Principal = Depends(require_manager_or_owner),
                   session: Session = Depends(get_session)) -> dict:
    """The inputs to "which entity should this sit under", per connected company.

    Five determinants side by side and no recommendation: jurisdiction and the
    statutory calendar, the 194Q position, the 43B(h) exposure, credit headroom,
    and capital employed with its return. Every one of them is read from the
    module that owns it, so this screen cannot disagree with the screen a reader
    came from.

    The capital block is replayed exactly as ``/capital`` replays it, through
    the same ``_cycle_inputs``, including the two leading month ends the
    earliest reported month's window average needs. A cheaper approximation here
    would be a second opinion about one entity's receivable.
    """
    org, snapshot, th = _context(session, principal)
    as_of = _as_of(snapshot) or clock.today(th.timezone)
    country = _org_country(session, org)

    books = _companies(session, org)
    # Read once and handed to both readers below. Two calls would be two
    # queries answering one question, and — the part that actually bites — two
    # chances for a supplier to be UNKNOWN on the coverage count and classified
    # on the exposure beside it.
    statuses = _msme_statuses(session, org)
    scopes = _supplier_scopes_by_book(session, org, statuses)
    exposures = _exposures_by_book(session, org)

    # Nothing statutory is built for a tenant the statute does not reach, and
    # the refusal is not re-decided here — ``insight/routing`` asks
    # ``commercial/jurisdiction`` the same question and puts the reason on every
    # entity. An empty dict below therefore means "this book has nothing to
    # say", never "we are not allowed to say", which is the distinction the two
    # statutory endpoints already keep.
    withholding_refused = jurisdiction.withholding_refusal(country)
    msme_refused = jurisdiction.msme_refusal(country)
    crossings: dict[str, dict] = {}
    watchlists: dict[str, dict] = {}
    # ``None`` rather than ``0`` while the block below has not run. Nobody
    # counted, and a zero here would read as "every bill is accounted for" on
    # exactly the screens where no bill was looked at.
    unattributed_bills: Optional[int] = None
    if withholding_refused is None or msme_refused is None:
        # **Today, not the snapshot's as_of, and the two dates are different
        # kinds of fact.** Everything else on this screen measures trade, so it
        # is replayed to the last day the business traded. A statutory deadline
        # is not a measurement of trade: section 15 runs from a bill's date to a
        # calendar date, and 194Q's year is the financial year we are standing
        # in. `/msme-watchlist` and `/withholding-crossings` both use
        # `clock.today`, so anchoring these blocks to the snapshot gave one
        # tenant two answers to one statutory question on one day — and the
        # answer here would drift further from the real deadline the longer a
        # sync was stale, in the direction of saying there is more time left.
        crossings, watchlists, unattributed_bills = _statutory_views_by_book(
            session, org, as_of=clock.today(th.timezone), th=th,
            statuses=statuses)
        if withholding_refused is not None:
            crossings = {}
        if msme_refused is not None:
            watchlists = {}

    replayed = cycle.DEFAULT_MONTHS + cycle.WINDOW_MONTHS - 1
    inputs = _cycle_inputs(session, org, snapshot, as_of=as_of, months=replayed)
    capital_view = capital.build(
        replays=cycle.replay(**inputs, as_of=as_of, thresholds=th,
                             months=replayed),
        sold=inputs["sold"], as_of=as_of, thresholds=th,
        months=cycle.DEFAULT_MONTHS)

    built = routing.assemble(
        books=[routing.Book(connection_id=book["connection_id"],
                            label=book["label"],
                            supplier_scopes=scopes.get(book["connection_id"], ()),
                            exposures=exposures.get(book["connection_id"], ()))
               for book in books],
        country=country, capital_view=capital_view,
        withholding_views=crossings, msme_views=watchlists,
        as_of=as_of, thresholds=th)

    return _envelope(
        built, th=th, as_of=as_of.isoformat(),
        # What the side-by-side does not cover. A master with no connection on
        # it belongs to no book here, and a screen that silently left those rows
        # out would report a smaller exposure for every entity than the
        # organization actually carries.
        unattributed={
            "bills": unattributed_bills,
            # Stated, because ``bills: null`` and ``bills: 0`` mean opposite
            # things and a reader cannot tell them apart from the number alone.
            "bills_counted": unattributed_bills is not None,
            "customers": len(exposures.get("", ())),
            "suppliers": len(scopes.get("", ())),
        },
        empty_reason=(None if books else
                      "No company is connected, so there is no entity to place "
                      "a customer or a principal under. Connect one from Data "
                      "& connection."))
