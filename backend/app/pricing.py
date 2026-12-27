"""Management-side pricing policy, applied to a Quote Builder line.

The *policy* — target margins by tool family, the hard minimum, the soft floor,
the salesperson's discretionary band — is no longer defined here. It lives in
``app.commercial.config.CommercialThresholds`` alongside every other commercial
threshold, so there is exactly one place to change it and exactly one version
hash covering it. This module is the thin application of that policy to a line.

That consolidation matters: before it, the Quote Builder recommended a price
from constants in this file while the Customer × Item analysis judged the very
same margin against a different set, and nothing kept the two in step.

These computations are the "full economics" the design keeps out of the
salesperson client entirely. The API layer is responsible for never serialising
any of it to a sales-role response — this module just computes it.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Optional

from .commercial.config import CommercialThresholds, load_commercial_thresholds


def _th() -> CommercialThresholds:
    return load_commercial_thresholds()


def __getattr__(name: str):
    """Module-level policy constants, resolved from the central thresholds.

    Kept as attributes (``pricing.MARGIN_FLOOR``) because callers and tests read
    them that way, but resolved on access so an env override applies without a
    reimport — and so there is no second copy of the number to drift.
    """
    th = _th()
    if name == "DEFAULT_TARGET":
        return th.target_margin_default
    if name == "FAMILY_TARGET":
        return dict(th.target_margin_by_family)
    if name == "SALES_BAND":
        return th.sales_discretion_band
    if name == "MIN_MARGIN":
        return th.min_margin
    if name == "MARGIN_FLOOR":
        return th.margin_floor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass
class Economics:
    """Management-only economics for a priced line."""

    cost: Optional[float]
    list_price: Optional[float]
    recommended: Optional[float]
    quoted: Optional[float]
    margin: Optional[float]           # on the quoted price
    below_floor: bool

    def to_dict(self) -> dict:
        return {
            "cost": self.cost, "list_price": self.list_price,
            "recommended": self.recommended, "quoted": self.quoted,
            "margin": self.margin, "below_floor": self.below_floor,
        }


def target_margin(family: Optional[str],
                  th: Optional[CommercialThresholds] = None) -> float:
    return (th or _th()).target_margin(family)


def recommend_price(cost: Optional[float], family: Optional[str],
                    th: Optional[CommercialThresholds] = None) -> Optional[float]:
    """Recommended selling price to hit the family target margin, rounded.

    The rounding increment is policy, not a constant: it used to be a literal 5,
    which reads as "nearest ₹5" and is right for a rupee-priced insert, but the
    same literal against a $100 tool rounds away 5% of the price. An increment
    of 0 returns the unrounded figure.

    **Rounding never takes the price below the organization's own floor.** The
    nearest 5 to ₹12.49 is ₹10, which on a cost of ₹9.49 makes 5%, and the
    nearest 5 to ₹1.97 is nothing at all: the desk's "Use the recommended rate"
    then set a rate the same policy sends for approval. Where the increment is
    that coarse against the item, it is the wrong increment for it, and the
    price that makes the target margin is recommended to the paisa instead —
    not the next increment up, which on a ₹1.97 screw is ₹5.
    """
    if cost is None or cost <= 0:
        return None
    th = th or _th()
    target = target_margin(family, th)
    rec = cost / (1 - target)
    step = th.price_rounding_increment
    if step <= 0:
        return rec
    rounded = _multiple(rec / step, step)
    # A family may be given a target under the review floor. Its own target is
    # then the most that can be asked of the rounding.
    floor = min(max(th.margin_floor, th.min_margin), target)
    margin = margin_pct(rounded, cost)
    if margin is None or margin < floor:
        return float(Decimal(str(rec)).quantize(_PAISA, rounding=ROUND_CEILING))
    return rounded


#: The smallest amount a rate is quoted in. Two decimals: paise, cents.
_PAISA = Decimal("0.01")


def _multiple(of: float, step: float) -> float:
    """The nearest whole number of ``step``, without the binary residue that
    made 239 steps of 0.05 come out as 11.950000000000001."""
    return float(Decimal(str(step)) * round(of))


def discounted(rate: float, pct: float) -> float:
    """``rate`` less ``pct`` percent, to the paisa.

    To the paisa and not to the rupee. Whole units are what a screen shows in a
    headline; a *rate* is what the customer is charged per piece, and 10% off
    ₹0.45 is ₹0.41, not nothing.
    """
    off = Decimal(str(rate)) * (100 - Decimal(str(pct))) / 100
    return float(off.quantize(_PAISA, rounding=ROUND_HALF_UP))


def margin_pct(price: Optional[float], cost: Optional[float]) -> Optional[float]:
    if price is None or cost is None or price <= 0:
        return None
    return (price - cost) / price


def compute_economics(
    cost: Optional[float], list_price: Optional[float],
    quoted: Optional[float], family: Optional[str],
    th: Optional[CommercialThresholds] = None,
) -> Economics:
    th = th or _th()
    rec = recommend_price(cost, family, th)
    margin = margin_pct(quoted, cost)
    below = margin is not None and margin < th.margin_floor
    return Economics(cost=cost, list_price=list_price, recommended=rec,
                     quoted=quoted, margin=margin, below_floor=below)


def within_authority(requested: Optional[float], recommended: Optional[float],
                     th: Optional[CommercialThresholds] = None) -> bool:
    """Is a salesperson's requested price within their discretionary band?"""
    if requested is None or recommended is None:
        return False
    return requested >= recommended * (1 - (th or _th()).sales_discretion_band)
