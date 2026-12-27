"""Thresholds for Customer × Item commercial intelligence.

One dataclass, env overrides, a content-hashed ``version`` stamped onto every
metric row and every signal — the same pattern as ``signals/config.py``, for the
same reason: any number the platform reports must be reproducible against the
exact thresholds that produced it.

Nothing here is a magic number scattered through a detector or a component.
Changing a threshold is a config change, not an analytical rewrite.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, fields
from functools import cached_property
from typing import Optional

from .. import threshold_registry


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _i(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _default(name: str):
    return next(f.default for f in fields(CommercialThresholds) if f.name == name)


def _edges() -> tuple[int, ...]:
    """``CI_QUANTITY_BAND_EDGES=1,10,50,200`` — ascending, positive, deduped."""
    raw = os.environ.get("CI_QUANTITY_BAND_EDGES")
    if not raw:
        return _default("quantity_band_edges")
    edges = sorted({int(p) for p in raw.split(",") if p.strip()})
    return tuple(e for e in edges if e > 0) or _default("quantity_band_edges")


def _families() -> tuple[tuple[str, float], ...]:
    """``CI_TARGET_MARGIN_BY_FAMILY=milling_insert:0.30,reamer:0.27``."""
    raw = os.environ.get("CI_TARGET_MARGIN_BY_FAMILY")
    if not raw:
        return _default("target_margin_by_family")
    out = []
    for part in raw.split(","):
        if ":" in part:
            name, _, value = part.partition(":")
            out.append((name.strip(), float(value)))
    return tuple(sorted(out)) or _default("target_margin_by_family")


def _retained_pat() -> tuple[tuple[str, str, str], ...]:
    """``CI_RETAINED_PAT=cx_sls:FY2025-26:12500000,cx_4u:FY2025-26:-400000``.

    Entity, financial year, amount — and the amount stays the string it was
    written as, because it is money. See the field for why.

    Deliberately no fallback to the default when a variable is set but
    unparseable: the default is "nothing confirmed", which is also what a
    malformed entry has to mean. ``_families`` falls back because its default is
    a real policy; falling back here would turn a typo into silence that reads
    the same as an owner who has not answered yet.
    """
    raw = os.environ.get("CI_RETAINED_PAT")
    if not raw:
        return _default("retained_pat")
    out = []
    for part in raw.split(","):
        entity, _, rest = part.partition(":")
        fy, _, amount = rest.partition(":")
        if entity.strip() and fy.strip() and amount.strip():
            out.append((entity.strip(), fy.strip(), amount.strip()))
    return tuple(sorted(out))


@dataclass(frozen=True)
class CommercialThresholds:
    # ── currency ─────────────────────────────────────────────────────────────
    # The unit every money threshold below is denominated in, and the unit the
    # numbers computed against them are reported in. It sits inside the version
    # hash on purpose: a 10,000 floor in rupees and a 10,000 floor in dollars
    # are different policies, and without this they would stamp the same
    # version onto rows that are not comparable. ``policy.load_for_org``
    # replaces this with the organization's own currency.
    currency: str = "INR"
    # The zone every period boundary and "as of" date is measured in. Inside
    # the version hash with everything else: the same numeric policy applied in
    # two zones puts a month boundary in two different places, so rows stamped
    # with one are not comparable to rows stamped with the other.
    timezone: str = "Asia/Kolkata"

    # ── periods ──────────────────────────────────────────────────────────────
    # "Recent" is the window a current position is read from; "previous" is the
    # equal-length window immediately before it, so the two are comparable.
    recent_days: int = 90
    previous_days: int = 90
    # How far back a relationship's own "historical" baseline reaches. Longer
    # than the comparison window on purpose: the baseline should be what the
    # relationship normally earned, not merely last quarter.
    historical_lookback_days: int = 730

    # ── what counts as a real move ───────────────────────────────────────────
    # Percentage POINTS of margin. 3 pp is roughly where a distributor's margin
    # move stops being noise from mix and freight.
    min_margin_deterioration_pp: float = 0.03
    # The same question at a coarser setting: how far margin must fall before a
    # deterioration is worth *a person's queue*, as opposed to worth showing on a
    # screen. Deliberately a separate number from the one above — a distributor
    # wants the screens sensitive and the queue quiet, and one knob cannot do
    # both — but it belongs to the same object so there is one place an owner
    # edits margin sensitivity and one version stamped on what it produced.
    #
    # It used to be `SignalThresholds.margin_drop_points`, settable only by
    # redeploying with SIG_MARGIN_DROP_POINTS. So an owner who raised the
    # "Erosion threshold" in Settings to quieten the noise watched the commercial
    # screens go silent while the decision queue carried on exactly as before.
    # Default 0.05 rather than 0.03: it is the value that was in force, and the
    # fold is not the place to change what the platform detects.
    queue_margin_drop_pp: float = 0.05
    meaningful_cost_increase_pct: float = 0.05
    meaningful_price_change_pct: float = 0.02
    meaningful_volume_change_pct: float = 0.15

    # ── how far a cost move has to be before it can carry a division ─────────
    #
    # ``metrics.pass_through`` divides the realised price move by the cost move
    # that provoked it, and a denominator near zero is the one input that turns
    # an ordinary relationship into a headline. A ₹0.40 cost drift with a ₹12
    # price rise behind it is a 30x "pass-through" that says nothing about
    # pricing power and everything about rounding in a supplier's invoice.
    #
    # So a cost move smaller than this share of the baseline cost is not a small
    # ratio, it is *no ratio* — the relationship refuses with
    # ``COST_MOVE_IMMATERIAL`` rather than producing a number that would sort to
    # the top of every list. Deliberately larger than
    # ``meaningful_price_change_pct`` (0.02) and smaller than
    # ``meaningful_cost_increase_pct`` (0.05): this is not asking whether a cost
    # move is worth acting on, only whether it is big enough to divide by.
    #
    # In the version hash like every other threshold, because moving it changes
    # which relationships have a figure at all — and a screen that silently
    # gained forty rows between two quarters is one nobody can reconcile.
    pass_through_min_cost_move_pct: float = 0.03
    # The same guard, one level up. A category's pass-through is Σ price move ÷
    # Σ cost move in money, and those are signed: one item's cost rising and
    # another's falling can net to almost nothing while both were individually
    # material. The ratio then explodes for a reason that has nothing to do with
    # how this customer negotiates.
    #
    # So the net cost move must be at least this share of the gross (Σ of the
    # absolute moves) before the roll-up is reported. Below it the group refuses
    # with ``OFFSETTING_COST_MOVES`` and the item rows are still shown — the
    # facts survive, the composite does not. 0.5 says the movement has to point
    # one way more than it points both ways.
    pass_through_min_net_cost_move_share: float = 0.5

    # ── economic materiality ─────────────────────────────────────────────────
    # Rupees. A gap below this is real but not worth anyone's afternoon, and
    # prioritising by percentage instead of dsize is how teams end up working
    # trivial accounts first.
    min_material_gap: float = 10_000.0

    # ── evidence floors ──────────────────────────────────────────────────────
    min_transactions: int = 3          # below this: nothing is asserted
    min_transactions_strong: int = 6   # at/above this (with span): SUFFICIENT
    min_history_months: float = 3.0
    min_history_months_strong: float = 6.0
    # A peer benchmark drawn from one or two other customers is an anecdote.
    min_peer_customers: int = 3
    # Cost coverage: the share of a relationship's transactions that have an
    # applicable cost record. Below this, margin is not asserted at all.
    min_cost_coverage: float = 0.6

    # ── annualization ────────────────────────────────────────────────────────
    # A yearly figure extrapolated from six weeks of trading is a guess wearing
    # a suit. Require real span and real transaction count before annualizing.
    annualize_min_history_months: float = 6.0
    annualize_min_transactions: int = 4

    # ── peer benchmark staleness ─────────────────────────────────────────────
    # A peer whose last purchase predates this is not evidence about today.
    peer_recency_days: int = 365

    # ── share of wallet ──────────────────────────────────────────────────────
    #
    # What fraction of a customer's tooling spend comes to us. The platform
    # cannot see this directly — ``insight/dependency.py`` says so at length —
    # so ``insight/wallet.py`` reports a band with its basis named and refuses
    # where the basis is too thin. These floors decide where the refusal falls,
    # and they are here rather than in that module for the reason
    # ``target_margin_by_family`` is: they move every share figure downstream,
    # so they belong inside ``version``.
    #
    # The bound from observed asks divides our revenue by our revenue plus what
    # we are recorded as having lost. It is only as tight as the quoting is
    # disciplined: a customer whose orders mostly arrive without a recorded
    # quote looks like a high-share customer *because* nobody wrote the losses
    # down. That is what this floor exists to prevent — the one direction where
    # a missing record flatters the answer.
    #
    # 0.30 is not a confident number. It is a starting position that will be
    # wrong until a quarter of quoting stands behind it, and it is deliberately
    # low: a floor high enough to be safe would refuse every customer, and a
    # screen that always refuses teaches nobody anything. Revisit it against
    # real coverage rather than leaving it because it shipped.
    wallet_min_quote_coverage: float = 0.30
    # How long a declared share is worth anything. Somebody's view of a
    # customer's spend eighteen months ago describes a different shop floor.
    wallet_declaration_max_age_months: int = 12
    # How many lost quotes must stand behind a bound. One lost order is an
    # anecdote, and an anecdote rendered as a percentage range is still an
    # anecdote — the same discipline as ``min_peer_customers``.
    wallet_min_lost_quotes: int = 3
    # How wide a declared share's band is, either side of the stated number. A
    # declaration is somebody's estimate, so reporting it as a point would give
    # a guess the look of a measurement. ±0.10 says "about a third" rather than
    # "34%", which is the most a declaration can support.
    wallet_declared_band: float = 0.10

    # ── pricing policy (the authority; ``app.pricing`` reads it from here) ────
    # These used to live as module constants in ``app/pricing.py``, where the
    # Quote Builder read one set of numbers and the commercial analysis another.
    # One definition, one version hash, one place to change them.
    target_margin_default: float = 0.24
    # Tuple-of-pairs rather than a dict so the dataclass stays frozen, hashable
    # and JSON-stable for the version hash.
    target_margin_by_family: tuple[tuple[str, float], ...] = (
        ("solid_carbide_drill", 0.28),
        ("solid_carbide_endmill", 0.28),
        ("milling_insert", 0.30),
        ("drill_tip", 0.30),
        ("reamer", 0.27),
    )
    min_margin: float = 0.12            # hard floor — below this needs approval
    margin_floor: float = 0.15          # soft floor — below this is flagged
    # Retired, and out of Settings: how far below the recommended price a
    # salesperson was expected to stay. Nothing ever checked it — the two floors
    # above decide what needs a signature. The field itself stays because it is
    # inside the version hash: ``threshold_registry.rebuild`` refuses a recorded
    # policy whose fields are not today's, so dropping it would leave every line
    # judged before then with a policy nobody could replay. Nothing sets it and
    # nothing reads it.
    sales_discretion_band: float = 0.03
    # A recommended price is rounded to a multiple of this before it is shown,
    # because quoting ₹1,847.31 invites a conversation about the 31 paise. The
    # increment is currency-scaled, not universal: ₹5 is a sensible tick on a
    # ₹2,000 insert and $5 is a 5% distortion on a $100 one. 0 disables
    # rounding. Denominated in ``currency`` above.
    price_rounding_increment: float = 5.0

    # ── supply resolution bands ──────────────────────────────────────────────
    # pie-parser returns an equivalence score in [0, 1] — geometry plus grade
    # agreement — and deliberately does not say what counts as "equivalent".
    # That call is commercial policy, not nomenclature: it decides whether a
    # candidate is auto-selected onto a customer quote as a TECHNICAL
    # EQUIVALENT, presented as merely COMPATIBLE, or left as a POSSIBLE option
    # for someone to choose.
    #
    # They lived as module constants in ``app/pie_service.py`` — unversioned,
    # untested, and invisible to the policy screen — which is the same mistake
    # the pricing block above records having already made once. A quote line
    # says "technical equivalent" because of these two numbers, so a decision
    # row that cannot name them cannot explain itself.
    equivalence_tech_band: float = 0.85
    equivalence_compat_band: float = 0.60

    # ── quote-time quantity bands ────────────────────────────────────────────
    # Upper edges, inclusive. (1, 10, 50, 200) gives 1 / 2–10 / 11–50 / 51–200 /
    # 201+. Quantity is part of the identity of a price: the same item at 5
    # pieces and at 500 is not the same commercial question, and comparing a
    # quote against an all-quantities average silently mixes the two.
    quantity_band_edges: tuple[int, ...] = (1, 10, 50, 200)
    # A band reference drawn from a single past line is a coincidence.
    min_band_transactions: int = 2

    # ── quote exceptions ─────────────────────────────────────────────────────
    # A gap smaller than this is inside the noise of freight and rounding; a
    # quote screen that flags every ₹40 becomes a screen nobody reads.
    min_quote_exception_impact: float = 500.0
    # How far below a reference price counts as materially below.
    quote_price_tolerance_pct: float = 0.02

    # ── quote diagnosis ──────────────────────────────────────────────────────
    # Every number the diagnosis engine judges against, in one place and under
    # one version hash. The engine reads these and holds no literal of its own:
    # undefined thresholds are how every line ends up rendering a card, and
    # alert fatigue kills this product faster than a wrong diagnosis does.
    #
    # Starting values, to be tuned against outcomes. They are deliberately
    # stricter than the exception engine's, because an exception is a control a
    # reviewer already expects and a diagnosis is unsolicited advice.

    # How many median absolute deviations from the median an observation may sit
    # before the band stops believing it — applied symmetrically, in both
    # directions. Trimming the low tail and not the high one drifts every band
    # upward and inflates every opportunity figure, which is the failure that
    # ends trust in a pricing tool.
    diagnosis_mad_k: float = 3.0
    # Past this share of comparables removed as outliers, the band is not
    # describing a population any more. Confidence caps at WEAK and the
    # diagnosis carries POSSIBLE_EXCEPTIONAL_PRICE whichever way the rows fell.
    diagnosis_max_exclusion_rate: float = 0.25
    # The scale to trim against when the MAD collapses to zero — which is what a
    # customer who has paid the same price ten times looks like, so it is the
    # common case rather than an edge one. Anything further than this share away
    # from the median is not the going price. Wide on purpose: it is doing the
    # job of a spread that does not exist, and a narrow value here would start
    # calling ordinary variation an outlier.
    diagnosis_degenerate_band_pct: float = 0.10
    # "Recent", as the strength table's two rows mean it. Twelve months for
    # STRONG and eighteen for MODERATE: the looser grade is allowed older
    # evidence precisely because it is claiming less.
    diagnosis_recent_days: int = 365
    diagnosis_moderate_recent_days: int = 548
    # STRONG: this many comparables in tiers 1-2, this many of them recent, and
    # a band no wider than this relative to its own median.
    diagnosis_strong_min_comparables: int = 8
    diagnosis_strong_min_recent: int = 4
    diagnosis_strong_max_iqr_ratio: float = 0.15
    # MODERATE: the same three, over tiers 1-3 and the longer recency window.
    diagnosis_moderate_min_comparables: int = 4
    diagnosis_moderate_min_recent: int = 2
    diagnosis_moderate_max_iqr_ratio: float = 0.30
    # WEAK: anything at all, at any tier. Below it, nothing is asserted.
    diagnosis_weak_min_comparables: int = 2
    # ── what reaches a salesperson's screen ──────────────────────────────────
    # A card renders only when every one of these clears. Everything below them
    # is still computed, still stored and still available on demand — the
    # default state is silent, and silence is the design rather than a gap.
    #
    # Relative floor: a deviation smaller than this share of the band median is
    # inside the noise of freight, rounding and a good day.
    diagnosis_min_deviation_pct: float = 0.05
    # Absolute per-unit floor, so a 6% deviation on a ₹40 consumable does not
    # become a card. Money, so it is spelled in the book's own currency.
    diagnosis_min_deviation_per_unit: float = 25.0
    # And the line has to be worth the interruption in total, not only per unit.
    # Matches ``min_quote_exception_impact`` on purpose: a diagnosis that
    # surfaced below the threshold at which the exception engine already stays
    # quiet would be the same line arguing with itself.
    diagnosis_min_line_opportunity: float = 500.0
    # How far the whole of a customer's own band has to sit below the peer band
    # before that is an account-level finding rather than a negotiated
    # difference. Freight, terms and volume commitments genuinely differ between
    # accounts, so this is deliberately well clear of them.
    diagnosis_peer_gap_pct: float = 0.10
    # The smallest peer population that is a market rather than an anecdote.
    # Separate from ``min_peer_customers`` because that one governs a margin
    # benchmark on a review screen and this one can route an account-level
    # pricing finding to an owner.
    diagnosis_min_peer_customers: int = 3
    # ── how much a single attributed driver matters ──────────────────────────
    # ``quote_diagnosis.drivers`` splits a line's margin movement between the
    # price decision and the cost level and grades each half. Severity is how
    # much that half matters; ``rules.strength`` is how much to believe it, and
    # the two are not substitutes — a 9 pp effect off a two-row band is severe
    # and unbelievable at the same time, and one number for both would have to
    # lie about one of them.
    #
    # Deliberately NOT ``queue_margin_drop_pp`` or ``min_margin_deterioration_pp``
    # reused. Those grade a *relationship's* margin trend across two time
    # windows; this grades one half of one quote line's movement against its own
    # band. Folding them would mean a driver silently re-graded the day somebody
    # quietened the decision queue — the failure the comment on
    # ``queue_margin_drop_pp`` above is itself about.
    #
    # Percentage points, carried as a fraction like every other ``_pp`` here:
    # 0.05 is five points of margin.
    diagnosis_driver_major_pp: float = 0.05
    # Below this a driver is inside the noise of freight, rounding and a good
    # day — reported, because the reader has to see that the other factor was
    # measured and was flat, but never as a finding.
    diagnosis_driver_minor_pp: float = 0.01

    # ── inventory carrying cost ──────────────────────────────────────────────
    # What a rupee of stock costs to hold for a year, as a fraction: interest on
    # the money, warehousing, insurance, obsolescence. Owner-set, because it is
    # a real number about this business and a plausible-looking default would be
    # a made-up number driving a "write this off" recommendation.
    #
    # **This rate is RESTRICTED and must never reach a salesperson.** Monthly
    # holding cost is inventory value x rate / 12, and inventory value is
    # quantity x purchase cost — so a salesperson holding the drain, the
    # quantity and this rate recovers the cost by division. Unlike the floor
    # markup, which varies by family and takes many observations to unpick, this
    # is a single organization-wide constant: disclosing it once makes every
    # cost in the catalogue computable, permanently. See
    # ``commercial/insight/stock.py`` for how the two zones are kept apart.
    carrying_cost_annual_pct: float = 0.12
    # Nothing sold in this many days and the line is *dead* rather than merely
    # slow. Separate from the slow-moving mark below it so a screen can say
    # which of the two it means.
    dead_stock_days: int = 365
    slow_stock_days: int = 180
    #: Keep what a line costs to hold each month from salespeople? On unless an
    #: owner turns it off — their decision, December 2026.
    #:
    #: The drain is quantity x cost x rate / 12 and the quantity is on the row,
    #: so a reader who learns the rate recovers every purchase cost in the
    #: catalogue. Unlike the floor markup, which varies by family and takes many
    #: observations to unpick, this is one organization-wide constant —
    #: disclosed once, disclosed permanently. It used to be off until somebody
    #: remembered to say the rate had got out, which is what the field's name
    #: still says: saved policies and recorded versions hold it under that name.
    #:
    #: It is part of the thresholds version, so a screen rendered before and
    #: after the change is distinguishable.
    carrying_rate_is_published: bool = True

    # ── cost of capital ──────────────────────────────────────────────────────
    #
    # What a rupee of *customer credit* costs to fund for a year, as a fraction.
    # **RESTRICTED, and owner-set with no default — this is deliberately
    # ``None``.**
    #
    # Not the same number as ``carrying_cost_annual_pct`` above and not a
    # duplicate of it. That one is the all-in cost of holding *stock*: interest
    # on the money plus warehousing, insurance and obsolescence. A receivable
    # occupies no shelf and cannot go out of date; charging it the stock rate
    # would bill an invoice for floor space. What is left when those halves come
    # off is the money alone, which is what a receivable actually costs, and it
    # is a different figure — a business borrowing at 9% and writing stock down
    # at 3% has one rate here and another there.
    #
    # No default for the reason ``effective_tax_rate`` below has none: three
    # entities with possibly three lenders sit behind this platform, and a
    # plausible-looking 0.10 would be a made-up number driving a figure somebody
    # plans a payment run around. Left unset, ``insight/financing`` computes
    # nothing at all and names this field as what is missing — it does not fall
    # back to the carrying rate, which would silently charge receivables for
    # warehousing.
    #
    # RESTRICTED for the reason the carrying rate is: it is one
    # organization-wide constant, so anyone holding it and one financing figure
    # divides straight back to the revenue it was levied on. Both the reading it
    # feeds and the Settings screen that edits it are manager-or-owner only.
    cost_of_capital_annual_pct: Optional[float] = None
    # How much of what an account bought in the window must have SETTLED before
    # its measured days-to-pay is allowed to price the whole relationship.
    #
    # ``payments`` already refuses a lag below a minimum NUMBER of settled
    # invoices, and that is the right floor for "is this lag established". It is
    # the wrong floor on its own for a financing charge, because days-to-pay is
    # measured over settled documents only: an account with six small invoices
    # paid on the day and one large one still outstanding measures as a fast
    # payer, and the outstanding invoice is exactly the money the charge is
    # about. Without this the screen ranks the account holding the most of our
    # cash as the cheapest to serve.
    #
    # Inside the version hash like every other floor, so a figure computed last
    # quarter can say what rule produced it.
    financing_min_settled_share: float = 0.4

    # ── statutory payment timing (MSMED s.15 / income-tax s.43B(h)) ──────────
    #
    # Money owed to a registered micro or small supplier past the section 15
    # limit is disallowed as a deduction for that year. It is a cliff on a
    # date, not a slope, and every input to it except the supplier's status is
    # already computed here — which is why these are thresholds rather than
    # constants in a detector.
    #
    # **15 is the default and 45 is the ceiling, not the other way round.**
    # Absent a written agreement the Act allows fifteen days; a written
    # agreement may extend that to a maximum of forty-five. Defaulting to 45
    # because a Zoho dropdown says 45 would understate exposure on exactly the
    # suppliers with no contract, who are the ones the rule protects.
    msme_default_days: int = 15
    msme_max_agreed_days: int = 45
    # How far ahead the watchlist looks. A bill whose deadline is three months
    # out is not yet a decision; one inside this window is.
    msme_watch_horizon_days: int = 60

    # What a disallowed rupee of deduction actually costs, expressed as the
    # rate that would apply to it. **RESTRICTED, and owner-set with no default
    # — this is deliberately ``None``.**
    #
    # Three entities with possibly three constitutions and two regimes sit
    # behind this platform, and a plausible-looking 0.25 would be a made-up
    # number driving a figure somebody plans a payment run around. Left unset,
    # the watchlist still reports the date and the amount at risk — the two
    # facts that matter — and simply omits the cost estimate rather than
    # inventing one. Same discipline as ``carrying_cost_annual_pct`` above,
    # taken one step further because the consequence of being wrong is a tax
    # position rather than a stock decision.
    #
    # Note what this is *not*: the cost of a disallowance is not the tax on it.
    # The deduction returns in the year the money is actually paid, so the
    # economic cost is one year's carry on tax brought forward — which is why
    # ``commercial/insight/msme.py`` multiplies by the carrying rate as well,
    # and why sizing it as the full tax would overstate it roughly tenfold.
    effective_tax_rate: Optional[float] = None

    # ── withholding on purchases (income-tax s.194Q) ─────────────────────────
    #
    # A buyer above the turnover gate deducts on purchases from one resident
    # supplier beyond the party threshold, in a financial year. The seller-side
    # mirror, s.206C(1H), was omitted with effect from 1 April 2025, so there is
    # no longer an interaction to model — only this one obligation.
    #
    # ``s194q_org_gate_met`` is a fact about *us* that this platform cannot
    # derive: our own prior-year turnover spans three legal entities and lives
    # in Tally, not here. Off by default, and the detector emits nothing at all
    # while it is off — an alert derived from an unverified gate is a confident
    # statement about a statutory duty nobody confirmed applies.
    s194q_party_threshold: float = 5_000_000.0
    s194q_org_gate_met: bool = False

    # ── retained profit (owner-confirmed; there is no P&L here) ───────────────
    #
    # Profit after tax kept in the business, per legal entity per financial
    # year. Empty by default, and ``insight/selffunding`` says nothing at all
    # while it is empty — the same discipline as ``s194q_org_gate_met`` two
    # lines up, and for the same reason: it is a fact about *us* that this
    # platform cannot derive.
    #
    # **It is not derivable, and building it would be worse than not having
    # it.** PIE ingests documents, not a ledger: there is no opex, no tax and no
    # depreciation here, so the nearest thing available is gross profit — and
    # gross profit is not PAT. Substituting it is exactly the benign default
    # CLAUDE.md §1 forbids, and it would overstate retained profit by whatever
    # the business costs to run. Deriving the real figure would mean rebuilding
    # Profit & Loss, Balance Sheet, Cash Flow and Movement of Equity, all four
    # of which Zoho Books already reports natively, and getting accrual-vs-cash
    # or an inter-entity transaction subtly wrong would produce a confidently
    # wrong headline number rather than a visibly missing one.
    #
    # Per entity because three legal entities keep three sets of accounts and
    # each produces its own figure; per year because that is the period a PAT
    # figure exists for at all.
    #
    # Triples rather than a mapping so the dataclass stays frozen, hashable and
    # JSON-stable for the version hash — the shape ``target_margin_by_family``
    # and ``hsn_category_ranges`` already use.
    #
    # The amount is a **decimal string**, not a float. Money is ``Decimal``,
    # ``Decimal`` is not JSON-serializable, and ``version`` is a ``json.dumps``
    # of every field — so the figure is carried as the string it was entered as
    # and parsed back exactly where the arithmetic happens. Same round trip
    # ``insight/cashflow._money`` makes for the same reason.
    #
    # A loss year is representable and must stay so: a negative retained figure
    # is the reading this whole module exists to make visible.
    retained_pat: tuple[tuple[str, str, str], ...] = ()

    # ── the decision queue ───────────────────────────────────────────────────
    #
    # How money becomes rank. A decision derived from Business State is scored
    # from what it is worth, and this is the exchange rate: one priority point
    # per this many rupees at stake. Absolute rather than relative to the other
    # rows, so a decision's score does not move when an unrelated one appears —
    # a queue whose ordering shifts for reasons nobody can point at is a queue
    # nobody trusts twice.
    #
    # Versioned like every other threshold, so re-tuning the queue does not make
    # last quarter's rankings unexplainable.
    decision_rupees_per_point: float = 5_000.0
    # Stock covering more than this many months of its own measured offtake is
    # excess. Measured, not forecast: it is "you hold N months of what you have
    # historically sold", which is a ratio of two facts and not a prediction of
    # what will sell next.
    excess_cover_months: float = 12.0
    # What share of everything currently owed may sit with one customer before
    # that concentration is worth naming. A ratio (0.25 = a quarter of the
    # book), never a percentage — the same convention as every other share here.
    #
    # A judgement call rather than a derived number, which is exactly why it is
    # a setting: what counts as too much exposure depends on who the customer is
    # and how long the relationship has run, and the platform cannot know either.
    receivable_exposure_share: float = 0.25
    # What share of total purchase spend may sit with one supplier before the
    # concentration is worth naming. Higher than the receivable threshold on
    # purpose: buying most of your stock from one principal is ordinary in
    # distribution, while being owed most of your money by one customer is not.
    supplier_spend_share: float = 0.40

    # ── relationship bond strength ───────────────────────────────────────────
    #
    # How the five measured facets in ``insight/bonds.py`` combine into one
    # score. They are settings rather than constants for the same reason the
    # margin floor is: what makes a relationship strong is a judgement about
    # this business, and burying it in a module would make the score a black
    # box that nobody can argue with.
    #
    # Being here also means they are inside ``version`` — so re-weighting the
    # bond does not make last quarter's bonds unexplainable. A screen rendered
    # before and after a change is distinguishable, which is the whole reason
    # the version hash exists.
    #
    # They need not sum to 1: the composite renormalises over whichever facets
    # are measurable for a given counterparty, because a customer whose
    # invoices carry no due dates has *unknown* payment behaviour rather than
    # bad payment behaviour.
    #
    # Recency leads on purpose. Everything else describes what a relationship
    # has been; only recency says whether it still is.
    bond_weight_recency: float = 0.30
    bond_weight_consistency: float = 0.25
    bond_weight_breadth: float = 0.15
    #: Their share of this company's book. Named ``share`` rather than
    #: ``weight`` because ``weight`` already means "the weight of a facet" two
    #: lines up, and one word meaning two things in one block is how a
    #: mis-tuning happens.
    bond_weight_share: float = 0.15
    bond_weight_reliability: float = 0.15

    # ── which line of the business an item belongs to ────────────────────────
    #
    # HSN prefix → category, the last resort in ``commercial/categories.py``
    # after the item's own Zoho category and any manual override. Here rather
    # than in that module for the same reason ``target_margin_by_family`` is
    # here: it is a policy that moves every mix figure downstream of it, so it
    # belongs inside ``version``. Re-map a prefix and last quarter's coverage
    # stays explainable, because the version says what the map was.
    #
    # Matched as inclusive ranges over the four-digit HSN *heading*, numerically.
    # Ranges rather than string prefixes because the tariff is organised as
    # runs — 8456 through 8465 is "machine tools" as one block — and eleven
    # prefix entries to say one range is eleven places for somebody to leave a
    # gap. A single heading is written as a range whose ends are equal.
    #
    # Tuple-of-triples rather than a dict so the dataclass stays frozen,
    # hashable and JSON-stable for the version hash.
    #
    # Deliberately conservative: a heading is here only where it really does
    # mean one line. Chapter 82 as a whole covers spanners and files as well as
    # cutting tools, so the chapter is not mapped — its headings are, and they
    # split across two lines. An item this map cannot place is reported as
    # uncategorised, which is a much smaller problem than an item placed in the
    # wrong column.
    hsn_category_ranges: tuple[tuple[int, int, str], ...] = (
        # 8202 saws and saw blades; 8207–8209 interchangeable tools, knives and
        # blades for machines, and cermet tips — the carbide/HSS core.
        (8202, 8202, "CUTTING_TOOLS"),
        (8207, 8209, "CUTTING_TOOLS"),
        # Tool holders, arbors and work holders.
        (8466, 8466, "CUTTING_TOOLS"),
        # 8203–8206 hand tools, files, spanners and sets: real lines for this
        # trade, but not cutting tools.
        (8203, 8206, "CONSUMABLES"),
        # Abrasives, abrasive cloth and paper; self-adhesive tapes.
        (6804, 6805, "CONSUMABLES"),
        (3919, 3919, "CONSUMABLES"),
        # Screws, bolts, nuts and washers, and primary cells. Added after
        # measuring the live masters: 7318 was the single largest unmapped
        # heading in both books (22 items across SLS and 4U) and is
        # unambiguously hardware, and 8506 is the battery in a digital gauge.
        # Everything else left unmapped there is a one-off — a computer, a
        # pump, a project import — and stays honestly unplaced rather than
        # being swept into a line to flatter the coverage figure.
        (7318, 7318, "CONSUMABLES"),
        (8506, 8506, "CONSUMABLES"),
        # Petroleum oils. Broader than coolant, but in this book's purchase
        # pattern it is neat cutting oil far more often than anything else.
        (2710, 2710, "COOLANTS"),
        # Lubricating preparations — cutting fluids, way lubes, rust preventives.
        (3403, 3403, "COOLANTS"),
        # Drawing and measuring instruments; measuring, checking and regulating
        # instruments.
        (9017, 9017, "METROLOGY"),
        (9031, 9032, "METROLOGY"),
        # Machine tools as one block: 8456 laser/EDM, 8457 machining centres,
        # 8458 lathes, 8459 drilling/boring/milling, 8460 grinding, 8461
        # planing/shaping, 8462 forging/pressing, 8463 other working, 8464
        # stone/glass, 8465 wood.
        (8456, 8465, "MACHINES"),
    )

    # ── which floor family an item prices in ─────────────────────────────────
    #
    # `m_floor` is published per family in
    # `incentive_engine/config/parameters.yaml` and nothing mapped a product
    # onto those names, so every line priced at `default`. See
    # `commercial/floor_families.py` for why that was two problems and not one:
    # the floors were wrong family by family, and the disclosure defence — that
    # `m_floor` varies by family, so two observed lines still do not invert to
    # cost — was down to a single constant.
    #
    # Here rather than in `parameters.yaml` for the reason `hsn_category_ranges`
    # is here: this is a classification, it changes every floor downstream of
    # it, and it belongs inside the version hash so a floor computed last
    # quarter stays explicable. The *rates* stay in the parameter block under
    # I6. A classification is not a rate and the two are governed differently.
    #
    # This is where the tariff earns its keep, because it already draws the
    # distinction the families need and no catalogue category does:
    hsn_floor_family_ranges: tuple[tuple[int, int, str], ...] = (
        # 8209 — plates, sticks, tips and the like for tools, UNMOUNTED, of
        # cermets. That is an indexable insert and very little else, which
        # makes it the sharpest single heading in this table.
        (8209, 8209, "inserts"),
        # 8207 — the interchangeable tool itself: drills, endmills, taps,
        # reamers, boring and broaching tools. Mostly solid carbide or HSS in
        # this book. It also carries indexable tool *bodies*, which belong with
        # holders rather than here; the heading cannot separate them and a
        # catalogue category usually can, which is why ZOHO is tried first.
        (8207, 8207, "solid_carbide"),
        # 8466 — parts and accessories for machine tools: tool holders,
        # self-opening dieheads, work holders, arbors.
        (8466, 8466, "holders_toolsystems"),
        # Drawing and measuring instruments; measuring, checking and regulating
        # instruments.
        (9017, 9017, "metrology"),
        (9031, 9032, "metrology"),
        # Petroleum oils and lubricating preparations. Same caveat the line map
        # makes about 2710: broader than coolant, but in this book's purchase
        # pattern it is neat cutting oil far more often than anything else.
        (2710, 2710, "chemicals"),
        (3403, 3403, "chemicals"),
        # Machine tools, as one block.
        (8456, 8465, "machines"),
        # Deliberately absent: 8202 saws, 8208 machine knives, 8203–8206 hand
        # tools, 6804–6805 abrasives, 7318 hardware. Every one of them is a
        # real line for this trade and none of them is one of the six families,
        # so they price at the default multiplier and are counted as unplaced
        # rather than being pushed into the nearest family to flatter coverage.
    )

    # ── inferring a line from the principal who supplies it ──────────────────
    #
    # An authorised distributor's suppliers are mostly single-line: everything
    # from a coolant principal is coolant. So where the tariff code is blank,
    # the vendor's own catalogue is real evidence — but only where there is
    # enough of it, and only where that vendor is actually concentrated.
    #
    # Both floors are policy, so both are in the version hash. Loosening them
    # is loosening how much of the mix grid is inference rather than fact, and
    # that must be visible in the version a figure was stamped with.
    #
    # Fewer placed items than this from one vendor and their "dominant line" is
    # a coincidence.
    vendor_category_min_items: int = 4
    # And that dominant line must actually dominate. Kennametal sells inserts,
    # holders and gauges; at 0.7 a genuinely mixed principal infers nothing and
    # their unplaced items stay honestly uncategorised.
    vendor_category_dominance: float = 0.7

    # ── how much of the cycle a collections push is asked to move ────────────
    #
    # ``insight/capital`` turns the measured cycle into money: a day off DSO
    # releases one day of billings, so a five-day improvement is a figure
    # somebody can take to a funding conversation. These are the reductions it
    # prices.
    #
    # Policy rather than presentation, and therefore inside ``version``. What
    # counts as an achievable improvement is a commercial judgement about this
    # book's customers, and the same rupee figure computed against a different
    # grid is a different claim about what the business could do. A screen that
    # said "₹18L released" without the version saying which reduction produced
    # it would be unexplainable a quarter later.
    #
    # Days rather than a percentage, because DSO is a duration and a collections
    # conversation is held in days. Tuple, not a list, so the dataclass stays
    # frozen, hashable and JSON-stable for the version hash — the shape
    # ``quantity_band_edges`` uses and for the same reason.
    capital_dso_reduction_days: tuple[int, ...] = (5, 10, 15)

    # ── ordering the cross-sell gaps by observed adoption sequence ───────────
    #
    # ``insight/adoption`` counts, for every ordered pair of lines, how many
    # customers took the second after the first. Both figures below are evidence
    # floors rather than commercial policy, which is why neither is in
    # ``policy.EDITABLE``: an owner should not be able to make an empty ranking
    # produce output by lowering the bar it failed. They are in the version hash
    # for the opposite reason — a ranking computed last quarter has to be able
    # to say what rule produced it.
    #
    # Fewer customers than this holding *both* lines and the share is a
    # coincidence with a percentage sign on it, so the pair reports nothing at
    # all. Higher than ``mix``'s own affinity floor on purpose: this one counts
    # the intersection of two lines rather than the holders of one, and the
    # intersection is always the smaller number.
    crosssell_min_base_customers: int = 8
    # And the order has to be one-sided enough to be worth calling an order. At
    # 0.6, a pair split evenly between the two directions reports NO_ORDER —
    # which is a measurement — instead of ranking a gap on a coin toss.
    crosssell_min_sequence_share: float = 0.6

    @classmethod
    def from_env(cls) -> "CommercialThresholds":
        return cls(
            currency=os.environ.get("DEFAULT_CURRENCY", "INR").strip().upper() or "INR",
            timezone=(os.environ.get("BUSINESS_TIMEZONE", "").strip()
                      or "Asia/Kolkata"),
            carrying_cost_annual_pct=_f("CI_CARRYING_COST_ANNUAL_PCT",
                                        _default("carrying_cost_annual_pct")),
            dead_stock_days=_i("CI_DEAD_STOCK_DAYS", _default("dead_stock_days")),
            slow_stock_days=_i("CI_SLOW_STOCK_DAYS", _default("slow_stock_days")),
            # Unset, or anything not understood, keeps the figure withheld.
            carrying_rate_is_published=(
                os.environ.get("CI_CARRYING_RATE_IS_PUBLISHED", "").strip().lower()
                not in ("0", "false", "no", "off")),
            # Unset stays unset, exactly as ``effective_tax_rate`` below.
            # ``_f`` would turn a missing variable into a number, and the whole
            # point of this one being ``None`` is that there is none to invent.
            cost_of_capital_annual_pct=(
                float(os.environ["CI_COST_OF_CAPITAL_ANNUAL_PCT"])
                if os.environ.get("CI_COST_OF_CAPITAL_ANNUAL_PCT", "").strip()
                else _default("cost_of_capital_annual_pct")),
            msme_default_days=_i("CI_MSME_DEFAULT_DAYS",
                                 _default("msme_default_days")),
            msme_max_agreed_days=_i("CI_MSME_MAX_AGREED_DAYS",
                                    _default("msme_max_agreed_days")),
            msme_watch_horizon_days=_i("CI_MSME_WATCH_HORIZON_DAYS",
                                       _default("msme_watch_horizon_days")),
            # Unset stays unset. ``_f`` would turn a missing variable into a
            # number, and the whole point of this one being ``None`` is that
            # there is no defensible default for it.
            effective_tax_rate=(float(os.environ["CI_EFFECTIVE_TAX_RATE"])
                                if os.environ.get("CI_EFFECTIVE_TAX_RATE", "").strip()
                                else _default("effective_tax_rate")),
            s194q_party_threshold=_f("CI_S194Q_PARTY_THRESHOLD",
                                     _default("s194q_party_threshold")),
            s194q_org_gate_met=(
                os.environ.get("CI_S194Q_ORG_GATE_MET", "").strip().lower()
                in ("1", "true", "yes")),
            retained_pat=_retained_pat(),
            decision_rupees_per_point=_f("CI_DECISION_RUPEES_PER_POINT",
                                         _default("decision_rupees_per_point")),
            excess_cover_months=_f("CI_EXCESS_COVER_MONTHS",
                                   _default("excess_cover_months")),
            receivable_exposure_share=_f("CI_RECEIVABLE_EXPOSURE_SHARE",
                                         _default("receivable_exposure_share")),
            supplier_spend_share=_f("CI_SUPPLIER_SPEND_SHARE",
                                    _default("supplier_spend_share")),
            bond_weight_recency=_f("CI_BOND_WEIGHT_RECENCY",
                                   _default("bond_weight_recency")),
            bond_weight_consistency=_f("CI_BOND_WEIGHT_CONSISTENCY",
                                       _default("bond_weight_consistency")),
            bond_weight_breadth=_f("CI_BOND_WEIGHT_BREADTH",
                                   _default("bond_weight_breadth")),
            bond_weight_share=_f("CI_BOND_WEIGHT_SHARE",
                                 _default("bond_weight_share")),
            bond_weight_reliability=_f("CI_BOND_WEIGHT_RELIABILITY",
                                       _default("bond_weight_reliability")),
            recent_days=_i("CI_RECENT_DAYS", 90),
            previous_days=_i("CI_PREVIOUS_DAYS", 90),
            historical_lookback_days=_i("CI_HISTORICAL_LOOKBACK_DAYS", 730),
            min_margin_deterioration_pp=_f("CI_MIN_MARGIN_DETERIORATION_PP", 0.03),
            # `SIG_MARGIN_DROP_POINTS` is still read, and still means what it
            # meant, so a deployment that set it keeps the value it chose.
            queue_margin_drop_pp=_f("CI_QUEUE_MARGIN_DROP_PP",
                                    _f("SIG_MARGIN_DROP_POINTS", 0.05)),
            meaningful_cost_increase_pct=_f("CI_MEANINGFUL_COST_INCREASE_PCT", 0.05),
            meaningful_price_change_pct=_f("CI_MEANINGFUL_PRICE_CHANGE_PCT", 0.02),
            meaningful_volume_change_pct=_f("CI_MEANINGFUL_VOLUME_CHANGE_PCT", 0.15),
            pass_through_min_cost_move_pct=_f(
                "CI_PASS_THROUGH_MIN_COST_MOVE_PCT",
                _default("pass_through_min_cost_move_pct")),
            pass_through_min_net_cost_move_share=_f(
                "CI_PASS_THROUGH_MIN_NET_COST_MOVE_SHARE",
                _default("pass_through_min_net_cost_move_share")),
            min_material_gap=_f("CI_MIN_MATERIAL_GAP", 10_000.0),
            min_transactions=_i("CI_MIN_TRANSACTIONS", 3),
            min_transactions_strong=_i("CI_MIN_TRANSACTIONS_STRONG", 6),
            min_history_months=_f("CI_MIN_HISTORY_MONTHS", 3.0),
            min_history_months_strong=_f("CI_MIN_HISTORY_MONTHS_STRONG", 6.0),
            min_peer_customers=_i("CI_MIN_PEER_CUSTOMERS", 3),
            min_cost_coverage=_f("CI_MIN_COST_COVERAGE", 0.6),
            annualize_min_history_months=_f("CI_ANNUALIZE_MIN_HISTORY_MONTHS", 6.0),
            annualize_min_transactions=_i("CI_ANNUALIZE_MIN_TRANSACTIONS", 4),
            peer_recency_days=_i("CI_PEER_RECENCY_DAYS", 365),
            wallet_min_quote_coverage=_f("CI_WALLET_MIN_QUOTE_COVERAGE", 0.30),
            wallet_declaration_max_age_months=_i(
                "CI_WALLET_DECLARATION_MAX_AGE_MONTHS", 12),
            wallet_min_lost_quotes=_i("CI_WALLET_MIN_LOST_QUOTES", 3),
            wallet_declared_band=_f("CI_WALLET_DECLARED_BAND", 0.10),
            target_margin_default=_f("CI_TARGET_MARGIN_DEFAULT", 0.24),
            target_margin_by_family=_families(),
            min_margin=_f("CI_MIN_MARGIN", 0.12),
            margin_floor=_f("CI_MARGIN_FLOOR", 0.15),
            price_rounding_increment=_f("CI_PRICE_ROUNDING_INCREMENT", 5.0),
            quantity_band_edges=_edges(),
            min_band_transactions=_i("CI_MIN_BAND_TRANSACTIONS", 2),
            min_quote_exception_impact=_f("CI_MIN_QUOTE_EXCEPTION_IMPACT", 500.0),
            quote_price_tolerance_pct=_f("CI_QUOTE_PRICE_TOLERANCE_PCT", 0.02),
            diagnosis_mad_k=_f("CI_DIAGNOSIS_MAD_K", 3.0),
            diagnosis_max_exclusion_rate=_f("CI_DIAGNOSIS_MAX_EXCLUSION_RATE", 0.25),
            diagnosis_degenerate_band_pct=_f(
                "CI_DIAGNOSIS_DEGENERATE_BAND_PCT", 0.10),
            diagnosis_recent_days=_i("CI_DIAGNOSIS_RECENT_DAYS", 365),
            diagnosis_moderate_recent_days=_i(
                "CI_DIAGNOSIS_MODERATE_RECENT_DAYS", 548),
            diagnosis_strong_min_comparables=_i(
                "CI_DIAGNOSIS_STRONG_MIN_COMPARABLES", 8),
            diagnosis_strong_min_recent=_i("CI_DIAGNOSIS_STRONG_MIN_RECENT", 4),
            diagnosis_strong_max_iqr_ratio=_f(
                "CI_DIAGNOSIS_STRONG_MAX_IQR_RATIO", 0.15),
            diagnosis_moderate_min_comparables=_i(
                "CI_DIAGNOSIS_MODERATE_MIN_COMPARABLES", 4),
            diagnosis_moderate_min_recent=_i("CI_DIAGNOSIS_MODERATE_MIN_RECENT", 2),
            diagnosis_moderate_max_iqr_ratio=_f(
                "CI_DIAGNOSIS_MODERATE_MAX_IQR_RATIO", 0.30),
            diagnosis_weak_min_comparables=_i(
                "CI_DIAGNOSIS_WEAK_MIN_COMPARABLES", 2),
            diagnosis_min_deviation_pct=_f("CI_DIAGNOSIS_MIN_DEVIATION_PCT", 0.05),
            diagnosis_min_deviation_per_unit=_f(
                "CI_DIAGNOSIS_MIN_DEVIATION_PER_UNIT", 25.0),
            diagnosis_min_line_opportunity=_f(
                "CI_DIAGNOSIS_MIN_LINE_OPPORTUNITY", 500.0),
            diagnosis_peer_gap_pct=_f("CI_DIAGNOSIS_PEER_GAP_PCT", 0.10),
            diagnosis_min_peer_customers=_i("CI_DIAGNOSIS_MIN_PEER_CUSTOMERS", 3),
            diagnosis_driver_major_pp=_f(
                "CI_DIAGNOSIS_DRIVER_MAJOR_PP",
                _default("diagnosis_driver_major_pp")),
            diagnosis_driver_minor_pp=_f(
                "CI_DIAGNOSIS_DRIVER_MINOR_PP",
                _default("diagnosis_driver_minor_pp")),
            crosssell_min_base_customers=_i(
                "CI_CROSSSELL_MIN_BASE_CUSTOMERS",
                _default("crosssell_min_base_customers")),
            crosssell_min_sequence_share=_f(
                "CI_CROSSSELL_MIN_SEQUENCE_SHARE",
                _default("crosssell_min_sequence_share")),
        )

    # ── pricing-policy lookups ───────────────────────────────────────────────
    def target_margin(self, family: Optional[str]) -> float:
        """The target margin for a tool family, or the default."""
        if family:
            for name, value in self.target_margin_by_family:
                if name == family:
                    return value
        return self.target_margin_default

    def retained_pat_for(self, financial_year: str) -> dict[str, str]:
        """Confirmed retained profit for one financial year, entity → amount.

        Raw strings on the way out, deliberately. These are money, money is
        ``Decimal``, and a config lookup that returned floats would drop the
        last paise of a figure somebody typed off an audited account. The
        conversion belongs where the arithmetic is — ``insight/selffunding``
        parses once and sums in ``Decimal``.

        An entity absent from the result has *not* confirmed that year, which is
        a different thing from having confirmed a zero, and the caller has to be
        able to tell those apart.
        """
        return {entity: amount
                for entity, fy, amount in self.retained_pat if fy == financial_year}

    def retained_pat_years(self) -> tuple[str, ...]:
        """Every financial year any entity has confirmed, newest last."""
        return tuple(sorted({fy for _, fy, _ in self.retained_pat}))

    def money(self, amount, unknown: str = "unknown") -> str:
        """An amount spelled in this policy's currency — ``₹4,00,000``.

        Lives here for the same reason ``target_margin`` does: the currency is
        part of the policy, so the thing that knows the policy is the thing
        that can spell an amount without being told twice.
        """
        from .money import money as _fmt
        return _fmt(amount, self.currency, unknown=unknown)

    def rate(self, amount, unknown: str = "unknown") -> str:
        """The price of one, in this policy's currency — ``₹12.40``."""
        from .money import rate as _fmt
        return _fmt(amount, self.currency, unknown=unknown)

    # ── incentive scheme ─────────────────────────────────────────────────────
    # There are deliberately no incentive rates here.
    #
    # Four of them used to live in this dataclass, for a scheme paid on price
    # realisation against what a customer last paid. That scheme has been
    # replaced by contribution above floor, and its rates now live in exactly
    # one place: ``incentive_engine/config/parameters.yaml``, which is
    # versioned, effective-dated, and published before the year it applies to.
    #
    # Compensation policy in two homes is the failure this codebase warns about
    # in CLAUDE.md §2 under "responsibility duplication": the copy that gets
    # edited is never the copy that pays. A response that reports both a
    # thresholds version and an incentive-config version is telling the truth
    # about which parameters produced which numbers.

    @cached_property
    def serialized(self) -> str:
        """The exact bytes ``version`` hashes over. Computed once per instance.

        Extracted from ``version`` because the registry needs the *pre-image*,
        not just the digest: a hash does not invert, so the only moment the
        values behind a stamp are available is the moment the stamp is minted.
        Recomputing them anywhere else would be a second answer to one question
        — and the two would agree exactly until somebody changed one, at which
        point every recorded row would fail its re-hash check and read as
        corrupt.

        ``cached_property`` works on a frozen dataclass: it writes
        ``instance.__dict__`` directly and never goes through the frozen
        ``__setattr__``. Caching is safe for the same reason the class is frozen
        — the values cannot move — and it removes a per-row ``json.dumps`` plus
        ``sha256`` from the metrics recompute, which stamps every row it writes.
        """
        return json.dumps(asdict(self), sort_keys=True)

    @cached_property
    def version(self) -> str:
        """Stable short hash of the threshold values (reproducibility).

        The ``remember`` call is not a stray side effect and must not be tidied
        away. This property is the *only* place in the codebase where a stamp is
        minted, and it is reached by paths that never touch ``policy.py`` —
        ``load_commercial_thresholds().version`` is the environment-derived half
        of the policy, which is precisely the half nothing used to record.
        Recording here means every stamp that can reach a persisted row has had
        its pre-image remembered first, which is what lets the flush handler
        write a value it never computed itself.
        """
        version = "ci_" + hashlib.sha256(self.serialized.encode()).hexdigest()[:10]
        threshold_registry.remember("commercial", version, self.serialized)
        return version


def load_commercial_thresholds() -> CommercialThresholds:
    return CommercialThresholds.from_env()
