"""The approval system: who may authorize what, and what is actually blocked.

Before this module the platform computed that a price was below the floor,
flagged it, recorded the salesperson's reason, and then let the quote go out.
Every part of that chain worked except the last one, which is the only part that
makes the others matter. "Escalate to management" had the same shape: it set the
decision to OVERRIDDEN and wrote a note, so the queue looked handled while
nobody upstream had been told anything.

Three things live here:

- **authority** — which role may decide a given request. A thin margin is a
  commercial judgement a sales manager is paid to make; selling below cost is a
  decision to lose money on purpose, and that is the owner's.
- **the gate** — ``quote_submission_block`` returns the reason a quote may not
  be sent, or None, given which of its lines need signing. Every caller reaches
  it through ``quote_workspace.submission_block``, which is what decides that
  from the quote itself, so the send and everything that predicts it agree.
- **the lifecycle** — raise, decide, withdraw, with an append-only thread.

A request freezes what it was about. If the price, the quantity, the item or the
cost moves while an approver is reading, the approval no longer covers the quote
— otherwise an approval granted at ₹430 can be spent at ₹300, and one granted for
five of a cheap insert on five hundred of a dear one.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import clock
from .domain import models
from .trust import audit
from .domain.enums import (
    APPROVER_DECISIONS,
    OPEN_APPROVAL_STATUSES,
    ApprovalAuthority,
    ApprovalKind,
    ApprovalStatus,
    Role,
)

if TYPE_CHECKING:   # the shape only: this module computes no price or margin
    from .commercial.quote_service import ApprovalNeed

log = logging.getLogger("pie_portal.approvals")


class ApprovalError(Exception):
    """A request that cannot be made, or a decision that may not be taken."""


class NotAuthorized(ApprovalError):
    """The actor's role is below the authority this request requires."""


class RationaleRequired(ApprovalError):
    """An approval that must carry a reason was submitted without one."""


# ── policy ──────────────────────────────────────────────────────────────────
def get_policy(session: Session, org: str) -> models.OrgPolicy:
    """This org's policy, created with defaults on first read.

    Defaults are deliberately on: a platform that ships with enforcement
    disabled is a platform where enforcement never gets turned on.
    """
    policy = session.get(models.OrgPolicy, org)
    if policy is None:
        policy = models.OrgPolicy(organization_id=org)
        try:
            with session.begin_nested():
                session.add(policy)
                session.flush()
        except IntegrityError:
            # Another request read it first, in the same moment: a new
            # organization's first screen asks for several things at once.
            policy = session.get(models.OrgPolicy, org)
    return policy


def authority_for(*, below_cost: bool, policy: models.OrgPolicy) -> ApprovalAuthority:
    if below_cost and policy.below_cost_requires_owner:
        return ApprovalAuthority.OWNER
    return ApprovalAuthority.MANAGER


def rationale_required(request: models.ApprovalRequest) -> bool:
    """Whether approving this request must come with a reason.

    True for an owner-authority request, which today means exactly one thing:
    `authority_for` escalates to the owner when a line is priced below what the
    item cost us. That is the one irreversible commercial concession the product
    offers — the money is gone the moment the quote goes out — and it was the
    only decision in the app that took no reason at all. "Ask for a different
    price" and the decision screen's "Do something different" both refuse to
    proceed without text; approving a loss did not.

    Asked here rather than derived in the browser from `required_authority`, so
    the rule has one home and the screen renders what the server enforces.
    """
    return ApprovalAuthority(request.required_authority) is ApprovalAuthority.OWNER


def can_decide(role: Role, required: ApprovalAuthority) -> bool:
    if required is ApprovalAuthority.OWNER:
        return role is Role.OWNER
    return role in (Role.SALES_MANAGER, Role.OWNER)


