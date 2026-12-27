"""The quote workspace: every draft the desk is working on, durably, shared.

Where a quote *lives*. ``store.py`` holds the working object and the
mutations the desk performs on it; this module is the row underneath —
``quote_drafts`` — and the four things a workspace needs that the working
object cannot answer on its own:

* **a number that means something.** ``QB-0042``: per organization, from 1,
  minted from a sequence the row carries and made unique by constraint. The
  builder used to stamp ``QB-`` plus the clock modulo 100000, which read as a
  number, repeated about once a day, and ordered nothing.
* **more than one draft, from more than one browser.** A quote used to be a
  process-wide dict entry with a copy in the browser that opened it. Now a
  draft started on one desk is on every desk's list, and a restart forgets
  nothing.
* **no customer, until somebody chooses.** ``customer_id`` is nullable and
  ``customer_name`` defaults to empty. The builder opened every quote against
  one literal name for a long time, and an empty customer was unrepresentable
  — so the screen's default became whatever it was last told.
* **what each draft is waiting on**, for the list: empty, needs attention,
  no customer yet, needs approval, awaiting approval, ready to send, sent.
  Derived here from the same functions the send enforces, so the list and
  the button never disagree.

Session-passing, like the rest of the codebase. It imports ``store`` (the
dataclasses), ``approvals`` (the gate) and ``commercial.quote_service`` (the
sent-document row) and nothing from ``ai/``; the number is arithmetic over a
column and the readiness is a predicate over rows, which is all §1 asks.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Iterable, Optional

from sqlalchemy import func, inspect, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import approvals, clock, enquiry, memberships, quote_fields, quote_merge
from .commercial import quote_service
from .commercial.config import CommercialThresholds
from .commercial.policy import load_for_org
from .company import sales_tax_for
from .config import settings
from .domain import models
from .domain.enums import (ApprovalKind, ApprovalStatus, QuoteDocumentWriteState,
                           QuoteOutcomeStatus, Role)
from .domain.origin import Companies
from .ingestion import connections as conn
from .store import Line, Quote, store

log = logging.getLogger("pie_portal.quote_workspace")

#: The prefix every platform quote number carries. Kept from the builder's
#: original numbering so a saved link or a note that says "QB-…" still reads
#: as one of ours; only the part after the dash changed meaning.
NUMBER_PREFIX = "QB"

#: How long a blank, untouched form is left alone before the next New Quote
#: from the same person sweeps it up. Generous on purpose: the row costs
#: almost nothing and the failure mode on the other side is somebody's open
#: tab losing the id it holds.
_STALE_EMPTY_FORM_HOURS = 24

#: How many times to re-mint a number when another desk took it first. Two
#: desks starting a quote inside one transaction window is the only way to
#: lose the unique constraint, and once is enough to prove the retry works.
_MINT_ATTEMPTS = 5


def format_number(sequence: int) -> str:
    """``QB-0042``. Four digits because a desk reads them aloud; a fifth
    appears on its own the day the organization has quoted ten thousand times."""
    return f"{NUMBER_PREFIX}-{sequence:04d}"


# ── create ───────────────────────────────────────────────────────────────────
def _pointer(connection_id: Optional[str], ref: Optional[str]) -> Optional[dict[str, str]]:
    """The ``revisionOf`` a row's two columns amount to — both or neither."""
    if not ref or not connection_id:
        return None
    return {"connection_id": connection_id, "ref": ref}


def create(session: Session, org: str, *, user_id: Optional[str],
           customer: str = "", customer_id: Optional[str] = None,
           connection_id: Optional[str] = None) -> Quote:
    """Start a draft: mint its number, write the row, hand back the object.

    The number is ``max(sequence) + 1`` for this organization — archived
    drafts included, which is what stops a removed number coming back —
    taken inside a savepoint so that losing the race to another desk costs
    one retry and not the caller's transaction. ``customer`` may be empty — that is the
    default, and the row says so rather than substituting a placeholder.
    """
    return _mint(session, org, user_id=user_id, customer=customer,
                 customer_id=customer_id, connection_id=connection_id,
                 lines=[], fields={}, form_draft_id=None, updated_by=user_id,
                 source_erp=None)


