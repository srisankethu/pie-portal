"""The `/insight/daily` endpoint answers at all.

`test_daily.py` covers `daily.assemble` thoroughly — 22 tests over the bands,
the windows and the freshness headline. What nothing covered was the router
calling it, and that is where it broke: the `_envelope(currency=…)` →
`_envelope(th=…)` change was applied one level too deep and rewrote the inner
`assemble(…)` call too, which does not take a `th`. The landing screen answered
500 while the whole suite stayed green.

So this asserts the wiring rather than the arithmetic: the request reaches the
builder with arguments it accepts, and comes back as an envelope. It is
deliberately thin — `assemble` already has the unit tests, and duplicating them
through HTTP would be a second copy that drifts.
"""
from __future__ import annotations

import pytest
import dbsupport


@pytest.fixture()
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from app.db import get_session
    from app.routers import insight, platform_auth
    from app.seed import ensure_org_and_users

    engine = dbsupport.fresh_engine()
    Maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False,
                         future=True)
    s = Maker()
    ensure_org_and_users(s)
    s.commit()
    s.close()

    app = FastAPI()
    app.include_router(platform_auth.router)
    app.include_router(insight.router)

    def _session():
        db = Maker()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_session] = _session
    return TestClient(app)


def _head(client):
    from app.seed import SEED_PASSWORD

    r = client.post("/api/v1/auth/login",
                    json={"email": "s.menon@pie.example", "password": SEED_PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_the_morning_read_answers_on_an_empty_book(client):
    """A book with nothing synced is the state a fresh deployment is in, so it
    is the one the landing screen has to survive. Empty is a valid answer; 500
    is not."""
    r = client.get("/api/v1/insight/daily", headers=_head(client))
    assert r.status_code == 200, r.text
    body = r.json()
    # The envelope every insight response carries — and `thresholds_version` in
    # particular, which is the reason `_envelope` takes the thresholds object.
    assert body["currency"]
    assert body["thresholds_version"]
    assert "freshness" in body


def test_choosing_today_counts_document_dates_not_the_sync_that_just_ran(client):
    """The morning after a first sync, **Today** showed the entire book: every
    row the platform held had been "first seen" that day, so the ingest
    calendar answered a question nobody asked. A person choosing a day means
    invoices *dated* that day — the ingest reading is only right when no day
    was chosen, where "what the last sync brought in" is genuinely the
    question."""
    from datetime import date, timedelta

    from app.config import settings
    from app.db import get_session
    from app.domain import models

    today = date.today()
    old_day = today - timedelta(days=40)

    session_gen = client.app.dependency_overrides[get_session]()
    session = next(session_gen)
    try:
        # The whole book arrives in one sync "now": an old invoice and one
        # genuinely dated today. Both have created_at == now.
        # The org the fixture actually seeded, not a literal. This read
        # `"org_pie"` when the branch was written, and #95 renamed the
        # default organization to `org_pie` while the branch sat unmerged — so
        # the rows landed in an organization that no longer exists, the endpoint
        # correctly found nothing, and the test failed claiming the *feature*
        # was broken. Reading the setting keeps it true through the next rename.
        for n, d in (("INV-OLD", old_day), ("INV-TODAY", today)):
            session.add(models.InvoiceDoc(
                organization_id=settings.DEFAULT_ORG_ID, external_ref=n, number=n,
                date=d, total=1000, balance=1000, status="sent"))
        session.commit()
    finally:
        session_gen.close()

    def invoices(params: str) -> dict:
        r = client.get(f"/api/v1/insight/daily{params}", headers=_head(client))
        assert r.status_code == 200, r.text
        moved = next(b for b in r.json()["bands"] if b["key"] == "MOVED")
        return {"band": moved,
                "tile": next(t for t in moved["tiles"] if t["key"] == "invoices")}

    picked = invoices(f"?moved_from={today.isoformat()}&moved_to={today.isoformat()}")
    assert picked["tile"]["count"] == 1, (
        "Today means invoices dated today — not the whole book the sync "
        "happened to write today")
    assert picked["band"]["question"] == f"Documents dated {today.isoformat()}"

    # And the default view keeps the other calendar: with no day chosen the
    # band is "what the last sync brought in", where both rows belong.
    assert invoices("")["tile"]["count"] == 2

    # A chosen day that predates the book answers zero, not an error.
    lone = today - timedelta(days=400)
    assert invoices(f"?moved_from={lone.isoformat()}&moved_to={lone.isoformat()}"
                    )["tile"]["count"] == 0


def _three_companies(client, statuses: dict[str, str]) -> None:
    """Three companies pulled one after another, last night and this morning.

    Each run brings two new invoices. ``statuses`` is how this morning's ended.
    """
    from datetime import timedelta

    from app import clock
    from app.config import settings
    from app.db import get_session
    from app.domain import models

    org, now = settings.DEFAULT_ORG_ID, clock.now()
    session_gen = client.app.dependency_overrides[get_session]()
    session = next(session_gen)
    try:
        for i, name in enumerate(("SLS", "4U", "UPS")):
            session.add(models.ZohoConnection(
                connection_id=name, organization_id=org, zoho_organization_id=name,
                label=name, created_at=now - timedelta(days=30)))
            for night, hours in (("old", 26), ("new", 2)):
                began = now - timedelta(hours=hours) + timedelta(minutes=5 * i)
                ended = began + timedelta(minutes=4)
                session.add(models.SyncRun(
                    organization_id=org, connection_id=name, source="test",
                    status=statuses.get(name, "OK") if night == "new" else "OK",
                    started_at=began, finished_at=ended))
                for n in range(2):
                    session.add(models.InvoiceDoc(
                        organization_id=org, connection_id=name,
                        external_ref=f"{name}-{night}-{n}", number=f"{name}-{night}-{n}",
                        date=began.date(), total=1000, balance=0, status="paid",
                        created_at=began + timedelta(minutes=2)))
        session.commit()
    finally:
        session_gen.close()


def _daily(client, params: str = "") -> dict:
    r = client.get(f"/api/v1/insight/daily{params}", headers=_head(client))
    assert r.status_code == 200, r.text
    return r.json()


def test_what_moved_counts_every_company_and_not_the_one_that_finished_last(client):
    """Companies pulled as separate runs finish minutes apart. A window opened
    when the *second* had finished reported two invoices of six, all from UPS,
    under a headline about the most recent sync."""
    _three_companies(client, {})
    body = _daily(client)
    moved = next(b for b in body["bands"] if b["key"] == "MOVED")
    tile = next(t for t in moved["tiles"] if t["key"] == "invoices")
    assert tile["count"] == 6
    assert {r["company"]: r["value"] for r in tile["breakdown"]} == {
        "SLS": 2, "4U": 2, "UPS": 2}
    assert body["freshness"]["title"] == "Up to date"


def test_the_morning_read_names_the_company_whose_sync_failed(client):
    _three_companies(client, {"SLS": "FAILED"})
    fresh = _daily(client)["freshness"]
    assert fresh["behind"] == ["SLS"]
    assert "The last sync of SLS failed" in fresh["headline"]


def test_a_run_over_every_company_vouches_only_for_those_connected_when_it_ran(client):
    """A company added this afternoon was not in last night's sync-all."""
    from datetime import timedelta

    from app import clock
    from app.config import settings
    from app.db import get_session
    from app.domain import models

    session_gen = client.app.dependency_overrides[get_session]()
    session = next(session_gen)
    try:
        now = clock.now()
        for name, days in (("SLS", 30), ("NEW", 0)):
            session.add(models.ZohoConnection(
                connection_id=name, organization_id=settings.DEFAULT_ORG_ID,
                zoho_organization_id=name, label=name,
                created_at=now - timedelta(days=days)))
        session.add(models.SyncRun(
            organization_id=settings.DEFAULT_ORG_ID, source="test", status="OK",
            started_at=now - timedelta(hours=3), finished_at=now - timedelta(hours=2)))
        session.commit()
    finally:
        session_gen.close()
    fresh = _daily(client)["freshness"]
    assert fresh["behind"] == ["NEW"]
    assert "NEW has never been synced" in fresh["headline"]


def test_one_company_refusing_in_a_sync_of_all_leaves_the_others_current(client):
    """The run over every company carries one status for all of them. Read as
    each company's own, one refused sign-in put every company behind."""
    from datetime import timedelta

    from app import clock
    from app.config import settings
    from app.db import get_session
    from app.domain import models
    from app.ingestion.jobs import COMPANIES_NOTE

    session_gen = client.app.dependency_overrides[get_session]()
    session = next(session_gen)
    try:
        now = clock.now()
        for name in ("SLS", "4U", "UPS"):
            session.add(models.ZohoConnection(
                connection_id=name, organization_id=settings.DEFAULT_ORG_ID,
                zoho_organization_id=name, label=name,
                created_at=now - timedelta(days=30)))
        for hours, sls in ((26, "OK"), (2, "FAILED")):
            began = now - timedelta(hours=hours)
            session.add(models.SyncRun(
                organization_id=settings.DEFAULT_ORG_ID, source="test",
                status="OK" if sls == "OK" else "PARTIAL",
                started_at=began, finished_at=began + timedelta(minutes=5),
                notes={COMPANIES_NOTE: {
                    "SLS": {"status": sls, "error": None},
                    "4U": {"status": "OK", "error": None},
                    "UPS": {"status": "OK", "error": None}}}))
        session.commit()
    finally:
        session_gen.close()
    fresh = _daily(client)["freshness"]
    assert fresh["behind"] == ["SLS"]
    assert "The last sync of SLS failed" in fresh["headline"]
    assert "Every other company is current" in fresh["headline"]
