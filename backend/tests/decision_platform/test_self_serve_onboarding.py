"""Self-serve sign-up, and the checklist that says what is left.

Four claims get pinned, and three of them are about refusing rather than about
creating — which is the right ratio for the only unauthenticated write in this
application.

**Sign-up is on unless a deployment turns it off**, and when it is off the
endpoint is not a door somebody lacks a key to: it is absent.

That default is itself pinned below, because the wrong one is silent. While it
was ``0``, every deployment that did not set the variable answered
``enabled: false``; the landing page believed it, fell back to a sign-in card,
and shipped a public marketing site whose largest button offered a door that
did not exist — no error, no failing test, nothing broken. A default whose
wrong value produces working software that does the wrong thing is a default
that needs a test of its own.

**A stranger who signs up lands on the free plan**, whatever ``DEFAULT_PLAN``
says. That setting defaults to *platform* so an existing single-tenant install
keeps every feature it has, so a sign-up that inherited it would hand the top
tier to anyone who can reach the form. This is the test that would catch it.

**A password the account holder chose is not a password they must change.**
The forced-change gate is unconditional in `authz.current_principal`, so getting
this wrong does not produce a cosmetic nag — it produces an account whose fresh
token 403s on every request but one, thirty seconds after signing up. The test
therefore uses the token rather than reading the flag.

**The checklist is derived, and absence of evidence is not a pass.** A pull that
finished having read nothing is the case that matters: it is the one that looks
like success from every angle except the only one that counts.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import clock, entitlements, memberships, onboarding
import dbsupport
from app.config import settings
from app.db import get_session
from app.domain import models
from app.domain.enums import PlanTier, Role
from app.passwords import verify_password

GOOD = {"company": "Acme Distributors", "name": "A. Owner",
        "email": "owner@acme.in", "password": "a-long-enough-password"}


@pytest.fixture()
def on(monkeypatch):
    """Sign-up offered, and the rate limit out of the way of the other tests."""
    monkeypatch.setattr(settings, "SELF_SERVE_SIGNUP", True)
    monkeypatch.setattr(settings, "SIGNUP_RATE_LIMIT_PER_HOUR", 0)
    return True


@pytest.fixture()
def client(monkeypatch):
    """The sign-up and onboarding routes over HTTP, on an isolated database.

    `admin` is mounted too, because one test needs a route that is *not* the
    password change to prove a fresh token actually works — reading the flag
    would only prove the flag.
    """
    from app import ratelimit
    from app.routers import admin, onboarding as onboarding_router, platform_auth

    # Each client gets its own limiter state; the counter is process-wide by
    # design (see the router), so a test that fills it would otherwise leak into
    # whichever test ran next. Cleared through the limiter's own `reset` rather
    # than by rebinding a private dict on the router: the counters moved to
    # `app/ratelimit.py` when a second door needed them, and a test reaching
    # into the storage is a test that breaks on that move rather than on a
    # behaviour change.
    ratelimit.reset("signup")
    ratelimit.reset("demo")

    eng = dbsupport.fresh_engine()
    maker = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False,
                         future=True)

    app = FastAPI()
    app.include_router(onboarding_router.router)
    app.include_router(platform_auth.router)
    app.include_router(admin.router)

    def _override():
        sess = maker()
        try:
            yield sess
            sess.commit()
        finally:
            sess.close()

    app.dependency_overrides[get_session] = _override
    c = TestClient(app)
    c.maker = maker          # for the tests that assert on rows
    return c


# ── the door is only there when the deployment opens it ──────────────────────
def _settings_with(env: dict[str, str | None]) -> object:
    """`config.Settings` as a deployment with this environment would get it.

    `Settings` is a plain class whose attributes are `os.environ.get(...)` calls
    evaluated once, when `app.config` is first imported. So neither
    `Settings()` nor `settings` re-reads the environment, and a test that
    changed `os.environ` and constructed one would assert on the environment
    the *test process* started with while looking like it had set something.

    Loading the file again under a throwaway name is what actually re-runs
    those calls. It is safe to do because `config.py` has no module-level side
    effects — it reads environment variables and builds `Path` objects, touches
    no file, opens no connection — and the copy is discarded here rather than
    installed in `sys.modules`, so the live `app.config.settings` every other
    module holds is untouched.
    """
    import importlib.util
    import os

    from app import config as live

    before = {k: os.environ.get(k) for k in env}
    try:
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        spec = importlib.util.spec_from_file_location("_config_probe", live.__file__)
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        return probe.Settings()
    finally:
        for k, v in before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_a_deployment_that_configures_nothing_offers_signup():
    """The shipped default, read the way a deployment that set nothing gets it.

    Pinned because the wrong value here is *silent*. At `0` the API answered
    `enabled: false`, the landing page believed it and correctly hid its own
    sign-up door, and the result was a public marketing site whose largest
    button led to a sign-in form for accounts nobody could create — with every
    other test in this file green, because every one of them turns the flag on
    first. Nothing in the suite could see the state the site was actually in.
    """
    assert _settings_with({"SELF_SERVE_SIGNUP": None}).SELF_SERVE_SIGNUP is True


def test_a_deployment_can_still_turn_signup_off():
    """The opt-out is the whole basis on which that default was allowed to
    flip: an install that does not want strangers creating their own tenants
    says so and gets the previous behaviour exactly."""
    assert _settings_with({"SELF_SERVE_SIGNUP": "0"}).SELF_SERVE_SIGNUP is False


def test_signup_is_absent_unless_the_deployment_offers_it(client, monkeypatch):
    monkeypatch.setattr(settings, "SELF_SERVE_SIGNUP", False)

    assert client.get("/api/v1/signup").json()["enabled"] is False
    r = client.post("/api/v1/signup", json=GOOD)
    assert r.status_code == 404
    with client.maker() as s:
        assert s.scalars(select(models.User)).all() == []


def test_the_offer_says_what_a_signup_gets(client, on):
    body = client.get("/api/v1/signup").json()
    assert body["enabled"] is True
    assert body["plan"] == "free"
    assert body["trial_days"] == settings.INTELLIGENCE_TRIAL_DAYS


def test_the_offer_carries_the_plan_ladder(client, on):
    """So the form can ask which plan a business wants without holding its own
    copy of what the plans are — the copy goes stale the first time a feature
    moves between tiers."""
    plans = client.get("/api/v1/signup").json()["plans"]
    assert [p["plan"] for p in plans] == [p.value for p in PlanTier]
    assert all(p["label"] and p["summary"] for p in plans)
    # No prices. They are marketing copy and live on the landing page only;
    # a second copy of a price is worse than a second copy of a feature list.
    assert not any("₹" in p["summary"] for p in plans)


# ── the plan question, which is a question and not a purchase ────────────────
def test_asking_for_the_top_plan_still_creates_a_free_account(client, on):
    """The whole safety property of putting a plan picker on an unauthenticated
    form. `entitlements` is explicit that plans are set by the operator and
    never by a tenant, so the form must record the answer and grant nothing —
    a sign-up that honoured this field would be the plan-setting API that
    deliberately does not exist."""
    org_id = client.post(
        "/api/v1/signup",
        json={**GOOD, "plan": "platform"}).json()["organization_id"]

    with client.maker() as s:
        org = s.get(models.Organization, org_id)
        assert org.plan == PlanTier.FREE.value
        assert org.requested_plan == PlanTier.PLATFORM.value
        # And the resolution path has not heard of the request: the licence is
        # free whatever the form said. What the tenant *can* use is its trial,
        # which is a different question — and the trial does not carry the top
        # tier either, which is what this test is really about. Asserting on the
        # licence rather than on the effective plan keeps that the subject now
        # that a new organization is entitled to something on the day it signs
        # up.
        assert entitlements.resolve(s, org_id).licensed is PlanTier.FREE
        assert entitlements.can_use(s, org_id, "multi_company") is False
        assert entitlements.licensed_plan(org) is PlanTier.FREE


def test_a_request_is_findable_by_the_operator_who_can_act_on_it(client, on):
    """Recorded so somebody can answer "who asked for Commercial Intelligence".
    A form that discards its own answer is worse than one that never asked."""
    org_id = client.post(
        "/api/v1/signup",
        json={**GOOD, "plan": "intelligence"}).json()["organization_id"]

    with client.maker() as s:
        org = s.get(models.Organization, org_id)
        assert entitlements.wants_more(org) is PlanTier.INTELLIGENCE
        # Once granted, the request stops being reported: a standing "you asked
        # for this" on a plan you already have reads as a request ignored.
        entitlements.set_plan(s, org_id, PlanTier.INTELLIGENCE)
        assert entitlements.wants_more(s.get(models.Organization, org_id)) is None


def test_not_choosing_a_plan_records_nothing(client, on):
    org_id = client.post("/api/v1/signup", json=GOOD).json()["organization_id"]
    with client.maker() as s:
        org = s.get(models.Organization, org_id)
        assert org.requested_plan is None
        assert entitlements.wants_more(org) is None


def test_a_plan_the_server_does_not_know_is_refused_before_anything_is_written(
        client, on):
    """Unlike `entitlements.parse_plan`, which reads config and degrades to free.
    This reads a form: an unrecognised value means the client and the server
    disagree about what the plans are, and recording the wrong answer to the one
    question this endpoint asks is worse than saying so."""
    r = client.post("/api/v1/signup", json={**GOOD, "plan": "enterprise"})
    assert r.status_code == 400, r.text
    assert "not one of the plans" in r.json()["detail"]
    with client.maker() as s:
        assert s.scalars(select(models.Organization)).all() == []
        assert s.scalars(select(models.User)).all() == []


# ── what a sign-up creates ───────────────────────────────────────────────────
def test_signup_creates_a_tenant_and_signs_its_owner_in(client, on):
    r = client.post("/api/v1/signup", json=GOOD)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["role"] == Role.OWNER.value
    assert body["organization_id"] == "org_acme_distributors"
    assert body["email"] == "owner@acme.in"
    assert body["token"]

    with client.maker() as s:
        org = s.get(models.Organization, body["organization_id"])
        assert org is not None and org.name == "Acme Distributors"
        user = s.scalar(select(models.User).where(
            models.User.email == "owner@acme.in"))
        assert user.role == Role.OWNER.value and user.active
        # Stored as a hash, and it is the password they chose.
        assert user.password_hash != GOOD["password"]
        assert verify_password(GOOD["password"], user.password_hash)


def test_the_owner_can_sign_in_again_with_the_password_they_chose(client, on):
    client.post("/api/v1/signup", json=GOOD)
    r = client.post("/api/v1/auth/login",
                    json={"email": GOOD["email"], "password": GOOD["password"]})
    assert r.status_code == 200
    assert r.json()["organization_id"] == "org_acme_distributors"


def test_a_chosen_password_does_not_force_a_change(client, on):
    """Not read off the flag — spent on a route the gate would refuse.

    `current_principal` 403s every path but the password change while the flag
    is set, so a wrong answer here is an account that cannot use the product it
    just signed up for.
    """
    token = client.post("/api/v1/signup", json=GOOD).json()["token"]
    r = client.get("/api/v1/admin/users",
                   headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    assert [u["email"] for u in r.json()["users"]] == ["owner@acme.in"]


def test_a_signup_opens_on_the_time_zone_it_named(client, on):
    """Most ERPs report none, so without this an American company's days are cut
    on Indian time from its first order."""
    body = client.post("/api/v1/signup", json={
        **GOOD, "currency": "USD", "timezone": "America/Chicago"}).json()
    assert body["timezone"] == "America/Chicago"
    with client.maker() as s:
        org = s.get(models.Organization, body["organization_id"])
        assert org.timezone == "America/Chicago"


def test_a_signup_naming_no_zone_is_unchanged_and_an_unknown_one_is_refused(
        client, on):
    r = client.post("/api/v1/signup", json={**GOOD, "timezone": "Mars/Olympus"})
    assert r.status_code == 400 and "Mars/Olympus" in r.json()["detail"]
    with client.maker() as s:
        assert s.scalars(select(models.Organization)).all() == []

    body = client.post("/api/v1/signup", json=GOOD).json()
    assert body["timezone"] == clock.DEFAULT_ZONE
    with client.maker() as s:
        assert s.get(models.Organization, body["organization_id"]).timezone is None


def test_a_signup_lands_on_free_whatever_the_deployment_default_is(client, on,
                                                                   monkeypatch):
    """The one that matters. DEFAULT_PLAN is *platform* out of the box."""
    monkeypatch.setattr(settings, "DEFAULT_PLAN", "platform")
    org_id = client.post("/api/v1/signup", json=GOOD).json()["organization_id"]

    with client.maker() as s:
        org = s.get(models.Organization, org_id)
        # Stamped on the row, not left NULL to inherit the default.
        assert org.plan == PlanTier.FREE.value
        # The *licence* is free, whatever DEFAULT_PLAN says. What the tenant can
        # use right now is the trial, which is a different question — and the
        # one that matters here is that the trial does not carry the top tier
        # either: a sign-up must not reach multi-company by any route.
        assert entitlements.resolve(s, org_id).licensed is PlanTier.FREE
        assert entitlements.can_use(s, org_id, "multi_company") is False


def test_a_signup_starts_the_organizations_trial(client, on):
    """It used to buy nothing until a Zoho company was connected, because the
    free month was keyed to the books. That kept a second address from being a
    second free month, and it also meant a new customer had nothing during the
    days they were most deciding whether to buy.

    The trial now starts with the organization. What stops the farming move is
    the books claim — asserted in ``test_entitlements.py``, where it lives.
    """
    org_id = client.post("/api/v1/signup", json=GOOD).json()["organization_id"]
    with client.maker() as s:
        ent = entitlements.resolve(s, org_id)
        assert ent.status.value == "TRIALING"
        assert ent.effective is PlanTier.INTELLIGENCE
        assert ent.trial_ends_at is not None


# ── refusals ─────────────────────────────────────────────────────────────────
def test_a_second_signup_with_the_same_address_is_refused(client, on):
    assert client.post("/api/v1/signup", json=GOOD).status_code == 201
    r = client.post("/api/v1/signup",
                    json={**GOOD, "company": "Somebody Else"})
    assert r.status_code == 400
    assert "already exists" in r.json()["detail"]
    with client.maker() as s:
        assert len(s.scalars(select(models.Organization)).all()) == 1


@pytest.mark.parametrize("field,value,expected", [
    ("password", "short", "at least"),
    ("email", "not-an-email", "email address"),
    ("company", "   ", "company name is required"),
    ("name", "   ", "Your name is required"),
])
def test_bad_details_are_refused_with_a_sentence(client, on, field, value,
                                                 expected):
    r = client.post("/api/v1/signup", json={**GOOD, field: value})
    assert r.status_code == 400, r.text
    assert expected in r.json()["detail"]
    with client.maker() as s:
        assert s.scalars(select(models.Organization)).all() == []


def test_the_rate_limit_stops_a_loop(client, monkeypatch):
    monkeypatch.setattr(settings, "SELF_SERVE_SIGNUP", True)
    monkeypatch.setattr(settings, "SIGNUP_RATE_LIMIT_PER_HOUR", 2)

    for n in range(2):
        r = client.post("/api/v1/signup",
                        json={**GOOD, "email": f"o{n}@acme.in",
                              "company": f"Acme {n}"})
        assert r.status_code == 201, r.text
    blocked = client.post("/api/v1/signup",
                          json={**GOOD, "email": "o3@acme.in", "company": "Acme 3"})
    assert blocked.status_code == 429


# ── the checklist is derived, never a stored flag ────────────────────────────
@pytest.fixture()
def org(session):
    session.add(models.Organization(organization_id="org_c", name="C"))
    owner = models.User(organization_id="org_c", email="o@c.in", name="O",
                        role=Role.OWNER.value, active=True, password_hash="x")
    session.add(owner)
    session.flush()
    # As `seed.provision_organization` does: the founding membership, without
    # which this organization has an owner row and no owner.
    memberships.add_member(session, organization_id="org_c",
                           user_id=owner.user_id, role=Role.OWNER)
    return "org_c"


def _steps(session, org) -> dict:
    return {s["key"]: s for s in onboarding.checklist(session, org)["steps"]}


def _connection(session, org, **kw):
    row = models.ZohoConnection(organization_id=org, zoho_organization_id="z1",
                                label="Books", enabled=True, **kw)
    session.add(row)
    session.flush()
    return row


def _run(session, org, **kw):
    row = models.SyncRun(organization_id=org, source="fixture",
                         started_at=clock.now(), **kw)
    session.add(row)
    session.flush()
    return row


def test_a_fresh_organization_has_done_nothing(session, org):
    view = onboarding.checklist(session, org)
    assert view["complete"] is False
    assert view["remaining"] == 4
    assert view["remaining_required"] == 2
    assert [s["key"] for s in view["steps"]] == ["connect", "history", "policy",
                                                 "team"]
    assert all(s["detail"] for s in view["steps"])   # never "not done" bare


def test_connecting_completes_the_step_but_says_it_is_unchecked(session, org):
    _connection(session, org)
    step = _steps(session, org)["connect"]
    assert step["done"] is True
    assert "not been checked" in step["detail"]


def test_a_failing_check_reports_zohos_own_reason(session, org):
    _connection(session, org, last_checked_at=clock.now(), last_check_ok=False,
                last_check_detail="Refresh token was revoked.")
    assert _steps(session, org)["connect"]["detail"] == "Refresh token was revoked."


def test_a_disabled_connection_is_not_a_connection(session, org):
    row = _connection(session, org)
    row.enabled = False
    session.flush()
    step = _steps(session, org)["connect"]
    assert step["done"] is False
    assert "switched off" in step["detail"]


def test_a_pull_that_read_nothing_is_not_a_pull(session, org):
    """Absence of evidence is not a pass. The run says OK and wrote no rows —
    a granted-but-scopeless connection looks exactly like this."""
    _run(session, org, status="OK", sales_txns=0, cost_records=0)
    step = _steps(session, org)["history"]
    assert step["done"] is False
    assert "without reading any documents" in step["detail"]


def test_a_running_pull_is_not_a_finished_one(session, org):
    _run(session, org, status="RUNNING")
    assert _steps(session, org)["history"]["done"] is False


def test_a_running_pull_says_where_it_has_got_to(session, org):
    """The one question a new owner has during the longest wait in the product.

    ``SyncRun`` carries the answer and ``execute_sync`` commits it at every
    phase boundary so it can be read from outside the transaction. This step
    reported "will fill in when it lands" regardless, which is true of a pull
    that is moving and of one that has been wedged for an hour.
    """
    _run(session, org, status="RUNNING", phase="Read invoices — Books",
         windows_total=18, windows_done=4)
    step = _steps(session, org)["history"]
    assert step["done"] is False
    assert "Read invoices — Books" in step["detail"]
    assert "4 of 18 windows read" in step["detail"]


def test_a_running_pull_past_its_last_window_does_not_overcount(session, org):
    """A long run spends its tail in the detect and recompute phases, with every
    window already read. The count must not read "19 of 18" there."""
    _run(session, org, status="RUNNING", phase="Detecting signals",
         windows_total=18, windows_done=18)
    detail = _steps(session, org)["history"]["detail"]
    assert "18 of 18 windows read" in detail
    assert "19" not in detail


def test_a_pull_with_nothing_recorded_yet_does_not_invent_progress(session, org):
    """``windows_total`` is 0 until the pull has worked out its slices and
    ``phase`` is NULL before the first boundary. Absence says less; it does not
    render "0 of 0"."""
    _run(session, org, status="RUNNING")
    detail = _steps(session, org)["history"]["detail"]
    assert "of 0" not in detail
    assert detail == "A pull is running. This screen will fill in when it lands."


def test_a_queued_pull_says_it_is_queued(session, org):
    _run(session, org, status="QUEUED")
    step = _steps(session, org)["history"]
    assert step["done"] is False
    assert "queued" in step["detail"]


def test_the_first_pull_states_the_window_the_platform_actually_reads(session, org):
    """The figure is stated to a person in prose and computed from a constant.
    Two copies means the sentence goes stale the day the constant moves, and the
    sentence is the one nobody greps for."""
    from app.ingestion.connections import DEFAULT_HISTORY_MONTHS

    detail = _steps(session, org)["history"]["detail"]
    assert f"{DEFAULT_HISTORY_MONTHS} months" in detail


def test_a_partial_pull_that_landed_rows_counts(session, org):
    _run(session, org, status="PARTIAL", sales_txns=120, cost_records=30)
    step = _steps(session, org)["history"]
    assert step["done"] is True
    assert "150" in step["detail"]


def test_a_failed_pull_carries_its_error(session, org):
    _run(session, org, status="FAILED", error="Zoho returned 401.")
    step = _steps(session, org)["history"]
    assert step["done"] is False and step["detail"] == "Zoho returned 401."


def test_the_optional_steps_do_not_hold_completion_back(session, org):
    """Connected and pulled is a working platform. Floors and a team are worth
    doing and must not make the panel permanent."""
    _connection(session, org, last_checked_at=clock.now(), last_check_ok=True)
    _run(session, org, status="OK", sales_txns=10, cost_records=5)

    view = onboarding.checklist(session, org)
    assert view["complete"] is True
    assert view["remaining"] == 2            # policy and team still undone
    assert view["remaining_required"] == 0


def test_policy_and_team_complete_on_real_evidence(session, org):
    session.add(models.CommercialPolicy(organization_id=org,
                                        overrides={"min_margin": 0.18}))
    colleague = models.User(organization_id=org, email="s@c.in", name="S",
                            role=Role.SALESPERSON.value, active=True,
                            password_hash="x")
    session.add(colleague)
    session.flush()
    # The team step counts members of this organization, not user rows carrying
    # its id — two different facts since memberships landed, and the membership
    # is the one that means somebody can actually sign in and quote.
    memberships.add_member(session, organization_id=org,
                           user_id=colleague.user_id, role=Role.SALESPERSON)
    steps = _steps(session, org)
    assert steps["policy"]["done"] is True
    assert steps["team"]["done"] is True


def test_the_checklist_is_scoped_to_one_organization(session, org):
    """Another tenant's connection must not tick this tenant's box."""
    session.add(models.Organization(organization_id="org_other", name="Other"))
    session.flush()
    _connection(session, "org_other")
    assert _steps(session, org)["connect"]["done"] is False