def refusal_for(principal, request: models.ApprovalRequest,
                policy: models.OrgPolicy) -> Optional[str]:
    """Why this principal may not decide this request, or None if they may.

    One predicate, because there used to be two and they disagreed. `can_decide`
    above answers from role and authority alone, and `to_dict` served that as
    `can_decide: true` on a manager's *own* request — so the card rendered an
    enabled Approve, and pressing it 403'd from the rule this function now holds.
    The same mismatch inflated `pending_count`, which is what the nav badge and
    "2 waiting on you" read, so a manager was told they had work they could not
    do and then shown a queue where one item refused them.

    Returns the reason rather than a bool so the screen can say why the action is
    unavailable instead of guessing from the authority field. Guessing is how the
    not-decidable branch ended up telling a manager their own manager-authority
    request was "waiting on a manager".
    """
    required = ApprovalAuthority(request.required_authority)
    if not can_decide(principal.role, required):
        return ("Selling below what the item cost us is the owner's decision"
                if required is ApprovalAuthority.OWNER
                else "A sales manager or owner must decide this")
    if (principal.user_id in askers(request)
            and not policy.allow_self_approval
            and principal.role is not Role.OWNER):
        return "You cannot approve your own request"
    return None


def askers(request: models.ApprovalRequest) -> set[str]:
    """Whose request this is: whoever raised it, and whoever last re-raised it.

    Usually one person. A request is reused rather than duplicated, so a manager
    who re-prices a line a colleague had asked about resubmits *the colleague's*
    row with their own number in it — and ``requested_by_user_id`` still names
    the colleague. Read from that column alone, the rule let the manager sign
    their own price.

    The last and not every one in between: a manager who once re-priced this
    line is not locked out of it after the desk comes back with another price.
    """
    last = next((e.get("user_id") for e in reversed(request.thread or [])
                 if e.get("action") in ("REQUESTED", "RESUBMITTED")), None)
    return {u for u in (request.requested_by_user_id, last) if u}


def _assert_can_decide(principal, request: models.ApprovalRequest,
                       policy: models.OrgPolicy) -> None:
    reason = refusal_for(principal, request, policy)
    if reason is not None:
        raise NotAuthorized(reason)


# ── raising ─────────────────────────────────────────────────────────────────
def _entry(principal, action: str, note: Optional[str]) -> dict[str, Any]:
    return {"at": datetime.now(timezone.utc).isoformat(), "user_id": principal.user_id,
            "name": principal.name, "action": action, "note": note or None}


def open_request_for(session: Session, org: str, kind: ApprovalKind, subject_id: str,
                     line_id: Optional[str] = None) -> Optional[models.ApprovalRequest]:
    """The live request for this subject, if there is one."""
    stmt = select(models.ApprovalRequest).where(
        models.ApprovalRequest.organization_id == org,
        models.ApprovalRequest.kind == kind.value,
        models.ApprovalRequest.subject_id == subject_id,
        models.ApprovalRequest.status.in_([s.value for s in OPEN_APPROVAL_STATUSES]))
    if line_id is not None:
        stmt = stmt.where(models.ApprovalRequest.subject_line_id == line_id)
    return session.scalars(stmt.order_by(
        models.ApprovalRequest.requested_at.desc())).first()


def raise_request(
    session: Session, principal, *,
    kind: ApprovalKind,
    subject_id: str,
    subject: dict[str, Any],
    title: str,
    summary: str,
    required_authority: ApprovalAuthority = ApprovalAuthority.MANAGER,
    subject_line_id: Optional[str] = None,
    reason: Optional[str] = None,
    reason_code: Optional[str] = None,
    thresholds_version: str = "",
) -> models.ApprovalRequest:
    """Raise one request. Re-raising for the same subject reuses the open one.

    Reuse rather than duplicate: a salesperson pressing the button twice should
    not put two identical items in a manager's queue, and a manager should not
    have to work out which of them is live.
    """
    existing = open_request_for(session, principal.organization_id, kind, subject_id,
                                subject_line_id)
    if existing is not None:
        # A returned request that is being resubmitted goes back to pending with
        # the new facts; the thread keeps the whole exchange.
        existing.subject = subject
        existing.title = title[:255]
        existing.summary = summary[:1024]
        existing.thresholds_version = thresholds_version
        existing.reason = reason or existing.reason
        existing.reason_code = reason_code or existing.reason_code
        existing.required_authority = required_authority.value
        existing.status = ApprovalStatus.PENDING.value
        existing.thread = list(existing.thread or []) + [
            _entry(principal, "RESUBMITTED", reason)]
        session.flush()
        return existing

    row = models.ApprovalRequest(
        organization_id=principal.organization_id,
        kind=kind.value,
        status=ApprovalStatus.PENDING.value,
        required_authority=required_authority.value,
        subject_id=subject_id,
        subject_line_id=subject_line_id,
        subject=subject,
        title=title[:255],
        summary=summary[:1024],
        reason=(reason or None),
        reason_code=(reason_code or None),
        requested_by_user_id=principal.user_id,
        thread=[_entry(principal, "REQUESTED", reason)],
        thresholds_version=thresholds_version,
    )
    session.add(row)
    session.flush()
    log.info("approval raised org=%s kind=%s subject=%s authority=%s",
             principal.organization_id, kind.value, subject_id,
             required_authority.value)
    return row


