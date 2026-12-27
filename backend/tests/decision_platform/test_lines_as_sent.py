"""What a quote is worth is what the customer was last sent.

The snapshots are append-only and one is written per line per send, so "the last
snapshot of each line" kept a line the customer had asked to have dropped: a quote
sent at 2,50,000, trimmed to 50,000 and won, was a win of 2,50,000.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.commercial import quote_service
from app.domain import models

ORG = "org_pie"
DAY = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)


def _priced(session, minute: float, **lines: str) -> None:
    """The lines on the quote as one assessment recorded them."""
    for i, (line_id, value) in enumerate(lines.items()):
        session.add(models.QuoteDecision(
            organization_id=ORG, quote_id="q1", quote_line_id=line_id, quantity=1,
            line_revenue=Decimal(value), as_of=date(2026, 6, 1),
            created_at=DAY + timedelta(minutes=minute, milliseconds=i)))


def _document(session, minute: float, lines: int, *, revision: int = 1,
              state: str = "WRITTEN", already_existed: bool = False) -> None:
    session.add(models.QuoteDocument(
        organization_id=ORG, quote_id="q1", external_system="zoho",
        external_document_number=f"EST-{revision}", reference=f"QB-0001-r{revision}",
        line_count=lines, fingerprint="v2:x", revision=revision, channel="ERP",
        write_state=state, already_existed=already_existed,
        written_at=DAY + timedelta(minutes=minute, seconds=1)))


def _worth(session) -> dict[str, Decimal]:
    session.flush()
    rows = quote_service.lines_as_sent(session, ORG, ["q1"]).get("q1", [])
    return {r.quote_line_id: r.line_revenue for r in rows}


def test_a_line_dropped_before_the_last_send_is_not_counted(session):
    _priced(session, 0, L1="50000", L2="200000")
    _document(session, 0, 2)
    _priced(session, 10, L1="50000")
    _document(session, 10, 1, revision=2)
    assert _worth(session) == {"L1": 50000}


def test_a_price_tried_after_the_send_is_not_what_they_were_asked(session):
    _priced(session, 0, L1="50000")
    _document(session, 0, 1)
    _priced(session, 10, L1="45000", L2="9000")
    assert _worth(session) == {"L1": 50000}


def test_a_send_nobody_could_confirm_is_not_the_last_one(session):
    _priced(session, 0, L1="50000", L2="200000")
    _document(session, 0, 2)
    _priced(session, 10, L1="50000")
    _document(session, 10, 1, revision=2, state="UNVERIFIED")
    assert _worth(session) == {"L1": 50000, "L2": 200000}


def test_one_the_books_already_held_is_what_the_first_press_sent(session):
    """The reply was lost; the retry found the document that press had landed."""
    _priced(session, 0, L1="50000")
    _document(session, 0, 1, state="UNVERIFIED")
    _priced(session, 10, L1="48000")
    _document(session, 10, 1, already_existed=True)
    assert _worth(session) == {"L1": 50000}


def test_a_quote_from_before_sends_were_kept_is_its_latest_lines(session):
    _priced(session, 0, L1="50000", L2="200000")
    _priced(session, 10, L1="48000")
    assert _worth(session) == {"L1": 48000, "L2": 200000}


def test_nothing_recorded_is_absent_rather_than_nought(session):
    assert quote_service.lines_as_sent(session, ORG, ["q1", None, ""]) == {}