def _mint(session: Session, org: str, *, user_id: Optional[str],
          customer: str, customer_id: Optional[str],
          connection_id: Optional[str], lines: list[dict[str, Any]],
          fields: dict[str, Any], form_draft_id: Optional[str],
          updated_by: Optional[str],
          source_erp: Optional[dict[str, str]]) -> Quote:
    """Write the quote row, number and all. The one place a number is minted.

    ``source_erp`` is the ERP quote this one revises — carried from the form
    it was promoted from, or ``None``. Written here and never again: which
    document a quote started from is a fact about its birth.

    Two callers: ``create`` starts an empty quote directly, and ``save_form``
    promotes a form somebody has filled in. They differ in what the row carries
    at birth and in nothing else, and a second copy of the retry loop is how
    two quotes eventually end up numbered differently for the same reason.
    """
    customer = (customer or "").strip()
    customer_id = customer_id or None
    for _ in range(_MINT_ATTEMPTS):
        seq = _next_sequence(session, org)
        row = models.QuoteDraft(
            quote_id=str(uuid.uuid4()), organization_id=org,
            customer_id=customer_id, customer_name=customer,
            salesperson_id=user_id, updated_by_user_id=updated_by,
            number=format_number(seq), sequence=seq,
            connection_id=connection_id,
            # The idempotency key for whatever ERP document this becomes. The
            # number is unique per organization now, but the tail stays: a
            # reference written into a shared ledger should not collide with
            # another tenant's ``QB-0042`` either.
            reference=f"{format_number(seq)}-{uuid.uuid4().hex[:8]}",
            form_draft_id=form_draft_id,
            source_erp_connection_id=(source_erp or {}).get("connection_id"),
            source_erp_quote_ref=(source_erp or {}).get("ref"),
            lines=list(lines), fields=dict(fields),
            created_at=clock.now(), updated_at=clock.now())
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
        except IntegrityError:
            # Two constraints can land here and they mean opposite things.
            # Another desk taking this sequence is a retry: the savepoint has
            # rolled the insert back, so read again. Another *request saving
            # this same form* is not — it means the quote already exists, and
            # minting a second number for it is the duplicate this is here to
            # prevent.
            done = _promoted(session, org, form_draft_id) if form_draft_id else None
            if done is not None:
                return _to_quote(done, load_for_org(session, org))
            continue
        return _to_quote(row, load_for_org(session, org))
    raise RuntimeError(
        f"could not mint a quote number for {org} after {_MINT_ATTEMPTS} attempts")


def _next_sequence(session: Session, org: str) -> int:
    latest = session.scalar(
        select(func.max(models.QuoteDraft.sequence))
        .where(models.QuoteDraft.organization_id == org))
    return int(latest or 0) + 1


# ── read / write ─────────────────────────────────────────────────────────────
# These two are the seam the whole unsaved-form change turns on. A quote and an
# open form are the same working object with the same operations performed on
# it — an RFQ read into lines, a supply chosen, a rate set — and they differ
# only in which table the object came from and goes back to. Resolving that
# here rather than at each endpoint is why the eighteen mutation routes in
# ``routers/quote.py`` needed no edit: they load, mutate and save exactly as
# they did, and never learn which kind they are holding.
def load(session: Session, org: str, quote_id: str,
         user_id: Optional[str] = None) -> Optional[Quote]:
    """The quote, or the open form under that id, if it is this tenant's.

    The org check is the whole of quote authorization — a foreign id and an
    absent one are both ``None``, so nothing here confirms that another
    organization's quote exists.

    A form is looked up second and additionally checked against ``user_id``:
    an unsaved form belongs to the person typing it. Callers that pass no
    ``user_id`` — the assessment path reading a cost, for instance — get the
    tenant check alone, which is the rule a saved quote has always had.
    """
    row = _row(session, org, quote_id)
    form = None if row is not None else _form_row(session, org, quote_id, user_id)
    if row is None and form is None:
        return None
    th = load_for_org(session, org)
    quote = _to_quote(row, th) if row is not None else _to_unsaved(form, th)
    quote.base = snapshot(quote)
    return quote


def snapshot(quote: Quote) -> dict[str, Any]:
    """Everything a request can change on a quote, as a value of its own.

    Through JSON because that is what the row does to it: a tuple comes back a
    list, and a copy that kept the tuple would read as a change nobody made.
    """
    return json.loads(json.dumps({
        "customerId": quote.customerId or None, "customer": quote.customer,
        "ownerId": quote.ownerId, "fields": quote.fields,
        "lines": quote.lines_state()}))


def _for_update(session: Session, model: Any, key: str) -> None:
    """Hold this row until the request ends, and read it as it stands now.

    The session has usually read it already and would go on answering with that
    copy, so the read is a fresh one. SQLite has no row lock and ignores the
    clause; an update that changes nothing takes its write lock instead, which
    is the same promise — nobody writes between the read and the save.
    """
    if session.get_bind().dialect.name == "sqlite":
        session.execute(
            update(model).where(inspect(model).primary_key[0] == key)
            .values(updated_at=model.updated_at)
            .execution_options(synchronize_session=False))
    session.get(model, key, populate_existing=True, with_for_update=True)


def _reconcile(quote: Quote, current: Quote) -> None:
    """Bring in whatever was saved to this quote since the request read it.

    ``current`` is the row as it is now, held. The locks are taken here and not
    when the quote is loaded, because between the two a request may spend
    seconds with somebody's live books, and a price typed meanwhile should not
    have to wait for that. See ``quote_merge`` for what the two are allowed to
    disagree about.
    """
    if quote.base is None:
        return                       # built here rather than read from a row
    mine = snapshot(quote)
    merged = quote_merge.merge(quote.base, mine, snapshot(current))
    if merged != mine:
        quote.customerId, quote.customer = merged["customerId"], merged["customer"]
        quote.ownerId, quote.fields = merged["ownerId"], merged["fields"]
        quote.lines = [Line.from_state(state) for state in merged["lines"]]
    quote.base = merged