def decide(session: Session, principal, request: models.ApprovalRequest,
           status: ApprovalStatus, note: Optional[str] = None) -> models.ApprovalRequest:
    """Approve, reject, or return a request for changes."""
    if request.organization_id != principal.organization_id:
        raise NotAuthorized("That request belongs to another organization")
    if status not in APPROVER_DECISIONS:
        raise ApprovalError(f"{status.value} is not an approver decision")
    if ApprovalStatus(request.status) not in OPEN_APPROVAL_STATUSES:
        raise ApprovalError(f"This request is already {request.status}")

    policy = get_policy(session, principal.organization_id)
    _assert_can_decide(principal, request, policy)
    if (status is ApprovalStatus.APPROVED
            and rationale_required(request)
            and not (note or "").strip()):
        # Enforced here and not only in the form. A rule that lives in the client
        # is a rule anything not the client ignores, which is the shape of most
        # of what this branch has been fixing.
        raise RationaleRequired(
            "Signing a price below what the item cost us needs a reason on the "
            "record. Say why this one is worth it.")

    request.status = status.value
    request.decided_by_user_id = principal.user_id
    request.decided_at = datetime.now(timezone.utc)
    request.decision_note = (note or None)
    request.thread = list(request.thread or []) + [_entry(principal, status.value, note)]
    session.flush()
    _audit(session, principal, request, audit.APPROVAL_DECIDED, status.value, note)

    if request.kind == ApprovalKind.DECISION_ESCALATION.value:
        _settle_escalated_decision(session, request, status)
    return request


def withdraw(session: Session, principal, request: models.ApprovalRequest,
             note: Optional[str] = None) -> models.ApprovalRequest:
    """The requester no longer needs it — typically they re-priced the line."""
    if request.organization_id != principal.organization_id:
        raise NotAuthorized("That request belongs to another organization")
    if ApprovalStatus(request.status) not in OPEN_APPROVAL_STATUSES:
        raise ApprovalError(f"This request is already {request.status}")
    if (request.requested_by_user_id != principal.user_id
            and principal.role is Role.SALESPERSON):
        raise NotAuthorized("Only the person who raised this can withdraw it")
    request.status = ApprovalStatus.WITHDRAWN.value
    request.decided_at = datetime.now(timezone.utc)
    request.thread = list(request.thread or []) + [_entry(principal, "WITHDRAWN", note)]
    session.flush()
    _audit(session, principal, request, audit.APPROVAL_WITHDRAWN,
           ApprovalStatus.WITHDRAWN.value, note)
    return request


