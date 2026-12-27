"""Signal → Decision generation (spec §5, §13, §17).

For each latest signal per (type, subject): assemble permission-scoped context,
interpret via the AI layer (validated), finalize priority, and persist a Decision
— routed to the right role, one card per situation, and cost-guarded by a
context hash (unchanged context ⇒ no re-inference).

**One card per situation, not one per window.** A situation is ``(type,
subject)``: while a card for it is still live it is refreshed, whatever week it
was opened in. ``opportunities.py``, the deterministic producer, says the same
thing about a re-fold of an unchanged shelf — both producers write the same
table and a queue cannot mean two different things about what a second card
implies.

**And a situation that is over leaves the queue.** The signal table is
append-only, so the newest signal about a customer says they were quiet *when
it was raised* and goes on saying so after they order. ``generate`` takes what
the cycle's detector run judged clear and closes those cards — on that verdict
only, never on a signal's absence.
"""
from __future__ import annotations

import hashlib
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..ai.interpret import interpret
from ..ai.provider import AIProvider, select_provider
from ..trust import disclosure, rehydrate
from ..clock import aware
from ..clock import now as utc_now
from ..config import settings
from ..context.assembler import assemble_from_signal
from ..domain import models
from ..domain.enums import (
    CLOSED_DECISION_STATUSES,
    RESTRICTED_DECISION_TYPES,
    AiStatus,
    DecisionOrigin,
    DecisionStatus,
    DecisionType,
    PriorityBand,
    Role,
    SubjectEntityType,
)
from ..ai.telemetry import CallTelemetry
from ..commercial import ownership
from ..repositories import AiTelemetryRepository, DecisionRepository
from ..signals.config import SignalThresholds, load_thresholds


def _band(score: int) -> str:
    if score >= settings.PRIORITY_HIGH_AT:
        return PriorityBand.HIGH.value
    if score >= settings.PRIORITY_MEDIUM_AT:
        return PriorityBand.MEDIUM.value
    return PriorityBand.LOW.value


def _recipient_role(decision_type: str) -> Role:
    if DecisionType(decision_type) in RESTRICTED_DECISION_TYPES:
        return Role.SALES_MANAGER
    return Role.SALESPERSON


def _decision_key(org: str, dtype: str, subject_id: str, signal: models.Signal) -> str:
    """The key for a **new** card. See ``DecisionService.generate`` for why a
    situation that already has a live card never reaches this.

    The window bucket is what lets a situation somebody has already dealt with
    come back as a fresh card later rather than reopening the dismissed one. It
    is not, and never was, the test for "has this been decided already" — a
    detector that fires in two consecutive weeks is still one situation.
    """
    bucket = signal.detected_at.strftime("%Y-%W")  # open-window bucket (§17)
    blob = f"{org}|{dtype}|{subject_id}|{bucket}".encode()
    return "dk_" + hashlib.sha256(blob).hexdigest()[:16]


def reader_identity(provider_name: str, model: str) -> tuple[str, str, str]:
    """Who would write the narrative: provider, model, prompt version.

    Three facts rather than one because each moves independently and each
    changes the sentence a person reads — a different provider, the same
    provider on a different model, or the same model under a rewritten prompt.
    """
    return (provider_name or "", model or "", settings.PROMPT_VERSION)


def is_reusable(existing: Optional[models.Decision], context_hash: str,
                reader: tuple[str, str, str]) -> bool:
    """Whether a card's own reading can stand in place of a fresh inference.

    The cost guard: unchanged context ⇒ no re-inference. **Unchanged reader**
    belongs in it for the same reason unchanged context does, and leaving it out
    was a silent trap. An owner who stores a key, tests it, and switches the AI
    layer onto their own model sees nothing change anywhere — every open
    decision still carries the sentence the offline mock wrote, because the
    facts behind it did not move. The configuration screen says "Live", the
    cards say otherwise, and nothing in the product accounts for the difference.

    So a decision is reusable only if the same reader would produce it. Turning
    a provider on re-infers once, and `decisions/preflight.py` prices that run
    before it happens — which is the screen an owner already opens before
    pointing a live model at a real book.

    Nothing about the card's *status* belongs in it. Opening or answering a card
    changes neither what the model would be told nor who would be told, and
    asking for an open one bought the same sentence again on every sync for
    every card anybody had touched.
    """
    if existing is None:
        return False
    ai = existing.ai or {}
    if ai.get("context_hash") != context_hash:
        return False
    return (ai.get("provider"), ai.get("model"),
            ai.get("prompt_version")) == reader


