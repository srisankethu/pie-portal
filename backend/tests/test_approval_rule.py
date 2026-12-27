"""One rule for "does this line need signing", asked four ways.

The send, the window onto it, the quote list and the request to have a line
approved each had an answer of their own, and a quote could be refused by one
and refused help by the next. These tests put a line on a saved quote and ask
all four, because the property that matters is that they agree — each of them
passed its own tests while they did not.
"""
from __future__ import annotations

import dataclasses
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import dbsupport
from app import approvals, quote_workspace
from app.commercial import approval_rule, policy as commercial_policy
from app.commercial.config import CommercialThresholds
from app.commercial.quote_exceptions import NEGATIVE_MARGIN, NO_CHARGE, NO_COST_BASIS
from app.db import get_session
from app.domain import models
from app.routers import admin, approvals as approvals_router, platform_auth, quote
from app.routers import quote_intelligence
from app.seed import SEED_PASSWORD, ensure_org_and_users
from app.signals.base import CostRow
from app.store import Candidate, Line

ORG = "org_pie"
OWNER = "s.menon@pie.example"
MANAGER = "m.rao@pie.example"
SALES = "r.nair@pie.example"
TODAY = date.today()
TH = CommercialThresholds()


# ── the cost a line is judged on ─────────────────────────────────────────────
def _bill(cost: str, days_ago: int = 30) -> CostRow:
    return CostRow(product_id="p1", date=TODAY - timedelta(days=days_ago),
                   qty=Decimal("10"), unit_cost=Decimal(cost), source_ref={},
                   external_ref=f"B-{days_ago}")


def _judged(**kwargs):
    kwargs.setdefault("costs", [])
    return approval_rule.judged_cost(product_id="p1", qty=Decimal("10"),
                                     as_of=TODAY, **kwargs)


def test_the_bill_answers_before_the_item_master_and_a_zero_answers_nothing():
    assert _judged(costs=[_bill("100")],
                   item_master_cost=Decimal("90")).unit_cost == Decimal("100")
    # A bill at ₹0 is a field nobody filled in. It used to win for being the
    # latest, and an item at no cost clears every floor there is.
    assert _judged(costs=[_bill("100", 60), _bill("0", 5)]).unit_cost == Decimal("100")
    assert _judged(costs=[_bill("0")],
                   item_master_cost=Decimal("90")).unit_cost == Decimal("90")
    assert _judged(item_master_cost=Decimal("0")).unit_cost is None


def test_a_cost_the_desk_enters_cannot_lower_the_bar():
    lower = _judged(costs=[_bill("100")], custom_cost=Decimal("60"),
                    custom_cost_from_desk=True)
    assert lower.unit_cost == Decimal("100") and lower.set_aside == Decimal("60")
    higher = _judged(costs=[_bill("100")], custom_cost=Decimal("130"),
                     custom_cost_from_desk=True)
    assert higher.unit_cost == Decimal("130") and higher.set_aside is None
    # Nothing on record: the desk's number is the only one, and what the field
    # exists for. It is what the line is judged on, and it says whose it is.
    first = _judged(custom_cost=Decimal("60"), custom_cost_from_desk=True)
    assert first.unit_cost == Decimal("60") and first.desk_only
    assert not higher.desk_only and not lower.desk_only


def test_a_cost_management_enters_stands_in_either_direction():
    for entered in ("60", "130"):
        j = _judged(costs=[_bill("100")], custom_cost=Decimal(entered))
        assert j.unit_cost == Decimal(entered) and j.set_aside is None
    # With nothing on record it is still a manager's word, not the desk's.
    assert not _judged(custom_cost=Decimal("60")).desk_only


# ── the verdict ──────────────────────────────────────────────────────────────
def _verdict(price, cost="100", **kwargs):
    return approval_rule.verdict_for(
        quantity=Decimal("10"), quoted_unit_price=Decimal(price),
        unit_cost=None if cost is None else Decimal(cost),
        as_of=TODAY, th=TH, **kwargs)


def test_giving_goods_away_needs_signing_whether_or_not_we_know_the_cost():
    for cost in ("100", None):
        v = _verdict("0", cost)
        assert v.requires_approval and v.below_cost, cost
        assert NO_CHARGE in v.codes