def _audit(session: Session, principal, request: models.ApprovalRequest,
           action: str, outcome: str, note: Optional[str]) -> None:
    """Put this decision on the tenant's audit chain.

    The row itself is mutated on a decision and its ``thread`` is rewritten on
    every resubmit, so the *sequence* — raised, returned, re-raised, approved —
    was recoverable only from a JSON blob that the same code path overwrites.
    Appending here makes each step a linked entry that a later edit to the
    request cannot change.

    **What is deliberately not in it.** No price, no cost, no margin. §1: a
    predicate a caller can walk is the number it tests against, and
    ``below_cost`` is exactly such a predicate — but it is already on the
    request, already shown to the manager deciding, and carries no threshold to
    walk: it is a fact about a line that was recorded once, not an oracle
    answering a question about an input the caller supplies. The number that
    made it true stays in ``request.subject``, behind the role gate that
    already guards it. What this entry adds is *who signed, when, and whether
    they gave the reason the rule required* — which is the part that was
    unrecoverable.
    """
    audit.append(
        session, organization_id=request.organization_id, action=action,
        actor=principal, subject_type="APPROVAL_REQUEST",
        subject_id=request.approval_request_id,
        detail={
            "kind": request.kind,
            "outcome": outcome,
            "required_authority": request.required_authority,
            "requested_by_user_id": request.requested_by_user_id,
            "quote_or_decision_id": request.subject_id,
            "subject_line_id": request.subject_line_id,
            # Whether a rationale was *required* and whether one was given —
            # never the text, which can name a customer and belongs on the
            # request where the role gate already reaches it.
            "rationale_required": rationale_required(request),
            "rationale_given": bool((note or "").strip()),
            "thread_length": len(request.thread or []),
        })


def release_if_no_longer_needed(session: Session, principal, *, quote_id: str,
                                line_id: str, still_requires_approval: bool) -> None:
    """Close an open request whose line no longer needs one: re-priced back
    within policy, or a manager has recorded the cost nobody had.

    Without this, a manager who says "try ₹150" and gets ₹150 is left with the
    request sitting in their queue forever: open, unanswerable, and quietly
    training them to ignore the list. The salesperson did the thing that was
    asked; there is nothing left to approve.
    """
    if still_requires_approval:
        return
    request = open_request_for(session, principal.organization_id,
                               ApprovalKind.QUOTE_LINE_PRICE, quote_id, line_id)
    if request is None:
        return
    request.status = ApprovalStatus.WITHDRAWN.value
    request.decided_at = datetime.now(timezone.utc)
    request.thread = list(request.thread or []) + [
        _entry(principal, "WITHDRAWN", "Now within policy — approval no "
                                       "longer required")]
    session.flush()


def _settle_escalated_decision(session: Session, request: models.ApprovalRequest,
                               status: ApprovalStatus) -> None:
    """An escalated decision leaves ESCALATED when the escalation is answered.

    Approved means management endorsed acting on it; rejected means they did
    not, and it is dismissed with their note. Changes requested returns it to
    the salesperson's open queue rather than leaving it parked.
    """
    from .domain.enums import DecisionStatus

    decision = session.get(models.Decision, request.subject_id)
    if decision is None or decision.status != DecisionStatus.ESCALATED.value:
        return
    if status is ApprovalStatus.APPROVED:
        decision.status = DecisionStatus.ACTIONED.value
        # The second acceptance path. An escalated decision approved by
        # management is accepted just as surely as one actioned directly, and
        # the Outcome Tracker must not depend on which door it came through.
        # Same capture function as `DecisionRepository.record_human_action`;
        # the approver is the accepting human here.
        from .commercial.outcome_tracker import capture_on_accept

        capture_on_accept(session, decision,
                          accepted_by_user_id=request.decided_by_user_id)
    elif status is ApprovalStatus.REJECTED:
        decision.status = DecisionStatus.DISMISSED.value
        decision.override_reason = request.decision_note
    else:
        decision.status = DecisionStatus.OPEN.value


# ── the gate ────────────────────────────────────────────────────────────────
def quote_submission_block(session: Session, org: str, quote_id: str,
                           needs: Mapping[str, "ApprovalNeed"]) -> Optional[str]:
    """Why this quote may not be sent, or None if it may.

    ``needs`` is which of its lines need a signature as they stand now, from
    ``quote_service.approval_needs``; what is decided here is whether each has
    one. Handed in rather than worked out, for two reasons: this module holds no
    prices, and the quote list asks about every draft at once.

    Nothing here reads the snapshot trail. It used to be the trail this judged,
    with a second set of lines passed in for what the trail could not see, and
    the two disagreed in every direction: a line removed from the quote went on
    blocking it, and a line below the floor on screen went out because nobody
    had opened the drawer that records one.
    """
    return block_reason(unsigned_lines(session, org, quote_id, needs))