def save(session: Session, quote: Quote, user_id: Optional[str]) -> None:
    """Write the working object back to its row, beside whatever else was saved.

    Every mutation endpoint ends here. The lines go back whole — cost and
    all, see ``Line.to_state`` — with the quote-level facts that can change
    after creation, and first with any change somebody else saved while this
    request was working (``_reconcile``). Raises ``quote_merge.EditConflict``
    where both changed the same thing.

    An unsaved form is written back to its own table, which is the one thing
    that makes editing one safe: the work survives a reload and a colleague's
    list never learns about it, because no quote exists yet.
    """
    if not quote.saved:
        _save_form(session, quote, user_id)
        return
    _for_update(session, models.QuoteDraft, quote.id)
    row = _row(session, quote.organizationId, quote.id)
    if row is None:
        # The draft was deleted underneath this request. Nothing to write to,
        # and inventing a row for a quote somebody just removed is the wrong
        # kind of helpful.
        log.warning("quote %s vanished before it could be saved", quote.id)
        return
    _reconcile(quote, _to_quote(row, quote.thresholds))
    _write(session, row, quote, user_id)


def _write(session: Session, row: models.QuoteDraft, quote: Quote,
           user_id: Optional[str]) -> None:
    now = clock.now()
    row.customer_id = quote.customerId or None
    row.customer_name = quote.customer
    row.lines = quote.lines_state()
    row.fields = dict(quote.fields)
    row.salesperson_id = quote.ownerId
    row.updated_by_user_id = user_id
    row.updated_at = now
    quote.savedAt = quote.changedAt = clock.iso(now)
    session.flush()


def _save_form(session: Session, quote: Quote, user_id: Optional[str]) -> None:
    _for_update(session, models.QuoteFormDraft, quote.id)
    row = _form_row(session, quote.organizationId, quote.id, user_id)
    if row is None:
        # Saved as a quote while this was working — somebody typed a price and
        # pressed Save quote. The price belongs on the quote it became.
        done = _promoted(session, quote.organizationId, quote.id)
        if done is None:
            log.warning("form %s vanished before it could be written", quote.id)
            return
        _for_update(session, models.QuoteDraft, done.quote_id)
        became = _to_quote(done, quote.thresholds)
        _reconcile(quote, became)
        quote.id, quote.number, quote.reference = became.id, became.number, became.reference
        quote.saved = True
        _write(session, done, quote, user_id)
        return
    _reconcile(quote, _to_unsaved(row, quote.thresholds))
    row.customer_id = quote.customerId or None
    row.customer_name = quote.customer
    row.lines = quote.lines_state()
    row.fields = dict(quote.fields)
    row.updated_at = clock.now()
    quote.changedAt = clock.iso(row.updated_at)
    # `savedAt` stays None. It means "when the server last wrote this quote's
    # row", and the chip that reads it says "Saved 10:42" — which is exactly
    # what an unsaved form must not claim.
    session.flush()


def delete(session: Session, org: str, quote_id: str,
           user_id: Optional[str] = None) -> bool:
    """Remove a draft from the workspace. False when there was none to remove.

    An archive stamp rather than a DELETE, so the number stays minted — see
    ``QuoteDraft.archived_at``. From here on the row answers to nothing:
    ``load`` and the list both refuse it, so a second removal is a 404 like
    any unknown id.
    """
    row = _row(session, org, quote_id)
    if row is None:
        return False
    row.archived_at = clock.now()
    row.updated_by_user_id = user_id
    session.flush()
    return True


def _money(value: Optional[float]) -> Optional[Decimal]:
    # `Decimal(str(...))` rather than `Decimal(float)`: money is Decimal (§1),
    # and the binary-float detour is how 420.0 becomes 419.99999999999994.
    return None if value is None else Decimal(str(value))