def test_a_price_nobody_can_check_needs_signing_at_any_price():
    """No cost on record used to clear every floor, because each rule that could
    object sits behind "is there a cost"."""
    for price in ("1", "500", "9999999"):
        v = _verdict(price, None)
        assert v.requires_approval and v.codes == (NO_COST_BASIS,), price
        assert not v.below_cost, "a manager may sign it; nobody has shown a loss"
    # The same where the only cost is the desk's own, however good it looks.
    assert _verdict("500", "100", cost_desk_only=True).codes == (NO_COST_BASIS,)
    assert not _verdict("500", "100").requires_approval


def test_below_cost_is_told_apart_from_merely_thin():
    assert _verdict("99").codes == (NEGATIVE_MARGIN,) and _verdict("99").below_cost
    thin = _verdict("105")
    assert thin.requires_approval and not thin.below_cost


def test_the_review_floor_needs_signing_only_where_the_owner_says_so():
    price = "115"      # 13.04%: above the 12% approval floor, below the 15% review
    assert not _verdict(price).requires_approval
    assert _verdict(price, review_needs_approval=True).requires_approval
    assert not _verdict("118", review_needs_approval=True).requires_approval


# ── through the product ──────────────────────────────────────────────────────
@pytest.fixture()
def client():
    engine = dbsupport.fresh_engine()
    Maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False,
                         future=True)
    with Maker() as s:
        ensure_org_and_users(s)
        s.add(models.Customer(customer_id="c1", organization_id=ORG, external_id="c1",
                              name="Acme Engineering", assigned_user_id="usr_sales"))
        s.commit()

    api = FastAPI()
    for r in (platform_auth, quote, admin, approvals_router, quote_intelligence):
        api.include_router(r.router)

    def _override():
        sess = Maker()
        try:
            yield sess
            sess.commit()
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()

    api.dependency_overrides[get_session] = _override
    tc = TestClient(api)
    tc.Maker = Maker
    tc.tokens = {}
    return tc


def _hdr(c, email):
    if email not in c.tokens:
        r = c.post("/api/v1/auth/login",
                   json={"email": email, "password": SEED_PASSWORD})
        assert r.status_code == 200, r.text
        c.tokens[email] = {"Authorization": f"Bearer {r.json()['token']}"}
    return c.tokens[email]


def _line(id_="L1", *, price=None, cost=100.0, code="ITEM-1", qty=10, family=None):
    return Line(id=id_, raw=code, reqCode=code, reqDesc=code, reqQty=qty, rel="EXACT",
                supplyCode=code, outcome="OK", semantics="EXACT", inBooks=True,
                candidates=([Candidate(code=code, desc=code, rel="EXACT", score=1.0,
                                       attributes={"product_family": family})]
                            if family else []),
                family=family, listPrice=200.0, quoted=price, priceSource="USER",
                cost=cost, costSource="ITEM")


def _quote(c, *lines, owner="usr_sales"):
    """A saved quote carrying these lines, owned by ``owner``."""
    with c.Maker() as s:
        q = quote_workspace.create(s, ORG, user_id=owner, customer="Acme Engineering",
                                   customer_id="c1")
        q.lines.extend(lines)
        quote_workspace.save(s, q, owner)
        s.commit()
        return q.id


def _billed(c, code, cost, days_ago=30):
    """An item the books have a purchase bill for."""
    with c.Maker() as s:
        s.add(models.Product(product_id=f"p-{code}", organization_id=ORG,
                             external_id=code, name=code, active=True))
        s.add(models.CostRecord(
            organization_id=ORG, external_ref=f"B-{code}:1", product_id=f"p-{code}",
            date=TODAY - timedelta(days=days_ago), qty=Decimal("10"),
            unit_cost=Decimal(cost), source_ref={"record_type": "bill"}))
        s.commit()


def _ask(c, email, qid, line_id="L1", **body):
    return c.post("/api/v1/approvals/quote-line", headers=_hdr(c, email),
                  json={"quote_id": qid, "line_id": line_id, "reason": "volume", **body})


def _decide(c, email, rid, status="APPROVED", note="agreed"):
    return c.post(f"/api/v1/approvals/{rid}/decide", headers=_hdr(c, email),
                  json={"status": status, "note": note})


def _assess(c, email, qid, *, price, product="ITEM-1", line_id="L1", qty=10):
    r = c.post("/api/v1/quote-intelligence/assess", headers=_hdr(c, email),
               json={"customer": "Acme Engineering", "quote_id": qid,
                     "lines": [{"line_id": line_id, "product": product, "qty": qty,
                                "proposed_price": price}]})
    assert r.status_code == 200, r.text
    return r.json()["lines"][0]