def unsigned_lines(session: Session, org: str, quote_id: str,
                   needs: Mapping[str, "ApprovalNeed"]) -> dict[str, str]:
    """The lines still waiting for a signature: line id to how to name it.

    Apart from the sentence because the screen needs to know *which*. It used to
    be told only that the quote was held, and worked out the lines for itself
    from the assessment — which knows a price needs signing and not that it has
    been signed, so a line went on asking for the approval it had just been
    given.
    """
    policy = get_policy(session, org)
    if not needs or not policy.require_approval_for_quotes:
        return {}

    asked = _last_asked(session, org, quote_id)
    unsigned: dict[str, str] = {}
    for need in needs.values():
        label = need.product_ref or need.line_id
        request = asked.get(need.line_id)
        if request is None or request.status != ApprovalStatus.APPROVED.value:
            unsigned[need.line_id] = label
        elif (moved := not_covered(request, need, policy)) is not None:
            unsigned[need.line_id] = f"{label} ({moved})"
    return unsigned


def waiting_lines(session: Session, org: str, quote_id: str,
                  needs: Mapping[str, "ApprovalNeed"]) -> set[str]:
    """The lines somebody is being asked to sign *as they now stand*.

    A request that is open is not always about the line any more: a price moved,
    or a cost was entered, after it was asked. Signing it would release nothing,
    so a screen that said "waiting on an answer" was waiting for one that could
    not help, with the button to ask again taken away.
    """
    policy = get_policy(session, org)
    asked = _last_asked(session, org, quote_id) if needs else {}
    return {need.line_id for need in needs.values()
            if (request := asked.get(need.line_id)) is not None
            and request.status == ApprovalStatus.PENDING.value
            and not_covered(request, need, policy) is None}


def _last_asked(session: Session, org: str, quote_id: str,
                ) -> dict[str, models.ApprovalRequest]:
    """The request that counts for each line of a quote: its latest."""
    return {
        (r.subject_line_id or ""): r
        for r in session.scalars(select(models.ApprovalRequest).where(
            models.ApprovalRequest.organization_id == org,
            models.ApprovalRequest.kind == ApprovalKind.QUOTE_LINE_PRICE.value,
            models.ApprovalRequest.subject_id == quote_id,
        ).order_by(models.ApprovalRequest.requested_at))
    }


def block_reason(unsigned: Mapping[str, str]) -> Optional[str]:
    """The refusal those lines amount to, or None where there are none."""
    if not unsigned:
        return None
    named = sorted(set(unsigned.values()))
    more = len(named) - 5
    return (f"{len(unsigned)} line(s) need approval before this quote can be "
            f"sent: {', '.join(named[:5])}{f' and {more} more' if more > 0 else ''}.")


def not_covered(request: models.ApprovalRequest, need: "ApprovalNeed",
                policy: models.OrgPolicy) -> Optional[str]:
    """What has moved since this approval was given, or None if it still stands.

    An approval is for a price on a quantity of an item at a cost, not for a
    line. Each of the four can be changed after the signature, and any of them
    changes what was signed:

    * a **lower price** is the obvious one, and a higher one is only better;
    * a different **item** under the same line is a different sale;
    * a different **quantity** is too — a price agreed for five hundred was
      agreed because it was five hundred;
    * a higher **cost** means the margin somebody accepted is no longer there,
      and one that is now unknown means nobody can say whether it is.

    A cost the **desk** typed is compared with what the desk had typed when it
    asked, and any difference counts. It is not enough to ask whether the cost
    the line is judged on rose: that is the higher of the desk's figure and the
    one on record (``approval_rule.judged_cost``), so typing upwards until the
    approval lapsed found the recorded cost exactly, on every line somebody had
    asked about. Changed at all is a question whose answer the desk already has.

    Below cost it also has to have been *asked* of the right person: a request a
    manager could answer does not become the owner's signature because the cost
    rose past the price afterwards.

    The words go to the desk, so they say only what the desk can already see.
    "The cost rose" is not one of those things; "the terms have changed" is.
    """
    subject = request.subject or {}
    price, signed_price = _money(need.price), _money(subject.get("quoted_unit_price"))
    if price is None or signed_price is None or price < signed_price:
        return "price changed since approval"
    if not _same_item(subject, need):
        return "item changed since approval"
    if _money(subject.get("qty")) != _money(need.qty):
        return "quantity changed since approval"
    desk = _money(need.desk_cost)
    if desk is not None and desk != _money(subject.get("desk_cost")):
        return "terms changed since approval"
    cost, signed_cost = _money(need.unit_cost), _money(subject.get("unit_cost"))
    if (cost is None) != (signed_cost is None) or (cost is not None and cost > signed_cost):
        return "terms changed since approval"
    if (authority_for(below_cost=need.below_cost, policy=policy) is ApprovalAuthority.OWNER
            and ApprovalAuthority(request.required_authority) is not ApprovalAuthority.OWNER):
        return "terms changed since approval"
    return None


