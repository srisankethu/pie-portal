"""The facts about a company that decide how its figures are read.

Which day an order falls on, whose statutes reach it, and what sales tax it
charges. All three belong to the tenant and not to the deployment, because one
installation can hold an Indian distributor and an American one, and all three
used to be answered for every tenant as if it were Indian.

The time zone and the country are columns on ``Organization``. The sales tax is
held in ``Organization.config``, the home of the other per-tenant choices that
are a value and not a record (``erp_fields.py``, ``ai/byok.py``).

Not in ``commercial/policy``: every field there is inside the policy's version
stamp, and a tax rate decides no price, margin or threshold. The currency is not
here either. It is chosen once, at sign-up, because every stored amount is in it.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from sqlalchemy.orm import Session

from . import clock
from .commercial import jurisdiction
from .config import settings
from .domain import models

_TAX_KEY = "sales_tax"
_LABEL_CHARS = 24


class CompanyError(ValueError):
    """A detail that cannot be kept, with the reason."""


@dataclass(frozen=True)
class SalesTax:
    """What a quote line is taxed at when the books hold no rate for its item."""

    label: str
    #: A ratio. ``None`` means nobody has said, which is not the same as 0: a
    #: rate of 0 is a company that charges none.
    rate: Optional[float]


def sales_tax(org: Optional[models.Organization]) -> SalesTax:
    """The rate and name this company's quotes fall back on.

    Its own, once an owner has set one. Otherwise the deployment's, for a company
    it was meant for: every one of them where whoever runs the installation set
    ``SALES_TAX_RATE``, and only an Indian one where nobody did, because the
    built-in 18% is GST. For any other company the rate is not known, and a
    total must say so and not borrow another country's tax.
    """
    held = ((org.config if org is not None else None) or {}).get(_TAX_KEY)
    if isinstance(held, Mapping):
        return SalesTax(str(held.get("label") or "Sales tax"), held.get("rate"))
    if settings.SALES_TAX_RATE_IS_SET or org is None or _is_indian(org):
        return SalesTax(settings.SALES_TAX_LABEL, settings.SALES_TAX_RATE)
    return SalesTax("Sales tax", None)


def sales_tax_for(session: Session, organization_id: str) -> SalesTax:
    return sales_tax(session.get(models.Organization, organization_id))


def _is_indian(org: models.Organization) -> bool:
    """By either fact, since neither alone is always on record: the country is
    filled in by a check on the books, and the currency is there from day one."""
    return (jurisdiction.normalize(org.country) == "IN"
            or (org.currency or "").strip().upper() == "INR")


def clean_timezone(name: Optional[str]) -> Optional[str]:
    """A zone this server can measure a day in, or ``None`` for a blank.

    Refused and not stored when it is not one, because ``clock.zone`` answers a
    name it cannot read with the deployment's own zone. An American company
    would go on running on Indian time with a time zone apparently set.
    """
    zone = (name or "").strip()
    if not zone:
        return None
    if not clock.is_zone(zone):
        raise CompanyError(
            f"{zone!r} is not a time zone this platform knows. Use a name such "
            f"as America/Chicago.")
    return zone


def learn(session: Session, organization_id: str, info: Mapping[str, Any]) -> None:
    """Record what the connected books say about where the company is.

    Only ever filled in, never overwritten: an owner who has set one meant it.
    A country is taken only when its label places *exactly*, because a misplaced
    one would turn the statutory screens' refusal into a wrong answer.
    """
    org = session.get(models.Organization, organization_id)
    if org is None:
        return
    zone = str(info.get("time_zone") or "").strip()
    if not (org.timezone or "").strip() and clock.is_zone(zone):
        org.timezone = zone
    country = jurisdiction.alpha2_from_label(info.get("country"))
    if not (org.country or "").strip() and country:
        org.country = country
    session.flush()


def describe(session: Session, organization_id: str) -> dict[str, Any]:
    """The details as Settings shows them. ``None`` where nobody has said."""
    org = session.get(models.Organization, organization_id)
    tax = sales_tax(org)
    return {
        "currency": org.currency, "timezone": org.timezone,
        "country": org.country, "sales_tax_label": tax.label,
        "sales_tax_rate": tax.rate,
    }


def save(session: Session, organization_id: str, *, timezone: Optional[str],
         country: Optional[str], sales_tax_label: str,
         sales_tax_rate: Optional[float]) -> dict[str, Any]:
    """Replace the details with these. The caller commits, and audits."""
    zone = clean_timezone(timezone)
    code = jurisdiction.normalize(country)
    if code is not None and not re.fullmatch(r"[A-Z]{2}", code):
        raise CompanyError(
            "A country is its two-letter code, for example US or DE.")
    label = " ".join((sales_tax_label or "").split())
    if not label or len(label) > _LABEL_CHARS:
        raise CompanyError(
            f"Name the tax as it appears on a quote, for example VAT, in "
            f"{_LABEL_CHARS} characters or fewer.")
    if sales_tax_rate is not None and not (
            math.isfinite(sales_tax_rate) and 0 <= sales_tax_rate < 1):
        raise CompanyError(
            "A tax rate is a ratio from 0 up to 1: 0.05 for 5%.")

    org = session.get(models.Organization, organization_id)
    org.timezone, org.country = zone, code
    wanted = SalesTax(label, sales_tax_rate)
    # Written only when it differs, so saving a time zone does not turn the
    # deployment's default into this company's own choice.
    if wanted != sales_tax(org):
        org.config = {**(org.config or {}),
                      _TAX_KEY: {"label": label, "rate": sales_tax_rate}}
    session.flush()
    return describe(session, organization_id)