def _gate(c, qid, email=OWNER):
    return c.get(f"/api/v1/approvals/quotes/{qid}/gate", headers=_hdr(c, email)).json()


def _readiness(c, qid):
    rows = c.get("/api/v1/quotes", headers=_hdr(c, OWNER)).json()["quotes"]
    return next(r["readiness"] for r in rows if r["id"] == qid)


def _sent(c, qid, email=SALES):
    return c.post(f"/api/v1/quotes/{qid}/mark-sent", headers=_hdr(c, email))


def _agree(c, qid, *, needs: bool, price):
    """Every surface gives the same answer about a one-line quote."""
    assert _gate(c, qid)["can_submit"] is (not needs)
    assert _readiness(c, qid) == ("NEEDS_APPROVAL" if needs else "READY")
    assert _assess(c, OWNER, qid, price=price)["blocking"] is needs
    assert _assess(c, SALES, qid, price=price)["blocking"] is needs
    assert _ask(c, SALES, qid).status_code == (201 if needs else 400)
    assert _sent(c, qid).status_code == (403 if needs else 200)


@pytest.mark.parametrize("price, needs", [(99.0, True), (105.0, True),
                                          (115.0, False), (130.0, False)])
def test_every_surface_agrees_about_one_line(client, price, needs):
    """₹115 on a ₹100 cost is 13% — between the two floors, and the price that
    was refused at Send and refused again at "Ask for approval"."""
    _agree(client, _quote(client, _line(price=price)), needs=needs, price=price)


def test_the_owners_switch_makes_the_review_floor_need_signing(client):
    r = client.patch("/api/v1/admin/policy", headers=_hdr(client, OWNER),
                     json={"require_approval_below_review_floor": True})
    assert r.status_code == 200
    qid = _quote(client, _line(price=115.0))
    _agree(client, qid, needs=True, price=115.0)
    rid = client.get("/api/v1/approvals", headers=_hdr(client, MANAGER)
                     ).json()["requests"][0]["approval_request_id"]
    assert _decide(client, MANAGER, rid).status_code == 200
    assert _gate(client, qid)["can_submit"] is True
    assert _sent(client, qid).json()["ok"] is True


def test_the_floors_an_owner_saved_are_the_floors_a_quote_is_held_to(client):
    """The settings screen saved them and the quote was judged on the shipped
    ones: ₹122 on a ₹100 cost is 18%, above both of those."""
    with client.Maker() as s:
        commercial_policy.save_for_org(
            s, ORG, {"min_margin": 0.19, "margin_floor": 0.20,
                     "target_margin_default": 0.40}, user_id="usr_owner")
        s.commit()
    qid = _quote(client, _line(price=122.0))
    view = client.get(f"/api/v1/quotes/{qid}", headers=_hdr(client, OWNER)).json()
    assert view["marginFloor"]["floor"] == 0.20
    assert view["filterCounts"]["MFLOOR"] == 1
    assert view["lines"][0]["economics"]["below_floor"] is True
    assert view["lines"][0]["recommended"] == pytest.approx(100 / 0.6, abs=5)
    _agree(client, qid, needs=True, price=122.0)


def test_the_target_price_is_the_lines_own_familys(client):
    """The screen never sent the family, so every target it showed was the
    default's."""
    with client.Maker() as s:
        policy = models.CommercialPolicy(
            organization_id=ORG, overrides={"target_margin_by_family": {"drills": 0.5}})
        s.add(policy)
        s.commit()
    qid = _quote(client, _line(price=200.0, family="drills"))
    refs = _assess(client, OWNER, qid, price=200.0)["references"]
    target = next(r for r in refs if r["code"] == "TARGET_MARGIN_PRICE")
    assert target["value"] == pytest.approx(200.0)


# ── who is asking ────────────────────────────────────────────────────────────
def test_the_desk_is_told_its_own_unsent_line_needs_signing(client):
    """The cost is only on the item, and the quote is new: no trail attributes
    it to anybody, so the desk's own line cost was withheld from its own
    assessment. It said nothing was wrong, offered no button, and Send refused.
    """
    qid = _quote(client, _line(price=105.0))
    seen = _assess(client, SALES, qid, price=105.0)
    assert seen["requires_approval"] is True
    assert "NO_COST_BASIS" not in [e["code"] for e in seen["exceptions"]]
    assert "economics" not in seen, "the verdict, never the cost"