def _same_item(subject: Mapping[str, Any], need: "ApprovalNeed") -> bool:
    """The item, by the platform's id where both sides have one, else the code.

    Either is enough. A code typed on the line can start resolving to a product
    when the next sync brings it in, and that is the same item it always was.
    """
    if need.product_id and subject.get("product_id") == need.product_id:
        return True
    ref = (subject.get("product_ref") or "").strip().casefold()
    return bool(ref) and ref == need.product_ref.strip().casefold()


def _money(value: Any) -> Optional[Decimal]:
    """A stored figure at the precision the tables keep, or None.

    ``subject`` is JSON, so its numbers went through a float on the way in; at
    four places the float and the ``Numeric(18, 4)`` it came from are equal
    again, and without that a price could fail to cover itself.
    """
    if value is None:
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.0001"))
    except (ArithmeticError, TypeError, ValueError):
        return None


# ── reading ─────────────────────────────────────────────────────────────────
def inbox(session: Session, principal, *, status: Optional[ApprovalStatus] = None,
          limit: int = 100) -> list[models.ApprovalRequest]:
    """What this person should be looking at.

    An approver sees the organization's queue — but only the requests their role
    can actually decide, because a list full of items you are not allowed to
    touch is worse than no list. A salesperson sees their own requests.
    """
    stmt = select(models.ApprovalRequest).where(
        models.ApprovalRequest.organization_id == principal.organization_id)
    if status is not None:
        stmt = stmt.where(models.ApprovalRequest.status == status.value)

    if principal.role is Role.SALESPERSON:
        stmt = stmt.where(
            models.ApprovalRequest.requested_by_user_id == principal.user_id)
    elif principal.role is Role.SALES_MANAGER:
        # Owner-authority requests stay out of a manager's actionable queue.
        stmt = stmt.where(
            (models.ApprovalRequest.required_authority
             == ApprovalAuthority.MANAGER.value)
            | (models.ApprovalRequest.requested_by_user_id == principal.user_id))

    return list(session.scalars(
        stmt.order_by(models.ApprovalRequest.requested_at.desc()).limit(limit)))


def pending_count(session: Session, principal) -> int:
    """How many open requests this principal can actually decide.

    "Can actually" includes the self-approval rule, which this used to ignore —
    so the badge counted a manager's own request as work waiting on them.
    """
    policy = get_policy(session, principal.organization_id)
    return sum(1 for r in inbox(session, principal, status=ApprovalStatus.PENDING)
               if refusal_for(principal, r, policy) is None)


# What a salesperson is told in place of the four cost-varying fields. One
# fixed authority label (never OWNER-vs-MANAGER, which is `below_cost`), no
# rationale flag, and a title/reason that state the fact the salesperson needs —
# this needs sign-off before it goes out — without the fact they must not have.
_SALES_AUTHORITY = "APPROVAL_REQUIRED"
_SALES_PENDING_TITLE = "Needs approval before it can go out"
_SALES_PENDING_REASON = "This is waiting on a manager or owner to decide"


