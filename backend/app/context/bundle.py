"""The ContextBundle — the curated structured AI input (spec §7).

Compact by construction (facts + a signal summary, not raw dumps), permission
-scoped (redacted facts are absent), and self-describing (evidence sufficiency +
explicit unknowns). It also exposes the *allowed number set* — the numeric values
the AI is permitted to reference — which the validation gate uses to reject any
fabricated figure.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Optional

#: The two halves of the grounding contract live together deliberately: what a
#: bundle *permits* a model to say and how a number is *recognised* in prose have
#: to agree, and two regexes in two modules would eventually not. ``ai/contract``
#: imports this rather than owning a second copy.
#:
#: The word after a figure is part of it. Facts are supplied in plain units, so
#: "65,000 crore" about a fact of 65,000 is a different, invented number.
_NUMBER_RE = re.compile(
    r"([-−]?\d[\d,]*(?:\.\d+)?)"
    r"(?:(?:[\s-]*(crore|cr|lakh|lac|thousand|million|mn|billion|bn)s?|(k))\b)?",
    re.IGNORECASE)
_SCALES = {"crore": 1e7, "cr": 1e7, "lakh": 1e5, "lac": 1e5, "thousand": 1e3,
           "k": 1e3, "million": 1e6, "mn": 1e6, "billion": 1e9, "bn": 1e9}

DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def number_spans(text: str) -> list[tuple[float, int, int]]:
    """Every number a reader would see in a piece of text, and where it sits."""
    out: list[tuple[float, int, int]] = []
    for m in _NUMBER_RE.finditer(text or ""):
        value = float(m.group(1).replace(",", "").replace("−", "-"))
        scale = _SCALES[(m.group(2) or m.group(3)).lower()] if m.group(2) or m.group(3) else 1
        out.append((value * scale, m.start(), m.end()))
    return out


def numbers_in(text: str) -> list[float]:
    return [value for value, _start, _end in number_spans(text)]


def _words(label: str) -> set[str]:
    return set(re.split(r"[^a-z]+", label.lower()))


#: What marks a fact as a movement, whose sign is a direction and whose size
#: alone is how a person says it: "down 40%", not "up -40%".
_MOVEMENT = {"change", "delta", "trend", "drop", "gap", "deviation"}


@dataclass
class FactView:
    label: str
    value: Any
    unit: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {"label": self.label, "value": self.value, "unit": self.unit}


@dataclass
class SignalView:
    signal_id: str
    signal_type: str
    subject_entity_type: str
    subject_entity_id: str
    severity_base: int

    def to_dict(self) -> dict[str, Any]:
        return {"signal_id": self.signal_id, "signal_type": self.signal_type,
                "subject_entity_type": self.subject_entity_type,
                "subject_entity_id": self.subject_entity_id,
                "severity_base": self.severity_base}


@dataclass
class ContextBundle:
    decision_type: str
    organization_id: str
    subject_ref: dict[str, Any]
    recipient_role: str
    permitted_data_classes: list[str]
    redactions_applied: list[str]
    signals: list[SignalView]
    facts: list[FactView]
    evidence_sufficiency: dict[str, Any]      # {level, reasons}
    unknowns: list[dict[str, str]]
    policies: list[str]
    evidence_refs: list[dict[str, Any]]       # source records (for audit; not prompted)
    generated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    #: pseudonym → display name, for re-hydrating the model's output at the
    #: ``decisions/`` seam. Never enters ``to_prompt_json`` and never enters
    #: ``context_hash``: a renamed customer must not invalidate a cached
    #: interpretation whose *facts* are unchanged, and the whole point of the
    #: pseudonym is that this mapping does not leave the building.
    display_names: dict[str, str] = field(default_factory=dict)

    # ── derived ──────────────────────────────────────────────────────────────
    def fact_labels(self) -> set[str]:
        return {f.label for f in self.facts}

    def signal_ids(self) -> set[str]:
        return {s.signal_id for s in self.signals}

    def has_numeric_facts(self) -> bool:
        """Whether this bundle gives the model anything to quote.

        Read by the gate: a narrative with no figure in it is only a defect when
        a figure was available. A bundle carrying nothing but a subject label
        cannot be blamed for a wordy reading.
        """
        return any(not isinstance(f.value, bool) and isinstance(f.value, (int, float))
                   for f in self.facts)

    def allowed_numbers(self) -> set[float]:
        """Numeric values the AI may cite (raw and 2-dp rounding, plus the ×100
        percent form ONLY for fractional ratios). The ×100 form is deliberately
        withheld for values with magnitude > 1 (money, counts, days): otherwise a
        ₹430 fact would also 'ground' a fabricated ₹43,000, inflating a monetary
        claim 100×. A field named as a percentage is a ratio at any size, so
        1.5 is "150%". A ratio is not rounded to a whole number, which would ground
        "down 0%" on a fall of 35%.

        A value may be quoted without its sign, except a margin that is a level
        rather than a movement: "3%" said of a margin of -3% turns a loss into
        a profit.

        Two sources, and the split is the whole point:

        * **numeric fact values** — what the deterministic layer computed;
        * **the policy lines** — sentences this codebase *wrote*, from the
          configured thresholds, and put in front of the model. "Down 40%, past
          the 25% decline threshold" is a better sentence than "down 40%", and
          the 25 in it is as deterministic as the 40. Excluding them meant the
          gate rejected the model for quoting our own policy back at us, and a
          rejection degrades the decision to a template — so the rule as written
          made narratives worse without making any number less traceable.

        Free-text *fact values* are deliberately NOT harvested. "CNMG 120408-MP
        insert, box of 10" is data supplied by a customer or a catalogue, and
        letting its digits ground a financial claim is exactly the hole the live
        suite's adversarial fixtures exist to catch.
        """
        out: set[float] = set()
        for f in self.facts:
            v = f.value
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                continue
            fv = float(v)
            # include the value and its magnitude (a -0.4 ratio may be shown as "40%")
            words = _words(f.label)
            signed_only = "margin" in words and not words & _MOVEMENT
            for base in ((fv,) if signed_only else (fv, abs(fv))):
                out.update({base, round(base, 2)})
                if abs(base) <= 1 or "pct" in words:  # a ratio like 0.4 → "40%"
                    out.update({round(base * 100, 2), round(base * 100, 1)})
                else:
                    out.add(float(round(base)))
        for policy in self.policies:
            out.update(numbers_in(policy))
        return out

    def moves(self) -> list[tuple[float, int]]:
        """The size of every supplied movement, as it may be written, and which
        way it went: 1 for up, -1 for down."""
        out: list[tuple[float, int]] = []
        for f in self.facts:
            words = _words(f.label)
            if (isinstance(f.value, bool) or not isinstance(f.value, (int, float))
                    or not f.value or not words & {"change", "delta", "trend", "drop"}):
                continue
            way = 1 if f.value > 0 else -1
            if "drop" in words:       # a drop of 0.13 is a fall
                way = -way
            size = abs(float(f.value))
            out.append((size, way))
            if size <= 1 or "pct" in words:
                out.append((size * 100, way))
        return out

    def dates(self) -> set[str]:
        """The dates supplied as facts, which the AI may quote as given."""
        return {str(f.value)[:10] for f in self.facts
                if isinstance(f.value, (str, date)) and DATE_RE.match(str(f.value))}

    def context_hash(self) -> str:
        """Stable hash for idempotency — same inputs ⇒ skip re-inference.

        The signals enter it by **content**, never by id. A signal row is
        append-only and the detectors run on every sync, so the same unchanged
        situation arrives with a fresh uuid each time: hashing the id made this
        move on every single sync, the cost guard never once fired, and every
        open decision was re-interpreted — real provider spend for a narrative
        that could not differ. The reason is the one already written above
        ``display_names``: what the model is told is the facts, so what
        identifies a context is the facts.
        """
        blob = json.dumps({
            "type": self.decision_type, "subject": self.subject_ref,
            "role": self.recipient_role,
            "facts": sorted((f.label, f.value) for f in self.facts),
            "signals": sorted((s.signal_type, s.subject_entity_type,
                               s.subject_entity_id, s.severity_base)
                              for s in self.signals),
        }, sort_keys=True, default=str).encode()
        return "cx_" + hashlib.sha256(blob).hexdigest()[:12]

    def to_prompt_json(self) -> dict[str, Any]:
        """The compact structure sent to the model (no raw records, no evidence
        refs, no chain-of-thought)."""
        return {
            "decision_type": self.decision_type,
            "subject": self.subject_ref,
            "facts": [f.to_dict() for f in self.facts],
            "signals": [s.to_dict() for s in self.signals],
            "evidence_sufficiency": self.evidence_sufficiency,
            "unknowns": self.unknowns,
            "policies": self.policies,
        }

    def to_audit_dict(self) -> dict[str, Any]:
        d = self.to_prompt_json()
        d.update({
            "organization_id": self.organization_id,
            "recipient_role": self.recipient_role,
            "permitted_data_classes": self.permitted_data_classes,
            "redactions_applied": self.redactions_applied,
            "evidence_refs": self.evidence_refs,
            "context_hash": self.context_hash(),
            "generated_at": self.generated_at,
        })
        return d