def test_a_colleagues_quote_cannot_be_asked_about(client):
    qid = _quote(client, _line(price=105.0), owner="usr_manager")
    r = _ask(client, SALES, qid)
    assert r.status_code == 403, r.text
    with client.Maker() as s:
        assert s.query(models.ApprovalRequest).count() == 0


def test_the_request_is_about_the_saved_line_and_not_what_was_posted(client):
    """The item, customer and price all came from the body, so a loss-making
    line could be signed as a healthy one."""
    _billed(client, "HEALTHY", "10")
    qid = _quote(client, _line(price=105.0))
    r = _ask(client, SALES, qid, product="HEALTHY", customer="Somebody Else")
    assert r.status_code == 201, r.text
    subject = client.get(f"/api/v1/approvals/{r.json()['approval_request_id']}",
                         headers=_hdr(client, OWNER)).json()["subject"]
    assert subject["product_ref"] == "ITEM-1" and subject["unit_cost"] == 100.0
    assert subject["customer"] == "Acme Engineering"


def test_asking_about_a_price_that_has_since_moved_is_refused(client):
    qid = _quote(client, _line(price=105.0))
    for stale in ({"proposed_price": 104.0}, {"qty": 9}):
        r = _ask(client, SALES, qid, **stale)
        assert r.status_code == 409, r.text
        assert "changed since you opened it" in r.json()["detail"]
    assert _ask(client, SALES, qid, proposed_price=105.0, qty=10).status_code == 201


def test_an_unknown_quote_line_or_unsaved_form_cannot_be_asked_about(client):
    qid = _quote(client, _line(price=105.0))
    assert _ask(client, SALES, "no-such-quote").status_code == 404
    assert _ask(client, SALES, qid, line_id="L9").status_code == 404
    with client.Maker() as s:
        form = quote_workspace.create_form(s, ORG, user_id="usr_sales")
        form.lines.append(_line(price=105.0))
        quote_workspace.save(s, form, "usr_sales")
        s.commit()
        form_id = form.id
    r = _ask(client, SALES, form_id)
    assert r.status_code == 409 and "Save quote" in r.json()["detail"]


def test_whoever_asks_for_the_price_cannot_sign_it_even_on_a_colleagues_request(client):
    """A request is reused, so a manager who re-priced the line resubmitted the
    salesperson's row — which still named the salesperson — and signed it."""
    qid = _quote(client, _line(price=110.0))
    rid = _ask(client, SALES, qid).json()["approval_request_id"]
    client.post(f"/api/v1/quotes/{qid}/lines/L1/price", json={"price": 104.0},
                headers=_hdr(client, MANAGER))
    again = _ask(client, MANAGER, qid)
    assert again.json()["approval_request_id"] == rid
    refused = _decide(client, MANAGER, rid)
    assert refused.status_code == 403
    assert refused.json()["detail"] == "You cannot approve your own request"
    assert _decide(client, OWNER, rid).status_code == 200


# ── what an approval covers ──────────────────────────────────────────────────
def _approved(c, **line):
    qid = _quote(c, _line(**{"price": 105.0, **line}))
    rid = _ask(c, SALES, qid).json()["approval_request_id"]
    assert _decide(c, MANAGER, rid).status_code == 200
    assert _gate(c, qid)["can_submit"] is True
    return qid


def _edit(c, qid, **changes):
    with c.Maker() as s:
        q = quote_workspace.load(s, ORG, qid)
        for name, value in changes.items():
            setattr(q.lines[0], name, value)
        quote_workspace.save(s, q, None)
        s.commit()


@pytest.mark.parametrize("changes, said", [
    ({"quoted": 101.0}, "price changed"),
    ({"reqQty": 500}, "quantity changed"),
    ({"supplyCode": "ITEM-2", "reqCode": "ITEM-2"}, "item changed"),
    # Said without the word: the desk may not be told the cost moved.
    ({"cost": 104.0}, "terms changed"),
])
def test_an_approval_ends_when_what_was_signed_changes(client, changes, said):
    qid = _approved(client)
    _edit(client, qid, **changes)
    gate = _gate(client, qid, SALES)
    assert gate["can_submit"] is False
    assert f"{said} since approval" in gate["blocked_reason"]
    assert "cost" not in gate["blocked_reason"].lower()
    assert _sent(client, qid).status_code == 403


