"""Structured AI output contract + deterministic validation gate (spec §15).

The AI must return strict JSON matching ``AIDecisionOutput``. The gate then
enforces, deterministically:
  1. schema validity,
  2. cited fact labels ⊆ context facts, cited signal ids ⊆ context signals,
  3. fact-grounding — every number in user-facing text must trace to a supplied
     fact value (no fabricated financials), every date to a supplied date, and
     a movement must be told the way it went,
  4. a withheld recommendation carries no action text,
  5. priority_adjustment clamped to bounds,
  6. specificity — a surfaced reading of a bundle that contained figures must
     quote at least one of them.
Any failure raises :class:`AIValidationError`; the caller falls back.

Check 6 is the newest and needs its reason stated. Grounding alone permits a
sentence that is true of every signal and useful for none — *"the deterministic
signal indicates a material change worth a look"* cites nothing, invents
nothing, and passes. Five decisions rendered five identical sentences that way.
A reading that names no figure is not a reading of the figures, so it is
rejected and the decision falls back to the deterministic template — which does
carry the numbers, and is therefore strictly more informative than the sentence
it replaced.

The trade-off is real and deliberate: a model writing "revenue has more than
halved" without digits is refused a perfectly good sentence. That is the right
side to err on here — the fallback still says what happened, and the alternative
is a gate that cannot tell interpretation from filler. ``metrics.health_band``
is where a prompt that trips this too often becomes visible.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from pydantic import BaseModel, Field, ValidationError

from ..config import settings
from ..context.bundle import DATE_RE, ContextBundle, number_spans
from ..context.bundle import numbers_in as _numbers_in
from ..domain.enums import AiFailureReason

# Scale factors a model plausibly confuses (ratio<->percent, and the ×100 money
# inflation the grounding set deliberately refuses to admit).
_SCALE_FACTORS = (100.0, 0.01, 1000.0, 0.001)

_UP = (r"(?P<up>up|rose|risen|ris(?:es|ing)|increas\w*|grew|grow\w*|climb\w*|gain\w*"
       r"|jump\w*|higher)")
_DOWN = (r"(?P<down>down|fell|fall\w*|drop\w*|declin\w*|decreas\w*|shrank|shrunk"
         r"|slipp\w*|lost|lower)")
_WAY = rf"\b(?:{_UP}|{_DOWN})\b"
_UNIT = r"\s*(?:%|per\s?cent\b|(?:percentage\s+)?points?\b|pp\b)?\s*"
_MONEY = r"\s*(?:₹|\$|Rs\.?\s*|INR\s*)?$"
#: A direction said *of* a figure: right before it, right after it, or before
#: "from A to B". Only these, because a sentence about cost and price has two
#: directions in it and the word nearest a figure is not always its own.
_SAID_BEFORE = re.compile(
    _WAY + r"(?:\s+(?:by|of|a|an|about|around|some|nearly|almost|roughly|just|over"
    r"|more|than|another|further))*" + _MONEY, re.IGNORECASE)
_SAID_AFTER = re.compile(
    _UNIT + r"(?:(?:revenue|price|cost|margin|volume)\s+)?" + _WAY, re.IGNORECASE)
_SAID_FROM = re.compile(_WAY + r"(?:\s+\w+ly)?\s+from" + _MONEY, re.IGNORECASE)
_TO = re.compile(_UNIT + r"to" + _MONEY, re.IGNORECASE)


class AIValidationError(ValueError):
    """A gate rejection.

    ``code`` is the stable legacy string (kept for backward compatibility);
    ``reason`` is the WS3 taxonomy member used for telemetry and ops metrics.
    """

    def __init__(self, code: str, detail: str,
                 reason: AiFailureReason = AiFailureReason.SCHEMA_INVALID) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.reason = reason


class AIDecisionOutput(BaseModel):
    should_surface: bool = True
    concise_title: str = Field(max_length=120)
    explanation: str = Field(max_length=1200)
    recommended_action: str = Field(default="", max_length=600)
    priority_adjustment: int = 0
    cannot_recommend_reliably: bool = False
    caveat: Optional[str] = Field(default=None, max_length=600)
    cited_fact_labels: list[str] = Field(default_factory=list)
    cited_signal_ids: list[str] = Field(default_factory=list)


def _grounded(value: float, allowed: set[float]) -> bool:
    for a in allowed:
        # 1% relative, with an absolute floor for figures large enough to have
        # been rounded: beside a ratio of 0.04 the floor would admit nought.
        tol = max(0.05 if abs(a) >= 1 else 0.0, abs(a) * 0.01)
        if abs(value - a) <= tol:
            return True
    return False


def _is_scale_error(value: float, allowed: set[float]) -> bool:
    """True when an ungrounded number is a supplied fact off by a scale factor.

    Distinguishing this from an arbitrary fabrication matters operationally: a
    scale error points at the prompt (units/percent framing), a fabrication
    points at the model or a too-thin fact set. Either way it is still rejected.
    """
    for f in _SCALE_FACTORS:
        if _grounded(value * f, allowed):
            return True
    return False


def _told_the_wrong_way(text: str, bundle: ContextBundle) -> Optional[float]:
    """A figure the text says went up when it went down, or the reverse."""
    moves = bundle.moves()
    spans = number_spans(text)
    for i, (value, start, end) in enumerate(spans):
        said = _SAID_BEFORE.search(text, 0, start) or _SAID_AFTER.match(text, end)
        if said:
            way = 1 if said["up"] else -1
            real = {w for size, w in moves if _grounded(abs(value), {size})}
            if real and way not in real:
                return value
        said = _SAID_FROM.search(text, 0, start)
        if said and i + 1 < len(spans):
            to, to_start, _ = spans[i + 1]
            if (_TO.fullmatch(text, end, to_start) and to != value
                    and (to > value) != bool(said["up"])):
                return to
    return None


def validate_output(raw: str, bundle: ContextBundle,
                    corrections: list[AiFailureReason] | None = None) -> AIDecisionOutput:
    """Validate a raw model response against the supplied context.

    ``corrections`` (optional, mutated in place) collects the deterministic
    repairs applied to an otherwise-usable output, so telemetry can report them.
    """
    noted = corrections if corrections is not None else []

    # 1) schema
    try:
        data = json.loads(raw)
        out = AIDecisionOutput.model_validate(data)
    except (json.JSONDecodeError, ValidationError, TypeError) as e:
        raise AIValidationError("malformed_output", str(e)[:200],
                                AiFailureReason.SCHEMA_INVALID)

    # 5) clamp priority (never trust the model's bound) — repaired, and recorded
    bound = settings.AI_PRIORITY_ADJUST_BOUND
    raw_adj = int(out.priority_adjustment)
    out.priority_adjustment = max(-bound, min(bound, raw_adj))
    if out.priority_adjustment != raw_adj:
        noted.append(AiFailureReason.PRIORITY_OUT_OF_RANGE)

    # 2) subset checks
    bad_facts = [c for c in out.cited_fact_labels if c not in bundle.fact_labels()]
    if bad_facts:
        raise AIValidationError("cited_fact_not_in_context", f"{bad_facts}",
                                AiFailureReason.UNKNOWN_FACT_LABEL)
    bad_sigs = [c for c in out.cited_signal_ids if c not in bundle.signal_ids()]
    if bad_sigs:
        raise AIValidationError("cited_signal_not_in_context", f"{bad_sigs}",
                                AiFailureReason.UNKNOWN_SIGNAL_ID)

    # 4) withheld ⇒ no asserted action/recommendation — repaired, and recorded
    if out.cannot_recommend_reliably:
        if out.recommended_action:
            noted.append(AiFailureReason.ACTION_TEXT_ON_WITHHELD)
        out.recommended_action = ""

    # 3) fact-grounding — no fabricated numbers in user-facing text
    allowed = bundle.allowed_numbers()
    text = " ".join(filter(None, [out.concise_title, out.explanation,
                                  out.recommended_action, out.caveat]))
    unknown_dates = sorted(set(DATE_RE.findall(text)) - bundle.dates())
    if unknown_dates:
        raise AIValidationError("ungrounded_number",
                                f"{unknown_dates[0]} not a supplied date",
                                AiFailureReason.UNGROUNDED_NUMBER)
    # A supplied date is one fact, not the three numbers written in it.
    text = DATE_RE.sub(" ", text)
    cited = _numbers_in(text)
    for n in cited:
        if not _grounded(n, allowed):
            scale = _is_scale_error(n, allowed)
            raise AIValidationError(
                "ungrounded_number",
                f"{n} {'is a supplied fact at the wrong scale' if scale else 'not traceable to a supplied fact'}",
                AiFailureReason.SCALE_VIOLATION if scale else AiFailureReason.UNGROUNDED_NUMBER)

    wrong_way = _told_the_wrong_way(text, bundle)
    if wrong_way is not None:
        raise AIValidationError("ungrounded_number",
                                f"{wrong_way} is said to have moved the other way",
                                AiFailureReason.UNGROUNDED_NUMBER)

    # 6) specificity — a surfaced reading of numeric facts must contain a number
    if out.should_surface and not out.cannot_recommend_reliably \
            and bundle.has_numeric_facts() and not cited:
        raise AIValidationError(
            "unspecific_narrative",
            "no supplied figure appears in the text",
            AiFailureReason.NO_GROUNDED_FIGURE)
    return out
