"""What stays on a quote line when its product, or the quote's customer, changes.

Two things a person puts on a line describe the *product* — a negotiated rate, a
supplier's cost — and one describes the *request*: the customer's own words. The
first two used to stay behind on a different product or vanish when the product
was named; the third was overwritten by the catalogue's number, so the next
customer inherited the first one's private code.
"""
from __future__ import annotations

import pytest
from sqlalchemy.orm import sessionmaker

import dbsupport
from app.domain import models
from app.identity import service as identity_service
from app.zoho import ZohoItem
from app.pie_service import Candidate, Resolution, pie_service
from app.store import Line, Quote, store


class Books:
    """A ledger holding every code at a list price of 2,720."""

    available = True

    def get_item(self, code):
        return ZohoItem(code=code, name=code, item_id=f"i-{code}", in_books=True,
                        list_price=2720.0, cost=1500.0, stock=5)


def _line(**over) -> Line:
    base = dict(id="L1", raw="insert x10", reqCode="insert", reqDesc="insert",
                reqQty=10, rel="AMBIGUOUS", supplyCode=None, candidates=[],
                outcome="AMBIGUOUS", semantics="REQUIREMENT")
    return Line(**{**base, **over})


# ── naming the product ──────────────────────────────────────────────────────
def test_naming_the_item_keeps_the_price_and_cost_entered_for_the_request():
    """A price brought over from the ERP was 360, and choosing which item the
    line was made it the catalogue's 2,720."""
    ln = _line(quoted=360.0, priceSource="USER")
    store.set_custom_cost(ln, 250.0, user_id="u1", note="supplier offer")
    store.select_supply(ln, "CNMG-1", Books())
    assert (ln.supplyCode, ln.quoted, ln.priceSource) == ("CNMG-1", 360.0, "USER")
    assert (ln.customCost, ln.customCostNote) == (250.0, "supplier offer")


def test_naming_the_item_on_an_unpriced_line_opens_it_at_list():
    ln = _line()
    store.select_supply(ln, "CNMG-1", Books())
    assert (ln.quoted, ln.priceSource) == (2720.0, "LIST")


def test_another_product_takes_neither_the_price_nor_the_cost_of_the_last():
    ln = _line(supplyCode="CNMG-1", quoted=360.0, priceSource="USER")
    store.set_custom_cost(ln, 250.0, user_id="u1", note="supplier offer", restricted=True)
    store.select_supply(ln, "DNMG-9", Books())
    assert (ln.quoted, ln.priceSource) == (2720.0, "LIST")
    assert ln.customCost is None and ln.effective_cost() == 1500.0
    assert (ln.customCostNote, ln.customCostBy, ln.customCostRestricted) == ("", None, False)


def test_the_same_product_spelt_the_ledgers_way_is_not_another_product():
    ln = _line(supplyCode="CNMG 120408-MP", quoted=360.0, priceSource="USER")
    store.set_custom_cost(ln, 250.0, user_id="u1")
    store.select_supply(ln, "cnmg120408-mp", Books())
    assert (ln.quoted, ln.customCost) == (360.0, 250.0)


# ── the customer ────────────────────────────────────────────────────────────
def _engine(monkeypatch, answers):
    """Resolves (scope, text) from ``answers``; anything else is a question."""
    asked = []

    def resolve(text, scope=None, *a, **kw):
        asked.append((scope, text))
        code = answers.get((scope, text))
        if code is None:
            return Resolution(text, text, "", "AMBIGUOUS", None, [], "AMBIGUOUS", "IDENTITY")
        return Resolution(text, code, code, "EXACT", code,
                          [Candidate(code=code, desc=code, rel="EXACT")],
                          "CONFIRMED", "IDENTITY")
    monkeypatch.setattr(pie_service, "resolve", resolve)
    return asked