def test_an_approval_survives_a_better_price_or_a_lower_cost(client):
    qid = _approved(client)
    _edit(client, qid, quoted=108.0)
    assert _gate(client, qid)["can_submit"] is True
    _edit(client, qid, quoted=105.0, cost=99.0)
    assert _gate(client, qid)["can_submit"] is True


def test_a_managers_signature_is_not_the_owners_once_the_cost_passes_the_price(client):
    qid = _approved(client)
    _edit(client, qid, cost=106.0)
    assert _gate(client, qid)["can_submit"] is False
    again = _ask(client, SALES, qid).json()
    assert _decide(client, MANAGER, again["approval_request_id"]).status_code == 403


def test_taking_the_line_off_the_quote_takes_its_block_with_it(client):
    """The gate judged the last snapshot of every line there had ever been, so
    a removed one went on holding the quote back with nothing left to fix."""
    qid = _quote(client, _line("L1", price=105.0), _line("L2", price=150.0, code="ITEM-2"))
    assert _sent(client, qid).status_code == 403       # records the snapshot
    r = client.delete(f"/api/v1/quotes/{qid}/lines/L1", headers=_hdr(client, SALES))
    assert r.status_code == 200
    assert _gate(client, qid)["can_submit"] is True
    assert _readiness(client, qid) == "READY"
    assert _sent(client, qid).json()["ok"] is True


# ── costs that are not costs, prices that are not prices ─────────────────────
def test_a_low_cost_typed_by_the_desk_does_not_buy_a_way_past_the_floor(client):
    """₹105 on an item we last bought at ₹100, with ₹40 typed over it."""
    _billed(client, "ITEM-1", "100")
    qid = _quote(client, _line(price=105.0, cost=None))
    r = client.post(f"/api/v1/quotes/{qid}/lines/L1/cost", headers=_hdr(client, SALES),
                    json={"cost": 40})
    assert r.status_code == 200
    _agree(client, qid, needs=True, price=105.0)
    econ = _assess(client, MANAGER, qid, price=105.0)["economics"]
    assert econ["unit_cost"] == 100.0 and econ["cost_set_aside"] == 40.0

    # The same number from a manager is a decision, and it stands.
    client.post(f"/api/v1/quotes/{qid}/lines/L1/cost", headers=_hdr(client, MANAGER),
                json={"cost": 40})
    assert _gate(client, qid)["can_submit"] is True


def test_what_the_desk_typed_says_nothing_new_about_the_cost_on_record(client):
    """Walking the *cost* field must not find the real one. The verdict on a
    price is the same whatever lower cost is typed beside it."""
    _billed(client, "ITEM-1", "100")
    qid = _quote(client, _line(price=130.0, cost=None))
    seen = set()
    for typed in (1, 40, 80, 99, 100):
        client.post(f"/api/v1/quotes/{qid}/lines/L1/cost", headers=_hdr(client, SALES),
                    json={"cost": typed})
        a = _assess(client, SALES, qid, price=130.0)
        assert "economics" not in a and "cost_set_aside" not in str(a)
        seen.add((a["blocking"], tuple(e["code"] for e in a["exceptions"])))
    assert len(seen) == 1, seen


@pytest.mark.parametrize("typed", [None, 40])
def test_a_first_time_part_needs_a_managers_word(client, typed):
    """Nothing on record, at a price that would be a fine margin on whatever the
    desk typed. It went out with nobody having checked it."""
    qid = _quote(client, _line(price=500.0, cost=None))
    if typed is not None:
        client.post(f"/api/v1/quotes/{qid}/lines/L1/cost", headers=_hdr(client, SALES),
                    json={"cost": typed})
    _agree(client, qid, needs=True, price=500.0)

    # Whoever signs is told whose cost it is; the person asking is not sent it.
    queue = client.get("/api/v1/approvals", headers=_hdr(client, MANAGER)).json()["requests"]
    assert queue[0]["title"] == "No purchase cost on record"
    assert queue[0]["subject"]["unit_cost"] == typed
    assert queue[0]["subject"]["cost_desk_only"] is (typed is not None)
    econ = _assess(client, MANAGER, qid, price=500.0)["economics"]
    assert econ["cost_desk_only"] is (typed is not None)
    mine = client.get("/api/v1/approvals", headers=_hdr(client, SALES)).json()["requests"][0]
    assert "subject" not in mine

    # A manager's signature is enough, and it is about this price.
    assert _decide(client, MANAGER, queue[0]["approval_request_id"]).status_code == 200
    assert _gate(client, qid)["can_submit"] is True
    assert _sent(client, qid).json()["ok"] is True


