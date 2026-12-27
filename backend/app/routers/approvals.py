"""Approval requests — raise, review, decide.

The queue that "Escalate to management" always implied and never had. A
salesperson raises a request against a quote line they cannot authorize; a
manager or owner sees it, with the economics the salesperson never received,
and approves, rejects, or asks for a different price.

The request that matters most is not any endpoint here — it is
``quote_submission_block``, called from the endpoint that actually sends a
quote. This router is where a human resolves what that gate is waiting for.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status as http
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import approvals
from ..approvals import ApprovalError, NotAuthorized, RationaleRequired
from .. import quote_workspace
from ..authz import Principal, current_principal
from ..commercial.policy import load_for_org
from ..commercial.quote_service import assess_quote
from ..db import get_session
from ..domain import models
from ..domain.enums import (
    ApprovalKind,
    ApprovalStatus,
    QuoteOutcomeStatus,
)

router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])


def _names(session: Session, org: str, rows) -> dict[str, str]:
    return approvals.user_names(
        session, org,
        [r.requested_by_user_id for r in rows] + [r.decided_by_user_id for r in rows])


@router.get("")
def list_approvals(
    status_filter: Optional[ApprovalStatus] = Query(default=None, alias="status"),
    principal: Principal = Depends(current_principal),
    session: Session = Depends(get_session),
) -> dict:
    rows = approvals.inbox(session, principal, status=status_filter)
    names = _names(session, principal.organization_id, rows)
    policy = approvals.get_policy(session, principal.organization_id)
    return {
        "requests": [approvals.to_dict(r, principal, policy, names) for r in rows],
        "pending_for_me": approvals.pending_count(session, principal),
    }


@router.get("/{request_id}")
def get_approval(
    request_id: str,
    principal: Principal = Depends(current_principal),
    session: Session = Depends(get_session),
) -> dict:
    row = session.get(models.ApprovalRequest, request_id)
    if row is None or row.organization_id != principal.organization_id:
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Approval request not found")
    if (principal.role.value == "SALESPERSON"
            and row.requested_by_user_id != principal.user_id):
        raise HTTPException(http.HTTP_403_FORBIDDEN, "That request is not yours")
    names = _names(session, principal.organization_id, [row])
    policy = approvals.get_policy(session, principal.organization_id)
    return approvals.to_dict(row, principal, policy, names)


class RaiseQuoteApproval(BaseModel):
    """Ask for sign-off on one line of a saved quote, as it stands.

    ``proposed_price`` and ``qty`` are what the person asking had in front of
    them, not what is asked about: they are compared with the saved line and
    never used in its place. Everything else about the line is read from it.
    """

    quote_id: str
    line_id: str
    qty: Optional[Decimal] = None
    proposed_price: Optional[Decimal] = None
    reason_code: Optional[str] = None
    reason: Optional[str] = Field(default=None, max_length=2000)


@router.post("/quote-line", status_code=http.HTTP_201_CREATED)
def request_quote_line_approval(
    body: RaiseQuoteApproval,
    principal: Principal = Depends(current_principal),
    session: Session = Depends(get_session),
) -> dict:
    """Raise an approval for a quote line.

    **The line, and not the request, says what is being asked.** The economics
    were always re-derived here, because an approval whose numbers came from the
    requester is a request to approve whatever they typed — and the item, the
    customer and the price they were derived *from* still came from the body. So
    a request could name a healthy item at a healthy price under the id of a
    loss-making line, on a quote belonging to somebody else, and be signed.

    The person asking must be able to change the quote, which is the same rule
    as pricing it: an approval changes what may be sent.

    An unsaved form is refused. The request row keys on ``quote_id`` and
    outlives this call — a manager answers it later, and the gate reads it back
    against the quote — while a form's id is discarded the moment Save mints the
    quote's own. An approval pointing at an id that will not exist tomorrow is
    worse than being asked to press Save first.
    """
    org = principal.organization_id
    policy = approvals.get_policy(session, org)
    quote = quote_workspace.load(session, org, body.quote_id,
                                 user_id=principal.user_id)
    if quote is None:
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Quote not found")
    if not quote.saved:
        raise HTTPException(
            http.HTTP_409_CONFLICT,
            "This quote has not been saved yet, so an approval cannot be "
            "raised against it. Press Save quote first.")
    if not quote_workspace.may_edit(quote, user_id=principal.user_id,
                                    role=principal.role, policy=policy):
        raise HTTPException(
            http.HTTP_403_FORBIDDEN,
            "This quote is somebody else's. Ask its owner to raise the "
            "approval, or to hand the quote over to you.")
    line = next((ln for ln in quote.lines if ln.id == body.line_id), None)
    if line is None:
        raise HTTPException(http.HTTP_404_NOT_FOUND,
                            "That line is no longer on the quote.")
    if quote_workspace.awaits_an_item(line):
        raise HTTPException(
            http.HTTP_409_CONFLICT,
            "Choose the item for this line first. An approval is for a price "
            "on an item, and this line does not have one yet.")
    ask = quote_workspace.line_input(line)
    if ((body.proposed_price is not None and body.proposed_price != ask.proposed_price)
            or (body.qty is not None and body.qty != ask.qty)):
        # The reason they typed is about a price that is not on the line any
        # more — another tab, or a colleague. Asking about the new one under the
        # old reason puts words in their mouth.
        raise HTTPException(
            http.HTTP_409_CONFLICT,
            "This line has changed since you opened it. Reload the quote and "
            "ask again.")

    th = load_for_org(session, org)
    result = assess_quote(session, org, customer_ref=quote.customer_ref,
                          lines=[ask], th=th)
    intel = result.lines[0]

    if not intel.requires_approval:
        raise HTTPException(
            http.HTTP_400_BAD_REQUEST,
            "This price does not need approval — it is within policy.")

    econ = intel.economics
    below_cost = intel.below_cost
    authority = approvals.authority_for(below_cost=below_cost, policy=policy)

    subject = {
        "quote_id": quote.id,
        "customer": quote.customer,
        "customer_id": result.customer_id,
        "product_ref": ask.product_ref,
        "product_id": intel.product_id,
        "qty": float(intel.qty),
        "quantity_band": intel.band.label,
        "quoted_unit_price": (float(econ.quoted_unit_price)
                              if econ and econ.quoted_unit_price is not None else None),
        "unit_cost": (float(econ.unit_cost)
                      if econ and econ.unit_cost is not None else None),
        # A lower cost the desk entered, which the figures here are not based on.
        "cost_set_aside": (float(intel.cost_set_aside)
                           if intel.cost_set_aside is not None else None),
        # The cost here is one the desk typed. Without this it sat in front of
        # the person signing under "Landed cost", as if a bill said so.
        "cost_desk_only": intel.cost_desk_only,
        # What the desk had typed when it asked, for `approvals.not_covered`.
        "desk_cost": float(ask.desk_cost) if ask.desk_cost is not None else None,
        "margin": econ.margin if econ else None,
        "line_revenue": (float(econ.line_revenue)
                         if econ and econ.line_revenue is not None else None),
        "gross_profit": (float(econ.gross_profit)
                         if econ and econ.gross_profit is not None else None),
        "exceptions": [e.to_dict() for e in intel.exceptions],
        "references": [r.to_dict() for r in intel.references],
        "data_sufficiency": intel.data_sufficiency.value,
        "below_cost": below_cost,
    }

    blocking = [e for e in intel.exceptions if e.requires_approval]
    title = blocking[0].title if blocking else "Price approval"
    price = th.rate(econ.quoted_unit_price if econ else None, unknown="no rate")
    summary = (f"{ask.product_ref} · {float(intel.qty):g} units at {price} "
               f"for {quote.customer or 'no customer yet'}")

    row = approvals.raise_request(
        session, principal, kind=ApprovalKind.QUOTE_LINE_PRICE,
        subject_id=quote.id, subject_line_id=line.id, subject=subject,
        title=title, summary=summary, required_authority=authority,
        reason=body.reason, reason_code=body.reason_code,
        thresholds_version=th.version)
    return approvals.to_dict(row, principal, policy,
                             {principal.user_id: principal.name})


class DecideRequest(BaseModel):
    status: ApprovalStatus
    note: Optional[str] = Field(default=None, max_length=2000)


@router.post("/{request_id}/decide")
def decide_approval(
    request_id: str,
    body: DecideRequest,
    principal: Principal = Depends(current_principal),
    session: Session = Depends(get_session),
) -> dict:
    row = session.get(models.ApprovalRequest, request_id)
    if row is None or row.organization_id != principal.organization_id:
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Approval request not found")
    try:
        if body.status is ApprovalStatus.WITHDRAWN:
            approvals.withdraw(session, principal, row, body.note)
        else:
            approvals.decide(session, principal, row, body.status, body.note)
    except NotAuthorized as e:
        raise HTTPException(http.HTTP_403_FORBIDDEN, str(e)) from e
    except RationaleRequired as e:
        # A missing reason is a malformed request, not a conflict with the
        # request's state — the caller can fix it and retry as-is.
        raise HTTPException(http.HTTP_400_BAD_REQUEST, str(e)) from e
    except ApprovalError as e:
        raise HTTPException(http.HTTP_409_CONFLICT, str(e)) from e
    names = _names(session, principal.organization_id, [row])
    policy = approvals.get_policy(session, principal.organization_id)
    return approvals.to_dict(row, principal, policy, names)


@router.get("/quotes/{quote_id}/gate")
def quote_gate(
    quote_id: str,
    principal: Principal = Depends(current_principal),
    session: Session = Depends(get_session),
) -> dict:
    """Whether this quote may be sent, and what is holding it.

    The same function the send endpoint calls, exposed so the UI can show the
    state before someone presses a button that will fail. It is not the gate —
    it is a window onto it.

    ``load`` answers a foreign ``quote_id`` exactly as it answers an unknown one,
    and both read as nothing to approve here: whether a line needs approval is a
    fact about its margin, so another tenant's must never be told apart from an
    id that names nothing.
    """
    org = principal.organization_id
    quote = quote_workspace.load(session, org, quote_id, user_id=principal.user_id)
    unsigned = ({} if quote is None
                else quote_workspace.unsigned_lines(session, org, quote))
    blocked = approvals.block_reason(unsigned)
    rows = list(session.scalars(
        select(models.ApprovalRequest)
        .where(models.ApprovalRequest.organization_id == org,
               models.ApprovalRequest.subject_id == quote_id)
        .order_by(models.ApprovalRequest.requested_at)))
    names = _names(session, org, rows)
    policy = approvals.get_policy(session, org)
    outcome = session.scalar(
        select(models.QuoteOutcome)
        .where(models.QuoteOutcome.organization_id == org,
               models.QuoteOutcome.quote_id == quote_id))
    return {
        "quote_id": quote_id,
        "can_submit": blocked is None,
        "blocked_reason": blocked,
        # Which lines, so the screen marks those and not every line whose price
        # would need signing if nobody had signed it.
        "unsigned_line_ids": sorted(unsigned),
        # And which of those an open request would release if it were signed as
        # it was asked. Not every one that has an open request: the line may
        # have changed since.
        "waiting_line_ids": sorted(
            quote_workspace.waiting_lines(session, org, quote) if unsigned else ()),
        "outcome": outcome.status if outcome else QuoteOutcomeStatus.DRAFT.value,
        "requests": [approvals.to_dict(r, principal, policy, names) for r in rows],
        "policy": {
            "require_approval_for_quotes": policy.require_approval_for_quotes,
        },
    }