def test_a_quote_moved_to_another_customer_is_read_from_what_was_written(monkeypatch):
    """Rane's `7781` is confirmed as 2001174. Moved to Pitti, who have confirmed
    nothing, the line was resolved from 2001174 and stayed exact and ready."""
    asked = _engine(monkeypatch, {("rane", "7781"): "2001174", ("pitti", "2001174"): "2001174"})
    q = Quote(id="q1", number="QB-1", customer="Rane")
    store.add_rfq(q, "7781 - 10 nos", Books(), "rane")
    assert q.lines[0].supplyCode == "2001174"

    store.set_customer(q, "Pitti", None, Books(), "pitti")
    assert asked[-1] == ("pitti", "7781")
    assert q.lines[0].supplyCode is None
    assert q.lines[0].reqCode == "7781"
    # And back again, which only works while the words are still there.
    store.set_customer(q, "Rane", None, Books(), "rane")
    assert q.lines[0].supplyCode == "2001174"


def test_the_words_survive_being_saved_and_an_older_line_still_opens(monkeypatch):
    asked = _engine(monkeypatch, {("rane", "7781"): "2001174"})
    q = Quote(id="q1", number="QB-1", customer="Rane")
    store.add_rfq(q, "7781 - 10 nos", Books(), "rane")
    state = q.lines[0].to_state()
    assert Line.from_state(state).asked == "7781"
    del state["asked"]
    q.lines[:] = [Line.from_state(state)]
    store.set_customer(q, "Pitti", None, Books(), "pitti")
    assert asked[-1] == ("pitti", "2001174"), "all an older line has"


def test_a_cost_goes_with_the_same_product_to_another_customer(monkeypatch):
    """Whole: management's number without the mark that it is management's is
    a cost with nothing keeping it from the desk."""
    _engine(monkeypatch, {("rane", "2001174"): "2001174", ("pitti", "2001174"): "2001174"})
    q = Quote(id="q1", number="QB-1", customer="Rane")
    store.add_rfq(q, "2001174 - 10 nos", Books(), "rane")
    store.set_custom_cost(q.lines[0], 250.0, user_id="u1", note="offer", restricted=True)
    store.set_customer(q, "Pitti", None, Books(), "pitti")
    ln = q.lines[0]
    assert (ln.customCost, ln.customCostNote, ln.customCostBy) == (250.0, "offer", "u1")
    assert ln.customCostRestricted
    assert "customCost" not in ln.to_dict(mgmt=False)


# ── taking a confirmed code back ────────────────────────────────────────────
@pytest.fixture()
def session():
    s = sessionmaker(bind=dbsupport.fresh_engine())()
    yield s
    s.close()


def test_a_confirmed_code_can_be_taken_back_and_confirmed_as_something_else(session):
    def confirm(target):
        return identity_service.confirm_proposed_identity(
            session, "org_pie", identity_id="rane", code="7781",
            proposed_record_id=target, selected_record_id=target, user_id="u1")

    wrong = confirm("2001174")
    assert identity_service.retire_code_mapping(
        session, "org_pie", mapping_id=wrong.mapping_id, user_id="owner") is wrong
    assert identity_service.active_code_mappings(session, "org_pie") == []
    event = session.query(models.IdentityEvent).filter_by(action="CODE_MAPPING_RETIRED").one()
    assert (event.actor, event.identity_id) == ("owner", "rane")
    assert "7781 -> 2001174" in event.detail

    right = confirm("2561455")
    assert identity_service.active_code_mapping(
        session, "org_pie", identity_id="rane", code=" 7781 ") is right


def test_a_code_is_taken_back_once_and_only_by_its_own_organization(session):
    row = identity_service.confirm_code_mapping(
        session, "org_pie", identity_id="rane", code="7781", target_record_id="2001174")
    assert identity_service.retire_code_mapping(
        session, "org_other", mapping_id=row.mapping_id) is None
    assert row.active
    assert identity_service.retire_code_mapping(session, "org_pie", mapping_id=row.mapping_id)
    assert identity_service.retire_code_mapping(
        session, "org_pie", mapping_id=row.mapping_id) is None