# ── what the approval rule reads ─────────────────────────────────────────────
def line_input(ln: Line) -> quote_service.QuoteLineInput:
    """One saved line, as the assessment and the approval rule read it.

    The only place a ``Line`` becomes one. The send built its own and left the
    costs out, the approval request built another from what the browser posted,
    and the screen's assessment a third — so the three judged one line on three
    different costs and disagreed about whether it needed signing.

    Every cost here is server-held: the item's arrived from the books and a
    hand-entered one was recorded through an endpoint that says who entered it.
    Both, kept apart, because the assessment has to *say* which answered — "a
    manager typed it" and "a bill says so" are different claims about the same
    rupees. They belong to whoever holds this quote and to nobody who merely
    names it; ``routers.quote_intelligence._inputs`` is where that is asked.
    """
    return quote_service.QuoteLineInput(
        line_id=ln.id,
        # The code, matching what the screen's own assessment sends. The
        # description is prose and, on an unresolved line, a status message.
        product_ref=ln.supplyCode or ln.reqCode,
        qty=Decimal(str(ln.reqQty)),
        proposed_price=_money(ln.quoted),
        family=ln.family,
        # Never the stand-in's, once this is a deployment that has none: a draft
        # keeps what it was resolved with, and a cost hashed from an item code
        # must not go on clearing a floor after the books stopped inventing it.
        item_master_cost=(None if ln.costSource == "DEMO"
                          and settings.quote_books != "stand-in" else _money(ln.cost)),
        custom_cost=_money(ln.customCost),
        custom_cost_from_desk=not ln.customCostRestricted)


def awaits_an_item(ln: Line) -> bool:
    """Whether nobody has said yet which item this line is.

    Such a line cannot go out (``store.blockers``), and has nothing to sign: what
    an item costs is a fact about the item, so "no cost on record" is true of
    every line without one, and a signature given now would lapse the moment the
    item was chosen (``approvals.not_covered``).
    """
    return not ln.supplyCode and ln.status()["kind"] == "technical"


def approval_needs(session: Session, org: str, quotes: Iterable[Quote],
                   ) -> dict[str, dict[str, quote_service.ApprovalNeed]]:
    """Which lines of these quotes need a signature, as they stand now."""
    return quote_service.approval_needs(
        session, org, {q.id: [line_input(ln) for ln in q.lines
                              if not awaits_an_item(ln)] for q in quotes})


def submission_block(session: Session, org: str, quote: Quote) -> Optional[str]:
    """Why this quote may not go out yet, or None — the send's own answer.

    What the send enforces, what the gate window shows beforehand and what the
    list reports as readiness, all from the lines on the quote. One function, so
    a button that is enabled is a button that works.
    """
    return approvals.block_reason(unsigned_lines(session, org, quote))


def unsigned_lines(session: Session, org: str, quote: Quote) -> dict[str, str]:
    """Which of its lines are holding it, for a screen that marks them."""
    return approvals.unsigned_lines(
        session, org, quote.id,
        approval_needs(session, org, [quote]).get(quote.id, {}))


def _row(session: Session, org: str, quote_id: str) -> Optional[models.QuoteDraft]:
    if not quote_id:
        return None
    row = session.get(models.QuoteDraft, quote_id)
    if row is None or row.organization_id != org or row.archived_at is not None:
        return None
    return row


def _to_quote(row: models.QuoteDraft, th: CommercialThresholds) -> Quote:
    return Quote(
        thresholds=th,
        id=row.quote_id, customer=row.customer_name or "", number=row.number,
        organizationId=row.organization_id, connectionId=row.connection_id,
        customerId=row.customer_id or None, reference=row.reference or "",
        lines=[Line.from_state(state) for state in (row.lines or [])],
        savedAt=clock.iso(row.updated_at), changedAt=clock.iso(row.updated_at),
        ownerId=row.salesperson_id, fields=dict(row.fields or {}),
        saved=True,
        revisionOf=_pointer(row.source_erp_connection_id, row.source_erp_quote_ref))


# ── the unsaved form ─────────────────────────────────────────────────────────
# A quote used to become a row, with a number, the instant somebody pressed
# "New quote": open the builder and close it again and the desk's shared list
# had an empty QB-0042 in it for good. What follows is the other half of the
# lifecycle — a form somebody has open, which is not yet a quote and is not in
# any listing — and ``save_form`` is where it becomes one.
#
# ``models.QuoteFormDraft`` says why the scratch is on the server rather than in
# the browser; the short version is that a browser-held draft would carry cost
# to a salesperson or carry none at all, and §1 refuses both.
def create_form(session: Session, org: str, *, user_id: Optional[str],
                customer: str = "", customer_id: Optional[str] = None,
                connection_id: Optional[str] = None,
                source_erp: Optional[dict[str, str]] = None) -> Quote:
    """Open a blank form. No number is minted and no quote exists yet.

    ``source_erp`` names the ERP quote the form revises, where it was opened
    from one; the pointer rides the form into the quote ``save_form`` mints.

    Collects this person's abandoned *empty* forms on the way through — a tab
    closed on an untouched form leaves a row nothing will ever discard, and one
    holding no customer, no lines and no fields is carrying nothing anybody
    could want back. Two conditions, and both are needed:

    * **Empty.** A form with anything in it is left alone, always. Losing typed
      work to a housekeeping rule would be far worse than the row it saves.
    * **Stale.** A blank form this person opened minutes ago is very likely a
      second tab they are about to paste into, and collecting it would break
      that tab on the next keystroke — its id would no longer resolve. Only one
      left untouched for ``_STALE_EMPTY_FORM_HOURS`` is treated as abandoned.
    """
    _collect_empty_forms(session, org, user_id)
    row = models.QuoteFormDraft(
        form_draft_id=str(uuid.uuid4()), organization_id=org,
        owner_user_id=user_id,
        customer_id=(customer_id or None), customer_name=(customer or "").strip(),
        connection_id=connection_id,
        source_erp_connection_id=(source_erp or {}).get("connection_id"),
        source_erp_quote_ref=(source_erp or {}).get("ref"),
        lines=[], fields={}, created_at=clock.now(), updated_at=clock.now())
    session.add(row)
    session.flush()
    return _to_unsaved(row, load_for_org(session, org))


