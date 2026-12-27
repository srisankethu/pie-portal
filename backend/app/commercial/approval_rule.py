"""The one answer to "may this line go out without somebody signing it?".

Four places ask that question — the send, the read-only window onto the send,
the quote list's readiness column and the endpoint that raises the request — and
each had grown its own way of answering. The send tested the *review* floor on
the item master's cost, the request tested the *approval* floor on the bill's,
and the quote list did neither quite the same way. So a line at 13% was refused
at Send and refused again at "Ask for approval" ("within policy"), with nothing
the desk could do about it, and an organization that had edited its floors was
still held to the shipped ones.

What is here is the part all four share: which cost a line is judged on, and
what the exception rules say about a price against it. The policy itself is not
here — it is ``CommercialThresholds`` (the two floors) and
``OrgPolicy.require_approval_below_review_floor`` (whether the softer one needs
a signature too), and both arrive as arguments.

Deterministic and session-free, so the same row replays to the same answer.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional

from ..signals.base import CostRow
from .config import CommercialThresholds
from .economics import cost_basis_asof
from .quantity import band_for
from .quote_exceptions import BELOW_COST_CODES, evaluate
from .references import MIN_MARGIN_PRICE, build_references, by_code

_ZERO = Decimal("0")


@dataclass(frozen=True)
class JudgedCost:
    """Which cost a line is judged on, and what was set aside to get there."""

    #: The cost and its provenance, or ``None`` when nobody holds one.
    basis: Optional[CostRow] = None
    #: A cost the desk entered that did *not* answer, because a higher one is on
    #: record. Carried so the person signing is told, rather than left to wonder
    #: why the margin in front of them is not the one the desk was quoting to.
    set_aside: Optional[Decimal] = None
    #: The only cost there is, is the one the desk typed. The line can be judged
    #: on it and cannot be cleared on it: see ``quote_exceptions.evaluate``.
    desk_only: bool = False

    @property
    def unit_cost(self) -> Optional[Decimal]:
        return None if self.basis is None else Decimal(self.basis.unit_cost)


def judged_cost(*, product_id: Optional[str], qty: Decimal, as_of: date,
                costs: list[CostRow],
                item_master_cost: Optional[Decimal] = None,
                custom_cost: Optional[Decimal] = None,
                custom_cost_from_desk: bool = False) -> JudgedCost:
    """The cost this line is judged on.

    In order: a cost a person recorded for this deal, then the latest bill, then
    the item master. A zero or negative figure at any of the three is a field
    nobody filled in and answers nothing.

    **A cost the desk entered cannot lower the bar.** It is the most specific
    claim anybody has made about the deal, and it is made by the person whose
    price is being judged — so typing 800 against an item we last bought at
    1,000 turned a below-cost sale into a comfortable margin and sent it with no
    signature. Where a higher cost is on record that one answers and the desk's
    figure is reported as set aside. Where nothing is on record the desk's is
    all there is — the first-time part the field exists for — and the line is
    judged on it and marked ``desk_only``, because a figure nothing on record
    supports is a claim about the margin and not evidence of one. A manager or
    owner who records the cost has authority over the margin, so theirs replaces
    what is on record in either direction.
    """
    on_record = cost_basis_asof(costs, as_of)
    if on_record is None and item_master_cost is not None and item_master_cost > _ZERO:
        # No bill has landed against this item — a first purchase, or one the
        # books carry that our bill history does not reach. Its own provenance,
        # so a manager can tell which of the two answered.
        on_record = CostRow(
            product_id=product_id or "", date=as_of, qty=qty,
            unit_cost=Decimal(item_master_cost),
            source_ref={"system": "zoho", "record_type": "item",
                        "basis": "item_master_landed_cost"},
            external_ref="")

    if custom_cost is None or custom_cost <= _ZERO:
        return JudgedCost(basis=on_record)

    entered = Decimal(custom_cost)
    if (custom_cost_from_desk and on_record is not None
            and Decimal(on_record.unit_cost) > entered):
        return JudgedCost(basis=on_record, set_aside=entered)
    return JudgedCost(
        basis=CostRow(
            product_id=product_id or "", date=as_of, qty=qty, unit_cost=entered,
            source_ref={"system": "portal", "record_type": "quote_line",
                        "basis": "custom_cost_price"},
            external_ref=""),
        desk_only=custom_cost_from_desk and on_record is None)


@dataclass(frozen=True)
class LineVerdict:
    """One quote line under one policy."""

    requires_approval: bool
    #: Rupees between the quoted price and the approval floor, across the line.
    #: ``None`` where no floor could be computed, which is not the same as zero.
    shortfall: Optional[Decimal]
    #: The exception codes that decided it, so a change is explainable.
    codes: tuple[str, ...]

    @property
    def below_cost(self) -> bool:
        """Whether the price does not cover what the item costs — the one
        distinction that changes *who* may sign (``approvals.authority_for``)."""
        return bool(BELOW_COST_CODES.intersection(self.codes))


def verdict_for(*, quantity: Decimal, quoted_unit_price: Optional[Decimal],
                unit_cost: Optional[Decimal], as_of: date,
                th: CommercialThresholds,
                review_needs_approval: bool = False,
                cost_desk_only: bool = False) -> LineVerdict:
    """Would this line need approval under ``th``?

    The same two calls ``quote_intelligence.assess_line`` makes, with the
    trading history left out. ``family`` is ``None`` because the only reference
    it would change — the target-margin price — cannot set
    ``requires_approval``, and neither can any of the relationship or peer rules
    the missing history would have fed. That is what lets the quote list ask
    this for every draft at once without loading anybody's invoices, and
    ``test_replayed_verdict_matches_the_live_quote_assessment`` is what holds
    it to the live answer.

    ``as_of`` is required rather than defaulted to today. With no trading
    history in scope it selects nothing, so it cannot move the verdict — but a
    function that reads the clock is not reproducible, and this one exists to be.
    """
    band = band_for(quantity, th)
    references = build_references(
        lines=[], band=band, unit_cost=unit_cost, benchmark=None,
        historical_margin=None, family=None, as_of=as_of, th=th)
    exceptions = evaluate(
        proposed_price=quoted_unit_price, qty=quantity, unit_cost=unit_cost,
        references=references, metrics=None, benchmark=None, th=th,
        review_needs_approval=review_needs_approval,
        cost_desk_only=cost_desk_only)

    blocking = [e for e in exceptions if e.requires_approval]
    floor_ref = by_code(references).get(MIN_MARGIN_PRICE)
    shortfall = None
    if floor_ref is not None and quoted_unit_price is not None:
        shortfall = max(_ZERO, (floor_ref.value - quoted_unit_price) * quantity)
    return LineVerdict(
        requires_approval=bool(blocking),
        shortfall=shortfall,
        codes=tuple(e.code for e in blocking))