def test_a_manager_recording_the_cost_settles_it_without_a_signature(client):
    qid = _quote(client, _line(price=500.0, cost=None))
    assert _gate(client, qid)["can_submit"] is False
    client.post(f"/api/v1/quotes/{qid}/lines/L1/cost", headers=_hdr(client, MANAGER),
                json={"cost": 100})
    _agree(client, qid, needs=False, price=500.0)


def _type_cost(c, email, qid, cost, line_id="L1"):
    r = c.post(f"/api/v1/quotes/{qid}/lines/{line_id}/cost", headers=_hdr(c, email),
               json={"cost": cost})
    assert r.status_code == 200, r.text


def test_a_cost_typed_after_asking_has_to_be_asked_about(client):
    """The manager's request went on saying the cost was not known, the desk's
    screen went on saying "waiting", and signing it released nothing."""
    qid = _quote(client, _line(price=500.0, cost=None))
    rid = _ask(client, SALES, qid).json()["approval_request_id"]
    assert _gate(client, qid)["waiting_line_ids"] == ["L1"]
    assert _readiness(client, qid) == "AWAITING_APPROVAL"

    _type_cost(client, SALES, qid, 100)
    seen = _gate(client, qid)
    assert (seen["unsigned_line_ids"], seen["waiting_line_ids"]) == (["L1"], [])
    assert _readiness(client, qid) == "NEEDS_APPROVAL"

    # The same request, now about the line as it stands.
    assert _ask(client, SALES, qid).json()["approval_request_id"] == rid
    assert _gate(client, qid)["waiting_line_ids"] == ["L1"]
    subject = client.get(f"/api/v1/approvals/{rid}", headers=_hdr(client, MANAGER)
                         ).json()["subject"]
    assert (subject["unit_cost"], subject["cost_desk_only"]) == (100.0, True)
    assert _decide(client, MANAGER, rid).status_code == 200
    assert _gate(client, qid)["can_submit"] is True


def test_a_manager_recording_the_cost_takes_the_request_off_the_queue(client):
    qid = _quote(client, _line(price=500.0, cost=None))
    rid = _ask(client, SALES, qid).json()["approval_request_id"]
    _type_cost(client, MANAGER, qid, 100)
    assert _gate(client, qid)["can_submit"] is True
    row = client.get(f"/api/v1/approvals/{rid}", headers=_hdr(client, MANAGER)).json()
    assert row["status"] == "WITHDRAWN"

    # One that leaves the line below the floor settles nothing.
    qid = _quote(client, _line(price=105.0, cost=None))
    rid = _ask(client, SALES, qid).json()["approval_request_id"]
    _type_cost(client, MANAGER, qid, 100)
    row = client.get(f"/api/v1/approvals/{rid}", headers=_hdr(client, MANAGER)).json()
    assert row["status"] == "PENDING"


@pytest.mark.parametrize("signed", [False, True], ids=["asked", "signed"])
@pytest.mark.parametrize("asked_with", [None, 60, 140])
def test_typing_a_cost_does_not_find_the_one_on_record(client, asked_with, signed):
    """An approval lapses when the cost behind it rises, and the cost behind it is
    the higher of the desk's and the one on record. So typing upwards on a line
    somebody had asked about found the recorded cost to the paisa."""
    qid = _quote(client, _line(price=105.0))   # 100 on record
    if asked_with:
        _type_cost(client, SALES, qid, asked_with)
    rid = _ask(client, SALES, qid).json()["approval_request_id"]
    if signed:
        assert _decide(client, OWNER, rid, note="ok").status_code == 200
    seen = set()
    for typed in (1, 59, 61, 99, 99.99, 100, 100.01, 101, 139, 141, 500):
        _type_cost(client, SALES, qid, typed)
        g = _gate(client, qid, SALES)
        seen.add((g["can_submit"], g["blocked_reason"], tuple(g["unsigned_line_ids"]),
                  tuple(g["waiting_line_ids"]), _readiness(client, qid)))
    assert len(seen) == 1, seen

    # And what it was asked with is still what it was asked with.
    _type_cost(client, SALES, qid, asked_with)
    seen = _gate(client, qid, SALES)
    assert seen["can_submit"] is signed
    assert seen["waiting_line_ids"] == ([] if signed else ["L1"])


