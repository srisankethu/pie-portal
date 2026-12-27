"""Shared types for detectors: the read-model snapshot, evidence, anomalies,
sufficiency, and the ``SignalDraft`` a detector emits.

A snapshot is an immutable, in-memory view of one org's sales + cost lines, so
detectors are pure functions of (snapshot, thresholds, as_of) — trivially
testable without a database, and byte-deterministic.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Iterable, Optional, TypeVar

from ..domain import models
from ..domain.enums import EvidenceSufficiency


# ── anomaly codes (§19) ──────────────────────────────────────────────────────
class Anomaly:
    COST_GT_PRICE = "COST_GT_PRICE"
    ZERO_OR_PLACEHOLDER_COST = "ZERO_OR_PLACEHOLDER_COST"
    NEGATIVE_MARGIN = "NEGATIVE_MARGIN"
    QTY_SPIKE = "QTY_SPIKE"
    PRICE_OUTLIER = "PRICE_OUTLIER"
    NEGATIVE_VALUE = "NEGATIVE_VALUE"


# ── source rows (a normalized projection of the read model) ──────────────────
@dataclass(frozen=True)
class SaleRow:
    customer_id: str
    product_id: str
    date: date
    qty: Decimal
    unit_price: Decimal          # NET of line discount — what the customer paid
    line_revenue: Decimal        # pre-tax, post-discount
    source_ref: dict[str, Any]
    external_ref: str
    # Audit trail for unit_price. Optional because rows synced before the
    # sales-discount fix have neither until their invoice is re-fetched.
    rate: Optional[Decimal] = None
    discount_percent: Optional[Decimal] = None


@dataclass(frozen=True)
class CostRow:
    product_id: str
    date: date
    qty: Decimal
    unit_cost: Decimal
    source_ref: dict[str, Any]
    external_ref: str


_T = TypeVar("_T")


def group_by(rows: Iterable[_T], key: Callable[[_T], str]) -> dict[str, list[_T]]:
    """Group rows by a key, preserving order within each group.

    One implementation, because grouping is not a decision any caller owns and
    three copies is three places a change to what "a customer" means — a merged
    identity, say — would have to land.
    """
    out: dict[str, list[_T]] = {}
    for row in rows:
        out.setdefault(key(row), []).append(row)
    return out


@dataclass
class Snapshot:
    """One organization's sale and cost lines, indexed for lookup.

    **Built once, then read.** The per-entity accessors below index on first
    use and cache. Appending to ``sales`` or ``costs`` after an accessor has
    been called would leave the index stale, which is why nothing does — the
    loader builds a snapshot and hands it over finished.

    The indexes are not an optimisation detail; they are the difference between
    linear and quadratic. Every detector loops over customers or products and
    asks for that entity's rows, so a scan per lookup makes the whole run
    O(lines x entities). Measured on a 40,000-line book with 3,200 items, the
    scanning version spent 6.0 of its 8.2 seconds inside these three methods.
    """

    organization_id: str
    sales: list[SaleRow]
    costs: list[CostRow]
    customer_names: dict[str, str] = field(default_factory=dict)
    product_names: dict[str, str] = field(default_factory=dict)
    #: The organization's latest sale date, supplied by the loader.
    #:
    #: Supplied rather than derived, because a snapshot may be *bounded* to one
    #: customer or one window while "the last day the business traded" is a
    #: fact about the whole book. Deriving it from the rows present would make
    #: every screen's reference date depend on how much was loaded.
    last_sale_on: Optional[date] = None

    _by_customer: Optional[dict[str, list[SaleRow]]] = field(
        default=None, repr=False, compare=False)
    _sales_by_product: Optional[dict[str, list[SaleRow]]] = field(
        default=None, repr=False, compare=False)
    _costs_by_product: Optional[dict[str, list[CostRow]]] = field(
        default=None, repr=False, compare=False)

    def as_of(self) -> Optional[date]:
        """Deterministic reference date: the latest sale date in the data.

        Falls back to the loaded rows when the loader did not supply one, so a
        snapshot built by hand in a test behaves exactly as it always did.
        """
        if self.last_sale_on is not None:
            return self.last_sale_on
        dates = [s.date for s in self.sales]
        return max(dates) if dates else None

    def sales_for_customer(self, cid: str) -> list[SaleRow]:
        if self._by_customer is None:
            self._by_customer = group_by(self.sales, lambda s: s.customer_id)
        return self._by_customer.get(cid, [])

    def sales_for_product(self, pid: str) -> list[SaleRow]:
        if self._sales_by_product is None:
            self._sales_by_product = group_by(self.sales, lambda s: s.product_id)
        return self._sales_by_product.get(pid, [])

    def costs_for_product(self, pid: str) -> list[CostRow]:
        if self._costs_by_product is None:
            # Sorted once per group here rather than per lookup: every caller
            # wants them in date order, and sorting inside the accessor sorted
            # the same list again on every call.
            self._costs_by_product = {
                k: sorted(v, key=lambda c: c.date)
                for k, v in group_by(self.costs, lambda c: c.product_id).items()}
        return self._costs_by_product.get(pid, [])

    def customer_ids(self) -> list[str]:
        return sorted({s.customer_id for s in self.sales})

    def product_ids(self) -> list[str]:
        return sorted({s.product_id for s in self.sales} | {c.product_id for c in self.costs})


# ── evidence + sufficiency ───────────────────────────────────────────────────
#: What a source ref says when the record does not carry its own system. Rows
#: written before provenance was required have none, and nothing can attribute
#: them after the fact — so this says so, rather than guessing "zoho". A guess
#: here is worse than a blank: the evidence a decision cites is the thing that
#: makes it auditable, and an audit trail that confidently names the wrong
#: system is not a weaker audit trail, it is a misleading one.
UNRECORDED_SOURCE = "unknown"


def evidence_ref(source_ref: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_system": source_ref.get("system") or UNRECORDED_SOURCE,
        "record_type": source_ref.get("record_type"),
        "record_id": source_ref.get("record_id"),
        "line_id": source_ref.get("line_id"),
    }


def dedup_evidence(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen, out = set(), []
    for r in refs:
        key = (r.get("record_type"), r.get("record_id"), r.get("line_id"))
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


@dataclass
class Sufficiency:
    history_months: float
    txn_count: int
    missing_fields: list[str] = field(default_factory=list)
    anomalies: list[dict[str, str]] = field(default_factory=list)
    level: EvidenceSufficiency = EvidenceSufficiency.SUFFICIENT
    reasons: list[str] = field(default_factory=list)

    def add_anomaly(self, code: str, detail: str) -> None:
        self.anomalies.append({"code": code, "detail": detail})

    def to_dict(self) -> dict[str, Any]:
        return {
            "history_months": round(self.history_months, 1),
            "txn_count": self.txn_count,
            "missing_fields": self.missing_fields,
            "anomalies": self.anomalies,
            "level": self.level.value,
            "reasons": self.reasons,
        }


# ── the emitted draft ────────────────────────────────────────────────────────
@dataclass
class SignalDraft:
    signal_type: str
    subject_entity_type: str
    subject_entity_id: str
    window: dict[str, Any]
    metrics: dict[str, Any]
    severity_base: int
    evidence_refs: list[dict[str, Any]]
    sufficiency: Sufficiency
    detector_version: str
    threshold_config_version: str

    def to_model(self, organization_id: str) -> models.Signal:
        return models.Signal(
            organization_id=organization_id,
            signal_type=self.signal_type,
            subject_entity_type=self.subject_entity_type,
            subject_entity_id=self.subject_entity_id,
            detector_version=self.detector_version,
            threshold_config_version=self.threshold_config_version,
            window=self.window,
            metrics=self.metrics,
            severity_base=self.severity_base,
            evidence_refs=dedup_evidence(self.evidence_refs),
            sufficiency=self.sufficiency.to_dict(),
        )


# ── what a detector could not judge ──────────────────────────────────────────
class Withholding:
    """Why a detector declined to speak about one subject.

    Every one of these was a bare ``continue`` in a detector loop, and the
    consequence is the §1 failure in its purest form: a book whose customers all
    have four months of history produces zero decline signals, and a book whose
    customers are all growing produces zero decline signals. From the outside
    those are the same screen, and they mean opposite things.
    """

    # decline
    NOT_ENOUGH_HISTORY = "NOT_ENOUGH_HISTORY"
    TOO_FEW_PRIOR_ORDERS = "TOO_FEW_PRIOR_ORDERS"
    NO_BASELINE_REVENUE = "NO_BASELINE_REVENUE"
    # dormancy
    NO_ORDERS_ON_RECORD = "NO_ORDERS_ON_RECORD"
    CADENCE_NOT_ESTABLISHED = "CADENCE_NOT_ESTABLISHED"
    # margin + cost pass-through
    NO_SALES_ON_RECORD = "NO_SALES_ON_RECORD"
    NO_COST_ON_RECORD = "NO_COST_ON_RECORD"
    NOT_PRICED_IN_BOTH_PERIODS = "NOT_PRICED_IN_BOTH_PERIODS"
    NO_COST_BASIS_IN_PERIOD = "NO_COST_BASIS_IN_PERIOD"
    COST_NOT_RELIABLE = "COST_NOT_RELIABLE"
    TOO_FEW_COST_POINTS = "TOO_FEW_COST_POINTS"
    PRIOR_COST_NOT_USABLE = "PRIOR_COST_NOT_USABLE"
    PRICE_NOT_COMPARABLE = "PRICE_NOT_COMPARABLE"


#: What each reason means to somebody reading a report rather than the code.
#: Phrased as the missing evidence and, where there is one, the thing that would
#: fix it — "not enough data" sends nobody to do anything.
WITHHOLDING_REASONS: dict[str, str] = {
    Withholding.NOT_ENOUGH_HISTORY:
        "too little trading history to compare two periods — this improves on "
        "its own as the book ages, or sooner by syncing further back",
    Withholding.TOO_FEW_PRIOR_ORDERS:
        "too few orders in the earlier period to call a drop a decline rather "
        "than ordinary lumpiness",
    Withholding.NO_BASELINE_REVENUE:
        "no revenue in the earlier period, so there is nothing to have declined "
        "from",
    Withholding.NO_ORDERS_ON_RECORD:
        "no orders on record for this customer in the synced history",
    Withholding.CADENCE_NOT_ESTABLISHED:
        "too few orders to establish this customer's own ordering rhythm, so "
        "there is no rhythm for them to be late against",
    Withholding.NO_SALES_ON_RECORD:
        "no sales on record for this product, so there is no margin to speak of",
    Withholding.NO_COST_ON_RECORD:
        "no purchase cost on record for this product — margin cannot be computed "
        "from a price alone. Syncing purchase bills is what closes this",
    Withholding.NOT_PRICED_IN_BOTH_PERIODS:
        "not sold in both periods, so there are not two margins to compare",
    Withholding.NO_COST_BASIS_IN_PERIOD:
        "no cost applicable to one of the two periods",
    Withholding.COST_NOT_RELIABLE:
        "the recorded cost is zero, a placeholder, or above the selling price. "
        "A margin computed on it would be asserted, not measured",
    Withholding.TOO_FEW_COST_POINTS:
        "fewer than two purchase costs on record, so no cost movement can be "
        "established",
    Withholding.PRIOR_COST_NOT_USABLE:
        "the earlier cost is zero or a placeholder, so a change against it "
        "would be arithmetic on a number that is not a cost",
    Withholding.PRICE_NOT_COMPARABLE:
        "not sold on both sides of the cost change, so whether the price "
        "followed it cannot be observed",
}


@dataclass(frozen=True)
class Withheld:
    """One subject a detector examined and could not judge, and why."""

    subject_id: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"subject_id": self.subject_id, "reason": self.reason,
                "detail": WITHHOLDING_REASONS.get(self.reason, self.reason)}


@dataclass
class Coverage:
    """What one detector looked at, what it found, and what it could not judge.

    ``considered`` is the denominator, and it is the whole point. "No signals"
    is ambiguous between a detector that examined four hundred customers and
    found nothing wrong and one that could not examine any of them — and those
    two mean opposite things about whether the quiet screen can be believed.
    ``attribution.DetectionResult`` makes the same argument for the value ledger
    and this deliberately mirrors it; the types are separate because the
    subjects are (a customer or product here, an evidence ref there) and because
    ``signals/`` importing ``attribution/`` would couple two layers that have no
    other reason to know about each other.

    The three outcomes are exhaustive and do not overlap. **found** is a signal
    raised. **withheld** is "I could not look". **clear** is "I looked and there
    was nothing to raise" — a real, reportable negative, and it must never be
    pooled with the other two. Collapsing clear into withheld makes a healthy
    book look unexamined; collapsing withheld into clear is the benign default
    §1 exists to forbid, and is what the bare ``continue`` used to do.
    """

    detector: str
    considered: int = 0
    drafts: list["SignalDraft"] = field(default_factory=list)
    withheld: list[Withheld] = field(default_factory=list)
    #: Who was judged clear, by id and not only by number: "this customer was
    #: looked at and is fine" is what lets their open card be closed, and a
    #: subject that was merely not reported could as easily have been withheld.
    cleared: list[str] = field(default_factory=list)

    def withhold(self, subject_id: str, reason: str) -> None:
        self.withheld.append(Withheld(subject_id=subject_id, reason=reason))

    @property
    def clear(self) -> int:
        """Subjects examined, judged, and found to have nothing to report."""
        return len(self.cleared)

    def withheld_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self.withheld:
            out[row.reason] = out.get(row.reason, 0) + 1
        return dict(sorted(out.items()))


# ── numeric helpers (avoid false precision; deterministic) ───────────────────
def clamp_severity(value: float) -> int:
    return max(0, min(100, int(round(value))))
