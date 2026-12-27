"""Which of the ERP's own quote fields a salesperson is shown.

An administrator can add any field to a quote in their ERP, and the sync carries
all of them verbatim (``ingestion.normalize._source_attributes``). Some businesses
keep the expected cost or the margin there. This platform cannot tell that field
from a quote type by its name, and a guess that is wrong once has shown cost to a
salesperson, so it does not guess: a custom field reaches nobody below management
until an owner says it may.

What has been marked is held in ``Organization.config``, the home of the other
per-tenant choices that are a value and not a record (``ai/byok.py``,
``ingestion/scheduler.py``). It is not ``quote_fields``, which is the form this
platform asks its own quotes to fill in, and not ``commercial/source_concepts``,
which says what a field *means*: a field can be understood and still not be for
the sales desk.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .domain import models
from .ingestion.normalize import _QUOTE_SOURCE_FIELDS

_CONFIG_KEY = "erp_fields_shown_to_sales"

#: How much of one value the settings screen is given to recognise a field by.
_EXAMPLE_CHARS = 60


class FieldError(ValueError):
    """A choice that cannot be kept, with the reason."""


def marked(session: Session, org: str) -> frozenset[str]:
    """The custom fields an owner has said a salesperson may see."""
    row = session.get(models.Organization, org)
    held = (row.config or {}).get(_CONFIG_KEY) if row is not None else None
    return frozenset(k for k in held if isinstance(k, str)) if isinstance(
        held, list) else frozenset()


def readable_by(session: Session, org: str, *,
                management: bool) -> Optional[frozenset[str]]:
    """The keys this reader may be sent, or ``None`` for every one of them.

    The branch is always among them. It is a field the source defines for
    everybody and this platform asks for by name, not one somebody added.
    """
    if management:
        return None
    return marked(session, org) | frozenset(_QUOTE_SOURCE_FIELDS)


def listing(session: Session, org: str) -> list[dict[str, Any]]:
    """Every custom field the synced quotes carry, for whoever decides.

    With how many quotes hold it and one value, because the name alone does not
    say whether ``UD_Field_07`` is a cost. A field marked earlier that no quote
    carries now is still listed: it is still marked, and the next quote to carry
    it will be shown.
    """
    shown = marked(session, org)
    count: dict[str, int] = {key: 0 for key in shown}
    example: dict[str, str] = {}
    for bag in session.scalars(
            select(models.QuoteDoc.source_attributes)
            .where(models.QuoteDoc.organization_id == org)
            .order_by(models.QuoteDoc.date.desc(), models.QuoteDoc.external_ref)):
        for key, value in _custom(bag):
            count[key] = count.get(key, 0) + 1
            example.setdefault(key, _example(value))
    return [{"key": key, "quotes": count[key], "example": example.get(key),
             "shown_to_sales": key in shown} for key in sorted(count)]


def show(session: Session, org: str, keys: list[str]) -> list[dict[str, Any]]:
    """Make the fields shown to a salesperson exactly ``keys``.

    Refuses a key no quote carries: it would sit there unseen and start showing
    whatever the ERP one day puts under that name.
    """
    wanted = {str(key).strip() for key in keys}
    known = {f["key"] for f in listing(session, org)}
    unknown = sorted(wanted - known)
    if unknown:
        raise FieldError(f"No quote from your ERP carries {', '.join(unknown)}.")
    row = session.get(models.Organization, org)
    if row is None:
        raise FieldError("This organization does not exist.")
    # A whole new dict: see ``Organization.config`` on in-place writes.
    row.config = {**(row.config or {}), _CONFIG_KEY: sorted(wanted)}
    session.flush()
    return listing(session, org)


def _custom(bag: Optional[Mapping[str, Any]]) -> list[tuple[str, Any]]:
    return [(k, v) for k, v in (bag or {}).items() if k not in _QUOTE_SOURCE_FIELDS]


def _example(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= _EXAMPLE_CHARS else text[:_EXAMPLE_CHARS - 1] + "…"