def _collect_empty_forms(session: Session, org: str,
                         user_id: Optional[str]) -> None:
    if not user_id:
        return
    cutoff = clock.now() - timedelta(hours=_STALE_EMPTY_FORM_HOURS)
    rows = session.scalars(
        select(models.QuoteFormDraft).where(
            models.QuoteFormDraft.organization_id == org,
            models.QuoteFormDraft.owner_user_id == user_id))
    for row in rows:
        if row.lines or row.fields or row.customer_name or row.customer_id:
            continue
        if (clock.aware(row.updated_at) or cutoff) > cutoff:
            continue
        session.delete(row)


def discard_form(session: Session, org: str, form_id: str,
                 user_id: Optional[str]) -> bool:
    """Throw the form away. False when there was none to throw.

    A real delete rather than the archive stamp ``delete`` uses on a quote:
    that stamp exists to keep a minted number from being handed out twice, and
    a form has no number. There is nothing here to preserve.
    """
    row = _form_row(session, org, form_id, user_id)
    if row is None:
        return False
    session.delete(row)
    session.flush()
    return True


def save_form(session: Session, org: str, form_id: str,
              *, user_id: Optional[str]) -> Quote:
    """Promote a form to a quote: mint the number, write the row, drop the form.

    **Idempotent, and that is the whole of duplicate-save prevention.** The
    quote records which form it came from under a unique constraint, so a
    second click, a double-submit or a retried request finds the quote already
    made and returns it. Two requests racing cannot both win the constraint;
    the loser re-reads and answers with the same quote, which is what the first
    caller got. Nothing here depends on the button being disabled.

    Raises ``FormNotFound`` when the form is neither open nor already saved —
    the caller turns that into a 404.
    """
    # Held first, so a price still being written to the form is on it before the
    # form is copied, and a second Save waits here for the first to finish.
    _for_update(session, models.QuoteFormDraft, form_id)
    already = _promoted(session, org, form_id)
    if already is not None:
        return _to_quote(already, load_for_org(session, org))

    row = _form_row(session, org, form_id, user_id)
    if row is None:
        raise FormNotFound(form_id)

    lines = list(row.lines or [])
    fields = dict(row.fields or {})
    customer = row.customer_name or ""
    customer_id = row.customer_id or None
    connection_id = row.connection_id
    owner = row.owner_user_id or user_id

    quote = _mint(session, org, user_id=owner, customer=customer,
                  customer_id=customer_id, connection_id=connection_id,
                  lines=lines, fields=fields, form_draft_id=form_id,
                  updated_by=user_id,
                  source_erp=_pointer(row.source_erp_connection_id,
                                      row.source_erp_quote_ref))
    session.delete(row)
    enquiry.follow_quote(session, org, form_id=form_id, quote_id=quote.id)
    session.flush()
    return quote


class FormNotFound(LookupError):
    """No open form under that id, and no quote already saved from one."""


def _promoted(session: Session, org: str,
              form_id: str) -> Optional[models.QuoteDraft]:
    if not form_id:
        return None
    return session.scalar(
        select(models.QuoteDraft).where(
            models.QuoteDraft.form_draft_id == form_id,
            models.QuoteDraft.organization_id == org))


def _form_row(session: Session, org: str, form_id: str,
              user_id: Optional[str]) -> Optional[models.QuoteFormDraft]:
    """The form, only if it is this tenant's and this person's.

    Both checks, and the second is not the quote rule relaxed — it is the
    opposite question. A *quote* is the desk's and a colleague may pick it up;
    a form is one person typing, and there is nothing to hand over until it has
    been saved.
    """
    if not form_id:
        return None
    row = session.get(models.QuoteFormDraft, form_id)
    if row is None or row.organization_id != org:
        return None
    if row.owner_user_id and user_id and row.owner_user_id != user_id:
        return None
    return row


def _to_unsaved(row: models.QuoteFormDraft, th: CommercialThresholds) -> Quote:
    """The form as the working object, wearing no number.

    ``saved=False`` is a field rather than something a reader infers from an
    empty ``number``: the producer knows which of the two tables answered and
    a consumer re-deriving that from the output shape would be guessing.
    """
    return Quote(
        thresholds=th,
        id=row.form_draft_id, customer=row.customer_name or "", number="",
        organizationId=row.organization_id, connectionId=row.connection_id,
        customerId=row.customer_id or None, reference="",
        lines=[Line.from_state(state) for state in (row.lines or [])],
        savedAt=None, changedAt=clock.iso(row.updated_at), ownerId=row.owner_user_id,
        fields=dict(row.fields or {}), saved=False,
        revisionOf=_pointer(row.source_erp_connection_id, row.source_erp_quote_ref))