def test_the_desks_own_cost_does_not_find_the_margin_policy(client):
    """Typing a cost on an item with none on record and walking the price found
    ``cost/(1 - min_margin)`` for a cost the desk already knew — the margin, and
    with it the cost of everything the books do hold."""
    qid = _quote(client, _line(price=500.0, cost=None))
    client.post(f"/api/v1/quotes/{qid}/lines/L1/cost", headers=_hdr(client, SALES),
                json={"cost": 100})
    seen = set()
    for price in (1, 90, 99.99, 100, 113, 114, 117, 118, 131, 132, 500):
        a = _assess(client, SALES, qid, price=price)
        seen.add((a["requires_approval"], a["blocking"], a["worst_severity"],
                  tuple((e["code"], e["detail"]) for e in a["exceptions"])))
    assert len(seen) == 1, seen


def test_a_line_with_no_item_yet_is_not_asked_to_be_signed(client):
    """It has no cost on record because it has no item. The quote is held for
    that already, and a signature would lapse when one was chosen."""
    ln = _line(price=500.0, cost=None)
    ln.supplyCode, ln.rel, ln.outcome = None, "UNRESOLVED", "UNRESOLVED"
    qid = _quote(client, ln)
    assert _gate(client, qid)["unsigned_line_ids"] == []
    assert _readiness(client, qid) == "NEEDS_ATTENTION"
    r = _ask(client, SALES, qid)
    assert r.status_code == 409 and "Choose the item" in r.json()["detail"]
    assert _sent(client, qid).json()["ok"] is False


def test_goods_given_away_need_the_owner_even_with_no_cost_on_record(client):
    qid = _quote(client, _line(price=0.0, cost=None))
    _agree(client, qid, needs=True, price=0.0)
    rid = client.get("/api/v1/approvals", headers=_hdr(client, OWNER)
                     ).json()["requests"][0]["approval_request_id"]
    assert _decide(client, MANAGER, rid).status_code == 403
    assert _decide(client, OWNER, rid).status_code == 200
    assert _sent(client, qid).json()["ok"] is True


@pytest.mark.parametrize("raw", ["-5", "NaN", "Infinity", "1e400"])
def test_a_price_that_is_not_a_price_is_refused(client, raw):
    qid = _quote(client, _line(price=150.0))
    r = client.post(f"/api/v1/quotes/{qid}/lines/L1/price",
                    headers={**_hdr(client, SALES), "content-type": "application/json"},
                    content='{"price": %s}' % raw)
    assert r.status_code in (400, 422), r.text
    view = client.get(f"/api/v1/quotes/{qid}", headers=_hdr(client, SALES)).json()
    assert view["lines"][0]["quoted"] == 150.0


# ── the list asks once ───────────────────────────────────────────────────────
def test_the_list_asks_about_every_draft_in_one_pass(client):
    """Readiness runs per draft, and each asking on its own would read the item
    master and the bills once per quote on the screen."""
    from sqlalchemy import event

    _billed(client, "ITEM-1", "100")

    def reads(n):
        for _ in range(n):
            _quote(client, _line(price=105.0, cost=None))
        with client.Maker() as s:
            seen = []
            engine = s.get_bind()

            def _count(_c, _cur, statement, *_a):
                if "cost_records" in statement or "FROM products" in statement:
                    seen.append(statement)

            event.listen(engine, "before_cursor_execute", _count)
            try:
                rows = quote_workspace.list_drafts(s, ORG)
            finally:
                event.remove(engine, "before_cursor_execute", _count)
            assert all(r["readiness"] == "NEEDS_APPROVAL" for r in rows)
            return len(seen)

    few = reads(2)
    assert few and reads(6) == few


def test_nobody_is_told_a_foreign_quote_needs_approval(client):
    """An id in another tenant and an id that names nothing are one answer."""
    with client.Maker() as s:
        other = quote_workspace.create(s, "org_other", user_id=None, customer="X")
        other.lines.append(_line(price=99.0))
        quote_workspace.save(s, other, None)
        s.commit()
        foreign = other.id
    a, b = _gate(client, foreign), _gate(client, "no-such-quote")
    assert (a["can_submit"], a["blocked_reason"]) == (b["can_submit"], b["blocked_reason"])