def _is_news(card: models.Decision, signal: models.Signal) -> bool:
    """Whether a signal was raised after this card was last written."""
    return aware(signal.created_at) > aware(card.updated_at)


def standing_card(repo: DecisionRepository, org: str, signal: models.Signal,
                  ) -> tuple[Optional[models.Decision], list[models.Decision]]:
    """The card a signal belongs to, and any older live copies of it.

    The card this situation already has, whichever window opened it. Keying the
    lookup on the window instead — which is all ``get_by_key`` can answer — is
    what made an unchanged situation open a second card every ISO week and leave
    the first one sitting OPEN beside it: five standing situations came back as
    ten cards after a fortnight and fifteen after three weeks, all identical.

    ``get_by_key`` is still the fallback, and it covers the one case the subject
    lookup cannot see: a card already *closed* in this window. That row is
    refreshed in place and stays closed, so a dismissal is not undone by the
    next sync. Before it, a signal no newer than the last card's closing belongs
    to that card whatever window it is from — it is what the card was closed on,
    and a fresh card for it would report old news.
    """
    subject = (signal.signal_type, signal.subject_entity_id)
    live = repo.live_for_subject(*subject, origin=DecisionOrigin.SIGNAL.value)
    if live:
        return live[0], live[1:]
    last = repo.latest_for_subject(*subject, origin=DecisionOrigin.SIGNAL.value)
    if last is not None and not _is_news(last, signal):
        return last, []
    return repo.get_by_key(_decision_key(org, *subject, signal)), []


def _latest_signals(session: Session, org: str) -> list[models.Signal]:
    rows = session.scalars(
        select(models.Signal).where(models.Signal.organization_id == org)
        .order_by(models.Signal.created_at.desc())).all()
    latest: dict[tuple[str, str], models.Signal] = {}
    for s in rows:
        latest.setdefault((s.signal_type, s.subject_entity_id), s)
    return list(latest.values())


def follow_owner(session: Session, customer: models.Customer) -> None:
    """Put an account's live alerts in front of whoever owns it now.

    Called where an owner is typed, so a handover moves the work the same
    moment it moves the account rather than at the next sync. A quote reading is
    left where it is: it belongs to the person who asked for it.
    """
    owner = ownership.owner_of(session, customer)
    session.execute(
        update(models.Decision)
        .where(models.Decision.organization_id == customer.organization_id,
               models.Decision.origin == DecisionOrigin.SIGNAL.value,
               models.Decision.decision_type != DecisionType.QUOTE_CONTEXT.value,
               models.Decision.assigned_role == Role.SALESPERSON.value,
               models.Decision.subject_entity_type == SubjectEntityType.CUSTOMER.value,
               models.Decision.subject_entity_id == customer.customer_id,
               models.Decision.status.notin_(
                   sorted(s.value for s in CLOSED_DECISION_STATUSES)))
        .values(assigned_user_id=owner.user_id if owner else None))