def to_dict(request: models.ApprovalRequest, principal,
            policy: models.OrgPolicy,
            names: Optional[dict[str, str]] = None) -> dict:
    """Serialize a request. ``subject`` carries cost and margin, so a
    salesperson — including the one who raised it — does not receive it.

    Takes the principal and the policy rather than a bare role, because whether
    this request is decidable depends on who is asking and on
    ``allow_self_approval`` — see ``refusal_for``.
    """
    names = names or {}
    is_sales = principal.role is Role.SALESPERSON
    refusal = refusal_for(principal, request, policy)
    out: dict[str, Any] = {
        "approval_request_id": request.approval_request_id,
        "kind": request.kind,
        "status": request.status,
        "required_authority": request.required_authority,
        "subject_id": request.subject_id,
        "subject_line_id": request.subject_line_id,
        "title": request.title,
        "summary": request.summary,
        "reason": request.reason,
        "reason_code": request.reason_code,
        "requested_by": names.get(request.requested_by_user_id,
                                  request.requested_by_user_id),
        "requested_by_user_id": request.requested_by_user_id,
        # `clock.iso`, not a bare `isoformat()`: these columns are
        # `DateTime(timezone=True)` and SQLite drops the tzinfo, so the same field
        # went out as "…T16:46:31+00:00" from the POST and "…T16:46:31" from the
        # GET. The browser reads the offsetless one as local time, so an approval
        # raised at 10:16 pm IST rendered on `/approvals` as "4:46 pm" — five and
        # a half hours wrong, on an audit record, while the Quote Builder's own
        # "Saved 10:13 pm" on the adjacent screen was right.
        "requested_at": clock.iso(request.requested_at),
        "decided_by": (names.get(request.decided_by_user_id, request.decided_by_user_id)
                       if request.decided_by_user_id else None),
        "decided_at": clock.iso(request.decided_at),
        "decision_note": request.decision_note,
        "thread": request.thread or [],
        # Which margin policy judged this price. The column was always populated
        # and never served, so the one screen where "was this signed off under
        # the rules we had then?" is the whole question could not answer it.
        "thresholds_version": request.thresholds_version or None,
        "can_decide": refusal is None,
        # Whether the approve action must carry a note. The screen disables the
        # button until there is one rather than deriving the rule from the
        # authority field.
        "requires_rationale": rationale_required(request),
        # Why not, for the screen to render in place of the button it is not
        # offering. Absent when the action is available.
        "cannot_decide_reason": refusal,
        "is_open": ApprovalStatus(request.status) in OPEN_APPROVAL_STATUSES,
    }
    if not is_sales:
        out["subject"] = request.subject or {}
        return out

    # A salesperson raised this and can never decide it, so none of the fields
    # below tell them anything they can act on — but four of them tell them the
    # cost. `authority_for` escalates to OWNER *iff* the line is priced below
    # what the item cost us (`below_cost`), a boundary with no policy multiplier
    # in it. So `required_authority`, `requires_rationale` (= authority is
    # OWNER), `cannot_decide_reason` (which names "below what the item cost us"),
    # and `title` (the NEGATIVE_MARGIN vs below-floor exception title) each flip
    # exactly at `proposed_price == unit_cost`. A salesperson who walks the price
    # across that flip — every probe is inside the approvable region — bisects it
    # and recovers cost to the paisa. This is the same predicate-is-the-number
    # leak CLAUDE.md §1 records twice (MFLOOR, then NEGATIVE_MARGIN), and the
    # same fix `quote_service._project_exceptions` already makes on the quote
    # surface: collapse the cost-varying fields to one fixed value. The real
    # authority, rationale rule, reason and title survive for the approver roles
    # (is_sales False) that must act on them, and server-side enforcement is
    # unchanged — only the boundary the salesperson could read is removed.
    out["required_authority"] = _SALES_AUTHORITY
    out["requires_rationale"] = False
    out["cannot_decide_reason"] = _SALES_PENDING_REASON
    out["title"] = _SALES_PENDING_TITLE
    return out


def user_names(session: Session, org: str, ids: Iterable[str]) -> dict[str, str]:
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    # Scoped through the membership rather than through `users.organization_id`
    # — see `memberships.users_in`. An approver who also belongs to another
    # workspace would otherwise come back nameless on the thread they signed.
    from .memberships import users_in

    wanted = set(ids)
    return {u.user_id: u.name for u in users_in(session, org)
            if u.user_id in wanted}