def test_an_approval_still_open_is_not_withdrawn_by_trying_a_better_price(client):
    qid = _quote(client, _line(price=105.0))
    rid = _ask(client, SALES, qid).json()["approval_request_id"]
    r = client.post("/api/v1/quote-intelligence/snapshot", headers=_hdr(client, SALES),
                    json={"quote_id": qid, "customer": "Acme Engineering",
                          "lines": [{"line_id": "L1", "product": "ITEM-1", "qty": 10,
                                     "proposed_price": 180.0}]})
    assert r.status_code == 201, r.text
    with client.Maker() as s:
        assert s.get(models.ApprovalRequest, rid).status == "PENDING"
        assert approvals.get_policy(s, ORG).require_approval_for_quotes is True


# ── which lines, for a screen that marks them ────────────────────────────────
def test_the_window_names_the_lines_still_waiting_and_drops_them_once_signed(client):
    """The screen marked every line whose price *would* need signing, so one that
    had just been approved went on asking for the approval it already had."""
    qid = _quote(client, _line("L1", price=105.0),
                 _line("L2", price=104.0, code="ITEM-2"),
                 _line("L3", price=180.0, code="ITEM-3"))
    assert _gate(client, qid)["unsigned_line_ids"] == ["L1", "L2"]

    rid = _ask(client, SALES, qid, "L1").json()["approval_request_id"]
    assert _gate(client, qid)["unsigned_line_ids"] == ["L1", "L2"], "asked is not signed"
    assert _decide(client, MANAGER, rid).status_code == 200
    assert _gate(client, qid)["unsigned_line_ids"] == ["L2"]

    # And back again when the price that was signed is no longer the price.
    _edit(client, qid, quoted=101.0)
    assert _gate(client, qid)["unsigned_line_ids"] == ["L1", "L2"]


def test_the_window_names_nothing_where_the_owner_asks_for_no_approvals(client):
    qid = _quote(client, _line(price=105.0))
    with client.Maker() as s:
        approvals.get_policy(s, ORG).require_approval_for_quotes = False
        s.commit()
    seen = _gate(client, qid)
    assert seen["can_submit"] and seen["unsigned_line_ids"] == []


# ── settings that say what they do ───────────────────────────────────────────
def test_the_sales_discretion_setting_is_gone(client):
    """Nothing ever read it, so an owner narrowing it was told a control had
    tightened that had not moved. An organization that had saved one keeps
    working, on one version of its policy and not two."""
    s = client.Maker()
    try:
        s.merge(models.CommercialPolicy(
            organization_id=ORG,
            overrides={"sales_discretion_band": 0.5, "min_margin": 0.11}))
        s.commit()
        loaded = commercial_policy.load_for_org(s, ORG)
        assert loaded.min_margin == 0.11
        assert loaded.version == dataclasses.replace(
            CommercialThresholds.from_env(), min_margin=0.11).version
        # The next edit saves the policy that is then in force.
        saved = commercial_policy.save_for_org(s, ORG, {"margin_floor": 0.16}, "u")
        s.commit()
        assert saved.version == commercial_policy.load_for_org(s, ORG).version
        assert (saved.min_margin, saved.margin_floor) == (0.11, 0.16)
    finally:
        s.close()

    fields = client.get("/api/v1/admin/policy", headers=_hdr(client, OWNER))
    assert fields.status_code == 200, fields.text
    assert "discretion" not in fields.text
    r = client.patch("/api/v1/admin/margin-policy", headers=_hdr(client, OWNER),
                     json={"sales_discretion_band": 0.02})
    assert r.status_code == 400, "a setting that is not there is not a success"


# ── a discount is a discount ─────────────────────────────────────────────────
@pytest.mark.parametrize("percent", ["-10", "101", "NaN", "Infinity"])
def test_a_discount_that_is_not_one_is_refused(client, percent):
    qid = _quote(client, _line(price=150.0))
    r = client.post(f"/api/v1/quotes/{qid}/discount",
                    headers={**_hdr(client, SALES), "content-type": "application/json"},
                    content='{"lineIds": ["L1"], "percent": %s}' % percent)
    assert r.status_code in (400, 422), r.text
    view = client.get(f"/api/v1/quotes/{qid}", headers=_hdr(client, SALES)).json()
    assert view["lines"][0]["quoted"] == 150.0
