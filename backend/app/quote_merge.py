"""Two changes to one quote, put together.

A quote is one row whose lines are written back whole, and a request holds its
copy for as long as it takes: a few milliseconds to set a price, several seconds
to ask live books about a product or read a forty-line enquiry. Whoever saved
last wrote their copy over everybody else's, so a price typed while a product was
being looked up was accepted, shown, and gone a second later — and twelve prices
entered quickly kept six.

So a save compares three versions: the quote as this request read it (``base``),
as it left it (``mine``), and as the row stands now (``theirs``). What only one
side touched is kept from that side. What both touched, to different ends, is
refused by name. Nothing is ever dropped quietly, which is the property that
matters: the price somebody typed is what the customer is sent.

Pure functions over states, with no session: ``quote_workspace.save`` holds the
row while it calls this.
"""
from __future__ import annotations

from typing import Any

#: Quote-level facts that move together: a customer's name without their id is
#: a different customer.
_HEADER = (("customerId", "customer"), ("ownerId",))

#: What a line says about the *request*, which stays true whichever product
#: answers it. Everything else on a line is about the product, so it does not
#: carry over to another one.
_REQUEST_KEYS = frozenset({"reqQty", "proposed"})

State = dict[str, Any]


class EditConflict(Exception):
    """Both sides changed the same thing. The message is for whoever was second."""


def merge(base: State, mine: State, theirs: State) -> State:
    """``theirs`` with this request's own changes applied to it.

    Each is ``quote_workspace.snapshot``'s shape. Raises ``EditConflict``.
    """
    if theirs == base:
        return mine
    out = dict(theirs)
    for keys in _HEADER:
        if any(mine[k] != base[k] for k in keys):
            if (any(theirs[k] != base[k] for k in keys)
                    and any(theirs[k] != mine[k] for k in keys)):
                raise EditConflict(
                    "The customer on this quote" if "customer" in keys
                    else "The owner of this quote")
            out.update({k: mine[k] for k in keys})
    out["fields"] = _merge_fields(base["fields"], mine["fields"], theirs["fields"])
    _refuse_lines_for_another_customer(base, mine, theirs)
    out["lines"] = _merge_lines(base["lines"], mine["lines"], theirs["lines"])
    return out


def _merge_fields(base: State, mine: State, theirs: State) -> State:
    out = dict(theirs)
    for key in base.keys() | mine.keys():
        if mine.get(key) == base.get(key):
            continue
        if theirs.get(key) not in (base.get(key), mine.get(key)):
            raise EditConflict("The details of this quote")
        if key in mine:
            out[key] = mine[key]
        else:
            out.pop(key, None)
    return out


def _refuse_lines_for_another_customer(base: State, mine: State, theirs: State) -> None:
    """Lines are resolved under a customer — their own names for things, their
    company's books — so a line answered for one cannot join a quote that has
    since become another's."""
    for moved, other in ((theirs, mine), (mine, theirs)):
        if (moved["customerId"], moved["customer"]) == (base["customerId"], base["customer"]):
            continue
        before = {ln["id"]: ln for ln in base["lines"]}
        if any(ln["id"] not in before
               or ln["supplyCode"] != before[ln["id"]]["supplyCode"]
               for ln in other["lines"]):
            raise EditConflict("The customer on this quote")


def _merge_lines(base: list[State], mine: list[State], theirs: list[State]) -> list[State]:
    was = {ln["id"]: ln for ln in base}
    ours = {ln["id"]: ln for ln in mine}
    out: list[State] = []
    for number, current in enumerate(theirs, start=1):
        before = was.get(current["id"])
        if before is None:                       # they added it
            out.append(current)
        elif current["id"] in ours:
            out.append(_merge_line(before, ours[current["id"]], current, number))
        elif current != before:                  # removed here, changed there
            raise EditConflict(f"Line {number}")
    kept = {ln["id"] for ln in theirs}
    for number, ln in enumerate(mine, start=1):
        if ln["id"] in kept:
            continue
        if ln["id"] not in was:                  # added here
            out.append(ln)
        elif ln != was[ln["id"]]:                # changed here, removed there
            raise EditConflict(f"Line {number}")
    return out


def _merge_line(base: State, mine: State, theirs: State, number: int) -> State:
    changed = {k for k in mine if mine[k] != base.get(k)}
    others = {k for k in theirs if theirs[k] != base.get(k)}
    if any(mine[k] != theirs[k] for k in changed & others):
        raise EditConflict(f"Line {number}")
    # A price, a cost or a note entered against one product is not about the
    # product the line has just been moved to.
    if (("supplyCode" in changed and others - _REQUEST_KEYS - changed)
            or ("supplyCode" in others and changed - _REQUEST_KEYS - others)):
        raise EditConflict(f"Line {number}")
    return {**theirs, **{k: mine[k] for k in changed}}