# ── ownership ────────────────────────────────────────────────────────────────
def may_edit(quote: Quote, *, user_id: str, role: Role,
             policy: models.OrgPolicy) -> bool:
    """Whether this person may change this quote.

    The owner always may. A manager or owner of the organization may when the
    policy says so (``managers_may_edit_any_quote``, on by default). Nobody
    else: a colleague may read a draft, price nothing on it, and ask the owner.
    A draft with no owner on record — one from before ownership was kept —
    is editable by anyone who could read it, which is what it always was.
    """
    if quote.ownerId is None or quote.ownerId == user_id:
        return True
    return (role in (Role.SALES_MANAGER, Role.OWNER)
            and bool(policy.managers_may_edit_any_quote))


def closed_by_a_win(session: Session, org: str, quote: Quote) -> str:
    """Why nobody may change this quote any more, or "".

    What is on a won quote is what the customer accepted, and the win is final
    (``quote_service.set_outcome``). Edited and sent again it put a second
    document in the books, under a win that went on naming the first.
    """
    if not quote.saved or not quote_service.is_won(session, org, quote.id):
        return ""
    return (f"{quote.number} was won, so it can no longer be changed: it is what "
            f"the customer accepted. Start a new quote for anything more.")


def set_owner(session: Session, org: str, quote: Quote, new_owner_id: str,
              *, by_user_id: str) -> str:
    """Hand the quote to another member of the organization; returns their name.

    The new owner must hold an active membership here — a quote handed to
    somebody who cannot open it is a quote nobody can change.
    """
    member = next((u for u in memberships.users_in(session, org)
                   if u.user_id == new_owner_id), None)
    if member is None:
        raise LookupError("That person is not a member of this organization.")
    quote.ownerId = member.user_id
    save(session, quote, by_user_id)
    return member.name or ""


def assignees(session: Session, org: str) -> list[dict[str, str]]:
    """Who a quote can be handed to: the organization's active members."""
    return [{"id": u.user_id, "name": u.name or ""}
            for u in memberships.users_in(session, org)]


# ── the list ─────────────────────────────────────────────────────────────────
#: What a draft is waiting on. The client maps these to words; the order here
#: is the order they are decided in, and the first that applies wins.
READINESS = ("WON", "LOST", "EMPTY", "NEEDS_ATTENTION", "MISSING_DETAILS",
             "NO_CUSTOMER", "UNVERIFIED_SEND", "SENT", "AWAITING_APPROVAL",
             "NEEDS_APPROVAL", "READY")


class CompanyMismatch(ValueError):
    """A customer from one connected company on a quote priced from another's
    catalogue. Its own type so a router can answer 422 with the sentence, the
    way ``resolution.CompanyNotNamed`` is answered."""


def company_of_customer(session: Session, org: str,
                        customer_id: Optional[str]) -> Optional[str]:
    """The connected company a customer was imported from, or ``None``.

    ``None`` for no customer, a customer this organization does not hold, and
    a customer imported before provenance was recorded — three different
    facts, and one answer, because every caller treats them the same way: no
    company can be inferred, so the caller falls back to asking.
    """
    if not customer_id:
        return None
    row = session.get(models.Customer, customer_id)
    if row is None or row.organization_id != org:
        return None
    return row.connection_id or None


def require_same_company(session: Session, org: str, *,
                         connection_id: Optional[str],
                         customer_id: Optional[str]) -> None:
    """Refuse a customer whose book is not the company this quote prices from.

    A quote belongs to the company whose catalogue priced its lines, and that
    is the company that invoices — so its customer has to be that company's.
    The two used to be decided independently: the company once, at creation,
    from the picker; the book at every read and at the send, from the
    customer alone (``routers.quote.books_for_quote``). Nothing compared them,
    and a draft resolved against SLS Engineers' catalogue could be priced from
    and written into 4U Precision's book with the audit stamp naming SLS.

    Silent where nothing can be compared: no customer yet, a customer with no
    recorded company (``book_for_customer``'s own rule decides those at the
    send), or a quote with no company (nothing connected). The sentence names
    both companies, because "wrong company" sends the reader to check the
    wrong one.
    """
    if not connection_id or not customer_id:
        return
    theirs = company_of_customer(session, org, customer_id)
    if theirs is None or theirs == connection_id:
        return
    companies = Companies(session, org)
    customer = session.get(models.Customer, customer_id)
    name = customer.name if customer is not None else "This customer"
    raise CompanyMismatch(
        f"{name} belongs to {companies.label_for(theirs)}; this quote prices "
        f"from {companies.label_for(connection_id)}'s catalogue. Start the "
        f"quote from {companies.label_for(theirs)}, or choose one of "
        f"{companies.label_for(connection_id)}'s customers.")