class DecisionService:
    def __init__(self, session: Session, organization_id: str,
                 provider: Optional[AIProvider] = None,
                 thresholds: Optional[SignalThresholds] = None) -> None:
        self.s = session
        self.org = organization_id
        self.provider = provider or select_provider(session, organization_id)
        self.reader = reader_identity(getattr(self.provider, "name", ""),
                                      getattr(self.provider, "model", ""))
        self.th = thresholds or load_thresholds()
        self.repo = DecisionRepository(session, organization_id)
        self.telemetry = AiTelemetryRepository(session, organization_id)

    def _assigned_user(self, signal: models.Signal, role: Role) -> Optional[str]:
        if role is Role.SALESPERSON and signal.subject_entity_type == SubjectEntityType.CUSTOMER.value:
            cust = self.s.get(models.Customer, signal.subject_entity_id)
            if cust is None:
                return None
            # The effective owner, so a decision lands with whoever the account
            # was actually given to rather than with Zoho's last salesperson.
            owner = ownership.owner_of(self.s, cust)
            return owner.user_id if owner else None
        return None  # restricted/team decisions are not owned by a salesperson

    def _collapse(self, older: list[models.Decision]) -> int:
        """Close the extra cards a situation had already accumulated.

        One situation, one live card. Rows an earlier window opened for it are
        the same reading of the same numbers, and the newest is the one
        ``generate`` is about to refresh — so the rest are SUPERSEDED, which is
        the detector's verb for "a later card replaced this" and takes them off
        the queue without claiming anybody dealt with them.

        This runs on every generate rather than as a one-off repair because the
        rows it finds were created by the defect above it: a book synced weekly
        for a month is holding four copies of every standing situation, and a
        fix that only stops the fifth leaves the queue exactly as unusable as
        the person reported it.
        """
        for row in older:
            row.status = DecisionStatus.SUPERSEDED.value
            row.updated_at = utc_now()
        return len(older)

    def _resolve_cleared(self, cleared: dict[str, set[str]]) -> int:
        """Close the cards whose detector has just looked and found nothing.

        RESOLVED, the platform's verb, never DISMISSED — nobody dealt with
        these. An ESCALATED card is left: it is a question in front of an
        approver, and it is theirs to answer.
        """
        rows = self.s.scalars(select(models.Decision).where(
            models.Decision.organization_id == self.org,
            models.Decision.origin == DecisionOrigin.SIGNAL.value,
            models.Decision.decision_type.in_(sorted(cleared)),
            models.Decision.status.in_((DecisionStatus.OPEN.value,
                                        DecisionStatus.VIEWED.value))))
        closed = 0
        for row in rows:
            if row.subject_entity_id in cleared[row.decision_type]:
                row.status = DecisionStatus.RESOLVED.value
                row.updated_at = utc_now()
                closed += 1
        return closed

    def generate(self, detected: Optional[dict] = None) -> dict:
        """Refresh the queue from the latest signals. Returns what it did.

        ``detected`` is what ``run_detectors`` returned for this cycle. Without
        it nothing is closed: a caller that has not just looked, or whose
        detectors failed, has no standing to say a situation is over.
        """
        cleared = {name: set(ids) for name, ids
                   in ((detected or {}).get("cleared") or {}).items()}
        resolved = self._resolve_cleared(cleared)
        created = refreshed = skipped = superseded = 0
        # Counted separately from created/refreshed: a decision whose narrative
        # call failed still lands (with its deterministic signal), so the run
        # "succeeds" — but a summary that only says so reads as all-clear while
        # every provider call is bouncing off a bad key. The caller gets both.
        ai_failed = 0
        by_type: dict[str, int] = {}

        for signal in _latest_signals(self.s, self.org):
            dtype = signal.signal_type
            if signal.subject_entity_id in cleared.get(dtype, ()):
                continue  # from an earlier run; this one looked and it is over
            role = _recipient_role(dtype)
            bundle = assemble_from_signal(self.s, signal, role, self.th)
            existing, older = standing_card(self.repo, self.org, signal)
            superseded += self._collapse(older)
            # The platform closed this one itself, and the situation is back.
            if (existing is not None and _is_news(existing, signal)
                    and existing.status == DecisionStatus.RESOLVED.value):
                existing.status = DecisionStatus.OPEN.value

            # Before the skip below: who the account belongs to can change while
            # nothing about the situation has.
            if (existing is not None
                    and DecisionStatus(existing.status) not in CLOSED_DECISION_STATUSES):
                existing.assigned_user_id = self._assigned_user(signal, role)

            # cost control: unchanged context *and* unchanged reader ⇒ no
            # re-inference. See is_reusable for why the reader is
            # half of that test.
            if is_reusable(existing, bundle.context_hash(), self.reader):
                skipped += 1
                # a cache hit is still an AI-layer event worth counting (WS3)
                self.telemetry.record(CallTelemetry(
                    decision_type=dtype,
                    ai_status=(existing.ai or {}).get("status", AiStatus.PENDING.value),
                    provider=getattr(self.provider, "name", ""),
                    model=getattr(self.provider, "model", ""),
                    prompt_version=settings.PROMPT_VERSION,
                    context_hash=bundle.context_hash(),
                    subject_entity_id=signal.subject_entity_id,
                    recipient_role=role.value,
                ), cache_hit=True)
                continue

            result = interpret(bundle, self.provider, signal_type=dtype,
                               metrics=signal.metrics or {},
                               subject_label=bundle.subject_ref.get("label", ""))
            # The label above is a pseudonym. Names re-enter here, at the seam,
            # after interpretation and before anything is persisted or shown.
            rehydrate.result(result, bundle.display_names)
            # Telemetry first, and flushed, so the payload can name the call it
            # belongs to. The order used to be the other way round and the id
            # was passed as None — which left `model_payloads.ai_call_log_id`
            # a column that existed and was never populated, so "what did we
            # send on the call that failed" meant matching two tables on a
            # timestamp. `ai_call_log_id` is a Python-side default, so it is
            # None until the flush.
            call_log = self.telemetry.record(result.telemetry)
            if call_log is not None:
                self.s.flush()
            disclosure.log_result(
                self.s, organization_id=signal.organization_id,
                decision_type=dtype, result=result,
                ai_call_log_id=call_log.ai_call_log_id if call_log else None)
            if result.status is AiStatus.FAILED:
                ai_failed += 1
            base = max(0, min(100, int(signal.severity_base)))
            adj = result.priority_adjustment if result.status is AiStatus.OK else 0
            final = max(0, min(100, base + adj))

            ai_obj = result.to_ai_dict()
            ai_obj["context_hash"] = bundle.context_hash()
            ai_obj["redactions_applied"] = bundle.redactions_applied
            confidence = {"evidence_sufficiency": bundle.evidence_sufficiency.get("level"),
                          "reasons": bundle.evidence_sufficiency.get("reasons", [])}

            if existing is not None:
                d = existing
                refreshed += 1
            else:
                d = models.Decision(organization_id=self.org, decision_key=_decision_key(
                    self.org, dtype, signal.subject_entity_id, signal))
                self.repo.add(d)
                created += 1
            d.decision_type = dtype
            d.subject_entity_type = signal.subject_entity_type
            d.subject_entity_id = signal.subject_entity_id
            d.assigned_user_id = self._assigned_user(signal, role)
            d.assigned_role = role.value
            d.detected_at = signal.detected_at
            d.signal_ids = [signal.signal_id]
            d.evidence_refs = signal.evidence_refs or []
            d.ai = ai_obj
            d.priority_deterministic_base = base
            d.priority_ai_adjustment = adj
            d.priority_score = final
            d.priority_band = _band(final)
            d.confidence = confidence
            if existing is None:
                d.status = DecisionStatus.OPEN.value
            self.s.flush()
            by_type[dtype] = by_type.get(dtype, 0) + 1

        return {"organization_id": self.org, "created": created, "refreshed": refreshed,
                "skipped": skipped, "superseded": superseded, "resolved": resolved,
                "ai_failed": ai_failed, "by_type": by_type,
                "provider": getattr(self.provider, "name", ""),
                "model": getattr(self.provider, "model", "")}

