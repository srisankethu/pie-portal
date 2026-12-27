"""Two changes to one quote at the same moment, and what happens to each.

A request reads the quote, works, and writes the whole of it back. Every test
here opens that gap on purpose — one copy is read, another change lands, and the
first is saved — because the endpoints pass one at a time whatever they do. The
last two do it with real threads and connections, on a database file and on
Postgres when there is one (``scripts/verify.sh`` runs this file there).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import dbsupport
from app import quote_workspace
from app.db import Base, get_session
from app.quote_merge import EditConflict
from app.routers import platform_auth, quote
from app.seed import SEED_PASSWORD, ensure_org_and_users
from app.store import Line, store

ORG = "org_pie"
OWNER, SALES = "usr_owner", "usr_sales"


def _line(id_: str, code: str = "2001174", **over) -> Line:
    return Line(**{**dict(
        id=id_, raw=f"{code} x10", reqCode=code, reqDesc=code, reqQty=10, rel="EXACT",
        supplyCode=code, candidates=[], outcome="OK", semantics="EXACT", inBooks=True,
        listPrice=520.0, quoted=520.0, priceSource="LIST"), **over})


@pytest.fixture()
def Maker():
    maker = sessionmaker(bind=dbsupport.fresh_engine(), autoflush=False,
                         expire_on_commit=False, future=True)
    with maker() as s:
        ensure_org_and_users(s)
        s.commit()
    return maker


@pytest.fixture()
def quote_id(Maker):
    with Maker() as s:
        q = quote_workspace.create(s, ORG, user_id=SALES, customer="Pitti")
        q.lines = [_line("L1"), _line("L2"), _line("L3")]
        quote_workspace.save(s, q, SALES)
        s.commit()
        return q.id


@contextmanager
def _meanwhile(Maker, quote_id, user=SALES):
    """Another request, start to finish."""
    with Maker() as s:
        q = quote_workspace.load(s, ORG, quote_id, user_id=user)
        yield q
        quote_workspace.save(s, q, user)
        s.commit()


def _now(Maker, quote_id):
    with Maker() as s:
        return quote_workspace.load(s, ORG, quote_id, user_id=SALES)


def _by_id(q):
    return {ln.id: ln for ln in q.lines}


def test_two_prices_on_two_lines_are_both_kept(Maker, quote_id):
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            store.set_price(_by_id(theirs)["L2"], 5000)
        store.set_price(_by_id(mine)["L1"], 700)
        quote_workspace.save(s, mine, SALES)
        s.commit()
        # The answer goes to the screen, so it has to hold both as well.
        assert [ln.quoted for ln in mine.lines] == [700, 5000, 520]
    kept = _by_id(_now(Maker, quote_id))
    assert (kept["L1"].quoted, kept["L2"].quoted) == (700, 5000)
    assert kept["L2"].priceSource == "USER"


def test_different_facts_about_one_line_are_both_kept(Maker, quote_id):
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            _by_id(theirs)["L1"].reqQty = 25
        store.set_price(_by_id(mine)["L1"], 700)
        quote_workspace.save(s, mine, SALES)
        s.commit()
    line = _by_id(_now(Maker, quote_id))["L1"]
    assert (line.reqQty, line.quoted) == (25, 700)


def test_two_prices_on_one_line_refuse_the_second_by_name(Maker, quote_id):
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            store.set_price(_by_id(theirs)["L2"], 5000)
        store.set_price(_by_id(mine)["L2"], 700)
        with pytest.raises(EditConflict, match="^Line 2$"):
            quote_workspace.save(s, mine, SALES)
        s.rollback()
    assert _by_id(_now(Maker, quote_id))["L2"].quoted == 5000


@pytest.mark.parametrize("product_first", (True, False))
def test_a_price_does_not_follow_a_line_to_another_product(Maker, quote_id, product_first):
    """Typed against one product and landing on another — whichever is second is
    told. The two touch different fields, so nothing but the rule catches it."""
    def move(q):
        _by_id(q)["L1"].supplyCode = "9999999"

    def cost(q):
        _by_id(q)["L1"].customCost = 410.0

    first, second = (move, cost) if product_first else (cost, move)
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            first(theirs)
        second(mine)
        with pytest.raises(EditConflict, match="Line 1"):
            quote_workspace.save(s, mine, SALES)


def test_lines_added_and_removed_at_once_all_come_out_right(Maker, quote_id):
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            theirs.lines = [ln for ln in theirs.lines if ln.id != "L2"] + [_line("L4")]
        mine.lines = [ln for ln in mine.lines if ln.id != "L1"] + [_line("L5")]
        quote_workspace.save(s, mine, SALES)
        s.commit()
    assert [ln.id for ln in _now(Maker, quote_id).lines] == ["L3", "L4", "L5"]


@pytest.mark.parametrize("removed_first", (True, False))
def test_removing_a_line_somebody_is_pricing_is_never_silent(Maker, quote_id, removed_first):
    def remove(q):
        q.lines = [ln for ln in q.lines if ln.id != "L3"]

    def price(q):
        store.set_price(_by_id(q)["L3"], 700)

    first, second = (remove, price) if removed_first else (price, remove)
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            first(theirs)
        second(mine)
        with pytest.raises(EditConflict, match="Line 3"):
            quote_workspace.save(s, mine, SALES)


def test_lines_read_for_one_customer_do_not_join_anothers_quote(Maker, quote_id):
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            theirs.customer = "Beta Works"
        mine.lines.append(_line("L4"))
        with pytest.raises(EditConflict, match="customer"):
            quote_workspace.save(s, mine, SALES)
    # A price is about the line, not the customer, and is kept.
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            theirs.customer = "Gamma Works"
        store.set_price(_by_id(mine)["L1"], 700)
        quote_workspace.save(s, mine, SALES)
        s.commit()
    now = _now(Maker, quote_id)
    assert now.customer == "Gamma Works" and _by_id(now)["L1"].quoted == 700


def test_details_merge_one_at_a_time(Maker, quote_id):
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            theirs.fields = {"po_ref": "PO-7"}
        mine.fields = {"validity": "30 days"}
        quote_workspace.save(s, mine, SALES)
        s.commit()
    assert _now(Maker, quote_id).fields == {"po_ref": "PO-7", "validity": "30 days"}
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, quote_id)
        with _meanwhile(Maker, quote_id) as theirs:
            theirs.fields = {**theirs.fields, "po_ref": "PO-8"}
        mine.fields = {**mine.fields, "po_ref": "PO-9"}
        with pytest.raises(EditConflict, match="details"):
            quote_workspace.save(s, mine, SALES)


def test_an_edit_to_a_form_being_saved_lands_on_the_quote(Maker):
    """A price typed and Save quote pressed on top of it: the form is gone by the
    time the price is written, and the quote it became is where it belongs."""
    with Maker() as s:
        form = quote_workspace.create_form(s, ORG, user_id=SALES, customer="Pitti")
        form.lines = [_line("L1"), _line("L2")]
        quote_workspace.save(s, form, SALES)
        s.commit()
    with Maker() as s:
        mine = quote_workspace.load(s, ORG, form.id, user_id=SALES)
        with Maker() as other:
            saved = quote_workspace.save_form(other, ORG, form.id, user_id=SALES)
            other.commit()
        store.set_price(_by_id(mine)["L2"], 5000)
        quote_workspace.save(s, mine, SALES)
        s.commit()
        assert (mine.id, mine.number, mine.saved) == (saved.id, saved.number, True)
    assert [ln.quoted for ln in _now(Maker, saved.id).lines] == [520, 5000]


# ── the same, with real connections ──────────────────────────────────────────
@pytest.fixture()
def desk(tmp_path):
    """The quote endpoints over a database several connections can use at once.

    The in-memory database the rest of the suite uses is one shared connection,
    on which nothing is ever concurrent."""
    if dbsupport.TEST_SERVER_URL:
        engine = dbsupport.fresh_engine()
    else:
        engine = create_engine(f"sqlite:///{tmp_path}/desk.db", future=True,
                               connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _as_the_app_opens_it(connection, _record):
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA busy_timeout=30000")

        Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    with maker() as s:
        ensure_org_and_users(s)
        q = quote_workspace.create(s, ORG, user_id=SALES, customer="Pitti")
        q.lines = [_line(f"L{n}") for n in range(12)]
        quote_workspace.save(s, q, SALES)
        s.commit()

    api = FastAPI()
    api.include_router(platform_auth.router)
    api.include_router(quote.router)

    def _session():
        s = maker()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    api.dependency_overrides[get_session] = _session
    client = TestClient(api)
    token = client.post("/api/v1/auth/login", json={
        "email": "r.nair@pie.example", "password": SEED_PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    client.url = f"/api/v1/quotes/{q.id}"
    yield client
    if not dbsupport.TEST_SERVER_URL:
        engine.dispose()


def test_a_dozen_prices_at_once_are_a_dozen_prices(desk):
    def price(n):
        return desk.post(f"{desk.url}/lines/L{n}/price", json={"price": 1000 + n}).status_code

    with ThreadPoolExecutor(6) as pool:
        assert list(pool.map(price, range(12))) == [200] * 12
    assert [ln["quoted"] for ln in desk.get(desk.url).json()["lines"]] == [
        1000 + n for n in range(12)]


def test_one_line_priced_twice_at_once_keeps_exactly_one_and_says_so(desk):
    """Whichever loses is told, unless it simply came after — in which case it is
    a later price like any other. What may not happen is two yeses and one price
    that nobody was told had gone."""
    def price(value):
        r = desk.post(f"{desk.url}/lines/L0/price", json={"price": value})
        return value, r.status_code, r.json()

    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(price, range(900, 912)))
    accepted = {value for value, code, _ in answers if code == 200}
    refused = [body["detail"] for _, code, body in answers if code != 200]
    assert {code for _, code, _ in answers} <= {200, 409}
    assert desk.get(desk.url).json()["lines"][0]["quoted"] in accepted
    assert all(d.startswith("Line 1 was changed at the same moment") for d in refused)