def erp_side(doc: Optional[models.QuoteDoc]) -> Optional[dict[str, Any]]:
    """What the ERP itself says about a document this platform wrote — the
    same document, read back by the sync. ``None`` until a sync has read it.

    Four facts and a number, all the ERP's own: its status word verbatim, the
    sync's classification of it, when it decided, and when the customer opened
    it. No cost, no margin, nothing derived. The workspace row and the
    builder's estimate block both carry this, so they cannot describe one
    document two ways.
    """
    if doc is None:
        return None
    return {
        "number": doc.number,
        "sourceStatus": doc.source_status or "",
        "outcome": doc.outcome,
        "decidedOn": doc.decided_on.isoformat() if doc.decided_on else None,
        "clientViewedAt": clock.iso(doc.client_viewed_at) if doc.client_viewed_at else None,
    }


def _origin(companies: Companies, connection_id: Optional[str]) -> Optional[dict[str, Any]]:
    """A draft's company, in the shape every other list stamps on its rows
    (``origin.Companies.of``), so the workspace filters and labels the way the
    directory does. ``None`` for a draft raised with nothing connected: that is
    not an unrecorded source, it is no source."""
    if not connection_id:
        return None
    return companies.of(SimpleNamespace(
        connector=None, connection_id=connection_id, external_id="")).to_dict()


def list_drafts(session: Session, org: str, *, user_id: str = "",
                role: Optional[Role] = None) -> list[dict[str, Any]]:
    """Every draft in the organization, newest change first, with what each
    is waiting on.

    Shared by design: a quote started by one desk is on every desk's list, so
    a colleague can pick it up, price it, or send it once it is approved.
    ``createdBy`` and ``updatedBy`` say whose it was and who touched it last.

    Nothing here is cost. ``total`` is the quote's own selling total — the
    figure the customer would receive — and ``readiness`` is the send gate's
    own answer, which every role already reads from the gate endpoint.
    """
    rows = list(session.scalars(
        select(models.QuoteDraft)
        .where(models.QuoteDraft.organization_id == org,
               models.QuoteDraft.archived_at.is_(None))
        .order_by(models.QuoteDraft.updated_at.desc(),
                  models.QuoteDraft.sequence.desc())))
    names = _user_names(session, org, {r.salesperson_id for r in rows}
                        | {r.updated_by_user_id for r in rows})
    policy = approvals.get_policy(session, org)
    defs = quote_fields.definitions_for(session, org)
    companies = Companies(session, org)
    th = load_for_org(session, org)
    quotes = [_to_quote(row, th) for row in rows]
    # Two documents per quote, usually the same row. ``newest`` is what the
    # last press left behind and is what readiness reads — it may be an
    # UNVERIFIED row with a reference and no number. ``sent`` is the newest
    # the source confirmed, and is the only one with a number to show.
    newest_by_quote = {q.id: quote_service.latest_document(session, org, quote_id=q.id)
                       for q in quotes}
    sent_by_quote = {
        qid: (quote_service.latest_written_document(session, org, quote_id=qid)
              if _unverified(doc) else doc)
        for qid, doc in newest_by_quote.items()}
    # What the ERP says about each sent document, one query for the list — the
    # join ``quote_service.erp_documents_for`` performs, read-side.
    erp_by_quote = quote_service.erp_documents_for(
        session, org, list(sent_by_quote.values()))
    # And how each quote ended, from both sources under the one rule — a
    # quote the ERP marked accepted reads WON here, not "Sent", the same as
    # it reads on Won & lost and on the ERP tab.
    human_by_quote = {r.quote_id: r for r in session.scalars(
        select(models.QuoteOutcome).where(
            models.QuoteOutcome.organization_id == org,
            models.QuoteOutcome.quote_id.in_([q.id for q in quotes])))}
    # ``erp_by_quote`` is deliberately not passed: it is keyed on the *sent*
    # document, which a mark-sent makes a MANUAL row with no ERP side, and
    # the record joins through the newest ERP-channel document instead.
    records = quote_service.outcomes_of_record(
        session, org, human_by_quote.values(), written=sent_by_quote)
    needs = approval_needs(session, org, quotes)
    out = []
    tax = sales_tax_for(session, org)
    for row, quote in zip(rows, quotes):
        quote.salesTax = tax
        summary = quote.to_dict(False)["summary"]
        sent = sent_by_quote[quote.id]
        out.append({
            "id": quote.id, "number": quote.number,
            "customer": quote.customer, "customerId": quote.customerId,
            # Which company's catalogue priced it — and, in a multi-company
            # organization, the column that tells two desks' quotes apart.
            "connectionId": quote.connectionId,
            "company": (companies.label_for(quote.connectionId)
                        if quote.connectionId else ""),
            "origin": _origin(companies, quote.connectionId),
            "lineCount": len(quote.lines),
            "unpriced": summary["unpriced"],
            "total": summary["grand"],
            "readiness": readiness(session, org, quote, policy,
                                   newest_by_quote[quote.id], defs,
                                   record=records.get(quote.id),
                                   needs=needs.get(quote.id, {})),
            "ownerId": quote.ownerId,
            "owner": names.get(quote.ownerId or "", ""),
            "canEdit": (role is not None and not _won(records.get(quote.id))
                        and may_edit(quote, user_id=user_id, role=role, policy=policy)),
            "sent": None if sent is None else {
                "number": sent.external_document_number,
                "systemLabel": conn.system_label_for(sent.external_system),
                "current": store.still_covers(sent.fingerprint, quote),
                # ERP: the books hold the number. MANUAL: a person said it
                # went out another way, and there is no number to show.
                "channel": sent.channel,
                "revision": sent.revision,
                "erp": erp_side(erp_by_quote.get(quote.id)),
            },
            "createdBy": names.get(row.salesperson_id or "", ""),
            "updatedBy": names.get(row.updated_by_user_id or "", ""),
            "createdAt": clock.iso(row.created_at),
            "updatedAt": clock.iso(row.updated_at),
        })
    return out


def _unverified(doc: Optional[models.QuoteDocument]) -> bool:
    return (doc is not None and
            doc.write_state == QuoteDocumentWriteState.UNVERIFIED.value)


def readiness(session: Session, org: str, quote: Quote,
              policy: models.OrgPolicy,
              newest: Optional[models.QuoteDocument],
              defs: Optional[list[models.QuoteFieldDefinition]] = None, *,
              record: Optional[quote_service.OutcomeOfRecord] = None,
              needs: Optional[dict[str, quote_service.ApprovalNeed]] = None) -> str:
    """What this draft is waiting on — one of ``READINESS``.

    A decided quote is waiting on nothing: ``record`` is its outcome of
    record (``quote_service.decide``), and WON or LOST there answers before
    any gate is looked at — whether a person recorded it or the ERP did.

    The same tests the send runs, in the same order: technical blockers and
    unpriced lines first (``store.blockers``, the unpriced check), then the
    organization's mandatory fields (``quote_fields.missing_required``), then
    the customer, then the approval gate (``submission_block``). ``needs`` is
    that gate's own input for this quote, passed by the list because it reads
    every draft's in one pass; left out, it is read here. A draft
    this reports READY is one the send would accept; one it reports
    NEEDS_APPROVAL is one the send would refuse with 403. "Approved" is not a
    state of its own here because it is not one for the send either: an
    approved quote is a READY one, and an approval the price has since moved
    past is NEEDS_APPROVAL again.

    ``newest`` is the quote's most recent document row of *any* write state —
    ``quote_service.latest_document``, not ``latest_written_document``. A
    send whose reply was lost leaves an UNVERIFIED row, and that row is what
    the desk is waiting on: the source either holds a document under its
    reference or it does not, and nobody should press send again before
    looking. It outranks SENT for that reason and sits after NO_CUSTOMER
    because the send itself checks blockers and the customer first.
    """
    if record is not None and record.decided:
        return record.status.value
    if not quote.lines:
        return "EMPTY"
    if store.blockers(quote) or any(
            ln.supplyCode and ln.quoted is None for ln in quote.lines):
        return "NEEDS_ATTENTION"
    if defs is None:
        defs = quote_fields.definitions_for(session, org)
    if quote_fields.missing_required(defs, quote.fields):
        return "MISSING_DETAILS"
    if not quote.has_customer:
        return "NO_CUSTOMER"
    if _unverified(newest):
        return "UNVERIFIED_SEND"
    if newest is not None and store.still_covers(newest.fingerprint, quote):
        return "SENT"
    if needs is None:
        needs = approval_needs(session, org, [quote]).get(quote.id, {})
    if not approvals.quote_submission_block(session, org, quote.id, needs):
        return "READY"
    pending = session.scalar(
        select(func.count()).select_from(models.ApprovalRequest).where(
            models.ApprovalRequest.organization_id == org,
            models.ApprovalRequest.kind == ApprovalKind.QUOTE_LINE_PRICE.value,
            models.ApprovalRequest.subject_id == quote.id,
            models.ApprovalRequest.status == ApprovalStatus.PENDING.value))
    return "AWAITING_APPROVAL" if pending else "NEEDS_APPROVAL"


def _won(record: Optional[quote_service.OutcomeOfRecord]) -> bool:
    return record is not None and record.status is QuoteOutcomeStatus.WON


def _user_names(session: Session, org: str, ids: set[Optional[str]]) -> dict[str, str]:
    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    return {u.user_id: u.name for u in session.scalars(
        select(models.User).where(models.User.organization_id == org,
                                  models.User.user_id.in_(wanted)))}
