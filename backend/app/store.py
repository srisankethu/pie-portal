"""The quote being worked on, and the mutations the desk performs on it.

A ``Quote`` is a list of ``Line``s built from a pasted RFQ. Each line carries
the pie-parser resolution plus the Zoho-derived commercial facts, and derives
its own status (the design's READY / NEEDS ATTENTION / NOT IN BOOKS / NO PRICE
/ UNRESOLVED … states). Economics (cost, margin, below-floor) are computed here
but only serialized for a management principal — the sales client never receives
them.

**Where a quote lives.** In ``quote_drafts``, through ``quote_workspace`` —
loaded into these dataclasses for a request and written back at the end of
it. It used to live in a process-wide dict on this module, which gave every
restart a clean slate, every browser one draft of its own, and nobody a list
of what the desk was working on. This module is deliberately database-free —
it imports pricing, the engine and the books adapter, and nothing else — so
the row-to-dataclass half is ``quote_workspace``'s, and ``to_state`` /
``from_state`` below are the contract between them.
"""
from __future__ import annotations

import csv
import hashlib
import itertools
import json
import math
import re
import uuid
from dataclasses import asdict, dataclass, field, fields
from typing import TYPE_CHECKING, Any, Callable, Dict, List, NamedTuple, Optional

from . import clock, pricing
from .identity.matchers import normalize_sku
from .pie_service import Bands, Candidate, Resolution, pie_service
from .ingestion.errors import (SourceUnavailable, SourceWriteRefused,
                               SourceWriteUnknown)
from .zoho import (
    DETAIL_KEYS,
    ZohoService,
)

if TYPE_CHECKING:
    from .company import SalesTax

_REL_LABELS = {
    "EXACT": "EXACT", "TECH": "TECH EQUIV", "COMPAT": "COMPATIBLE",
    "POSSIBLE": "POSSIBLE", "AMBIGUOUS": "AMBIGUOUS", "INCOMPATIBLE": "INCOMPATIBLE",
    "UNRESOLVED": "UNRESOLVED", "INSUFF": "INSUFF. INFO", "PIE_DOWN": "PIE OFFLINE",
    "NONE": "—",
}

#: Line ids. Unique within a process, and made unique across restarts by the
#: random tail ``_line_id`` appends: a line is keyed by ``QuoteDecision`` and
#: ``ApprovalRequest`` rows for as long as the quote lives, which is now longer
#: than the process that minted it.
_ids = itertools.count(1)


def _line_id() -> str:
    return f"l{next(_ids)}-{uuid.uuid4().hex[:6]}"


def sales_tax_rate() -> float:
    """The headline sales-tax rate applied to a quote subtotal.

    A single blended rate is a simplification, and an honest one only while a
    deployment sells one tax treatment: Indian GST splits by HSN and by whether
    the buyer is in-state, EU VAT varies by member state, and US sales tax
    varies by county. What matters here is that the rate is *configuration* —
    the previous literal ``0.18`` made this quote screen an Indian screen in a
    way no amount of currency plumbing would have fixed. It is each company's
    own (``company.sales_tax``, which this deployment-wide one stands behind),
    because sign-up lets companies of several countries share a deployment.

    Line-level tax from the ERP supersedes this wherever it is available: a
    line resolved to an item whose books state a rate is taxed at that rate,
    and this is the fallback for a line that has none — a pasted RFQ before any
    ERP has seen it, or an item nobody has set a rate against.

    That sentence was false when it was first written, and is kept in the
    present tense now that it is true. There was no line-level tax anywhere in
    the backend: no ``tax_amount``, no ``tax_percentage``, no ``item_tax``. The
    whole tax system was this constant times the subtotal, while
    ``zoho_books_service`` sent no tax field on the estimate and let Zoho price
    each line from its own item settings — so the screen and the document the
    customer received disagreed on any item off the default rate, and the
    docstring claiming otherwise is what stopped anybody looking.

    ``Quote.to_dict`` reports how many lines this fallback was applied to. A
    docstring is not a control; the count is.
    """
    from .config import settings
    return settings.SALES_TAX_RATE


def sales_tax_label() -> str:
    """What the buyer's jurisdiction calls that tax — GST, VAT, Sales Tax."""
    from .config import settings
    return settings.SALES_TAX_LABEL


#: Words a buyer puts next to a number to mean "this many of them".
#:
#: Load-bearing twice over. They let a quantity be read out of "- 100 nos" and
#: "100 nos CNMG…", and — where one is present and *not* consumed — they are the
#: evidence that a quantity was stated and this parser failed to read it. That
#: second use is why the list is deliberately short: a word here that also occurs
#: inside a tool description would flag good lines, and a flag that is usually
#: wrong is one people learn to click through.
_UNIT_WORDS = r"(?:no['’]s|nos?|no\.|numbers|pcs?|pieces?|units?|ea|each|qty|quantity)"

#: The two unit words that are *only* ever quantity keywords.
#:
#: `pc`, `no` and `ea` all appear inside ordinary product prose — `WMT PC
#: 805M`, `INSERT NO WIPER` — so they are only evidence of a quantity when
#: they sit against a number or end the line. `qty` and `quantity` carry no
#: such risk: they occur in 0 of the 6,717 corpus rows, and a person who
#: types one is talking about a count and nothing else.
_QTY_KEYWORD = r"(?:qty|quantity)"

#: The unit words long enough that they are never a token in a description.
#:
#: This is `_UNIT_WORDS` minus the abbreviations that collide with product
#: prose: bare `pc` (`WMT PC 805M`), bare `no` and `no.` (`INSERT NO WIPER`),
#: bare `ea`, and the singulars. Only these may be read as a unit when they
#: come *before* the number — `- nos 100 required` — because that position is
#: exactly where `PC 805M` would otherwise be misread. Measured: 0 of the
#: 6,717 corpus rows match in that position.
_UNIT_STRONG = r"(?:nos|pcs|pieces|units|each|qty|quantity)"

#: Words that count packages. How many pieces are in one is not on the line, so
#: a number against one is a quantity stated and not readable: "2 boxes" is not
#: two inserts. 0 of the 6,717 corpus rows carry one after a number.
#:
#: A dozen is the exception, because it is twelve and nothing else: `_DOZEN`
#: rewrites "2 dozen" to "24 nos" before anything is read. What is left for the
#: word here is "half dozen" and "1/2 doz".
_PACK_WORDS = (r"(?:box(?:es)?|pkts?|packs?|packets?|sets?|pairs?|cartons?|ctns?"
               r"|doz(?:en)?s?)")
_PACK_QTY = re.compile(r"(?<![\w./,])(?:\d{1,6}(?:[./]\d+)?[\s-]*|(?:half|an?)\s+)"
                       rf"{_PACK_WORDS}(?!\w)|\bdoz(?:en)?\b", re.IGNORECASE)
_DOZEN = re.compile(rf"(?<![\w.,/-])(\d{{1,3}})\s*doz(?:en)?s?\b\.?"
                    rf"(?:\s*{_UNIT_WORDS}(?![A-Za-z]))?", re.IGNORECASE)

#: A list marker a person typed to number their enquiry — "1." or "2)" — or the
#: bullet they typed instead.
#:
#: Stripped before anything reads a quantity, and it must never be read *as* one:
#: the review's own example is `1. CNMG 120408-MP insert - 100 nos`, where taking
#: the marker as the quantity would quote one of a hundred and look deliberate.
#: The leading-quantity rule below cannot make that mistake because it requires a
#: unit word, which a list marker never has.
_LIST_MARKER = re.compile(r"^(?:[-*•·–—]\s+)?(?:\(?\d{1,2}[.)]\s+)?")

#: How many digits a bare, space-separated trailing number may have and still be
#: read as a quantity.
#:
#: Four, because an insert code is six — `DNMG 150608`, `CNMG 120408`. The old
#: rule matched any trailing number after whitespace, so `DNMG 150608` came back
#: as code `DNMG` at a quantity of a hundred and fifty thousand: the code mangled
#: and the quantity invented, from a line a buyer would call perfectly ordinary.
#: A comma, an `x`, a dash or a `qty` keyword is explicit enough to lift the
#: bound; bare whitespace is not.
#:
#: A *unit word* is not, either, and that correction is the point of this note.
#: The bound used to be lifted by the mere presence of one, on the reasoning
#: that a unit word makes the number unambiguous — but the unit sits *after* the
#: number, so it says nothing about which digits were meant. `DNMG 150608 nos`
#: therefore came back as code `DNMG` at 150,608: exactly the defect this
#: constant was introduced to stop, re-entering through the door held open for
#: it. The bound now travels with the separator, and only an explicit one lifts
#: it — `DNMG 150608 - 250000 nos` is still a quarter-million pieces.
_BARE_QTY_DIGITS = 4

#: A whole number written with digit-group commas, Western or Indian: `1,500`,
#: `1,00,000`. The last group always has three digits, which is what keeps the
#: catalogue's European decimals — `R0,5`, `4,45` — out of it.
_GROUPED = r"\d{1,3}(?:,\d{2,3})*,\d{3}(?!\d)"

#: A number that may be a quantity: grouped, plain, or `10.00`, which is how a
#: spreadsheet formats ten. Six digits at most, however explicit the separator:
#: seven is an item number, and `2001174, 2045826` was read as two million of the
#: first item.
_COUNT = rf"(?:{_GROUPED}|\d{{1,6}}(?:\.0{{1,2}})?)"

#: The unit word after a number. The closing lookahead is load-bearing: without it
#: the alternation matches a *prefix* of the next token, so `2001174 nos` read
#: `no` as the unit and left `s` as the product code — a quantity of two million
#: of a code one character long, out of a line naming one part. And `qty` is a
#: unit only where no number follows it, or `CNMG 432 qty 10` is 432 pieces.
_UNIT = rf"[\s-]*(?!{_QTY_KEYWORD}[\s.:-]*\d){_UNIT_WORDS}(?![A-Za-z])"

#: A number with a unit word against it — the strongest evidence a line carries,
#: so where there is one no other number is read as the quantity. `10 nos @ 450`,
#: `10 nos GST 18` and `10 nos for Unit 2` were orders for 450, 18 and 2, because
#: the bare-trailing-number rule ran over a line that had already said ten.
#:
#: The separator is captured because it decides how long the number may be
#: (`_BARE_QTY_DIGITS`). A comma is one unless it sits inside a short number,
#: where it is grouping or a decimal: `1,500 nos` is not 500 and `R0,5 nos` is
#: not five.
_STATED_QTY = re.compile(
    r"(?P<sep>^|(?:(?<!\d),|(?<=\d{4}),|[(\t:=/–—-]|\bx)\s*|\s+)"
    rf"(?P<key>{_QTY_KEYWORD}[\s.:-]*)?(?P<qty>{_COUNT}){_UNIT}\.?", re.IGNORECASE)

#: Two numbers joined into one quantity: `10-20 nos`, `10 x 5 nos`, `10+5 nos`.
#: Which of them was meant, or what they come to, is the customer's to say.
_JOINED_QTY = re.compile(
    rf"(?<![\w.,/-])(?P<a>{_COUNT})(?P<op>\s*(?:[-–—/+x*&]|\b(?:to|or|and)\b)\s*)"
    rf"(?P<b>{_COUNT}){_UNIT}", re.IGNORECASE)

#: An item number standing on its own: seven digits or more, which no quantity,
#: size or ISO designation has.
_ITEM_NUMBER = re.compile(r"(?<![\w.,/-])\d{7,10}(?![\w/]|[.,-]\d)")
_ENDS_THE_CODE = re.compile(rf"(?:\d{{7,10}}|\b{_QTY_KEYWORD})[\s.:–—-]*$", re.IGNORECASE)

#: One with another number straight after it — `2001174 10 450`, `2001174 10 pis`
#: — which is not in the code and has to be explained. A size does that for
#: itself, and so does a catalogue number printed in groups, `44 315 525`.
_ITEM_THEN_NUMBER = re.compile(
    r"(?<![\w.,/-])\d{7,10}[\s,:;–—-]+(?!\d{2,3}(?:\s\d{3}){2})(\d[\d.,/+x*–-]*)(?!\S)"
    r"(?!\s*(?:mm|cm|inch|in|deg|x|d|fl|teeth|series)[a-z]*\b)", re.IGNORECASE)

#: The tax classification of the goods. An invoice column rather than part of a
#: request, and by its shape alone an item number or a very large order.
#: Chapter 82 is tools, 8466 their holders, 68 abrasives.
_HSN = re.compile(r"82\d\d|8466|680[45]|(?:68|73|81|82|84|85|90)\d{4}(?:\d\d)?")
_HSN_CLAUSE = re.compile(r"\(?\bHSN(?:\s?/\s?SAC)?(?:\s?code)?[\s.:#-]{0,3}\d{4,8}\b\)?",
                         re.IGNORECASE)

#: A rate or a tax written after the quantity: `@ 450/-`, `Rs 450`, `GST 18%`.
#: Taken off the item, never off the reason a person is asked to look.
_RATE_CLAUSE = re.compile(r"(?:@\s*(?:rs\.?|inr|₹)?|₹|\b(?:rs\.?|inr|mrp|rate|price|gst)\b)"
                          r"[\s.:@]*\d[\d,.]*(?:\s*/-|\s*%)?", re.IGNORECASE)

#: Words that own the bare number after them, so that it is not a count.
_OWNS_NUMBER = frozenset("@ rs rs. inr ₹ mrp rate price gst po no no. rev unit plant "
                         "dia page of".split())

#: Tried in order, strongest evidence first, and the bare-number rule last
#: because it is the only one that guesses. Each names its quantity `qty` and the
#: rest of the line `code`. A number with a unit word against it never gets here:
#: `_STATED_QTY` has answered.
_QTY_PATTERNS = (
    # "<code>, 100"  ·  "<code>, x100" — a comma is a deliberate separator.
    # The comma is a separator when it is followed by whitespace, or when what
    # precedes it is not a digit. `digit,digit` with nothing between them is a
    # European decimal, and reading it as a quantity cost both halves of the
    # line: `ENDMILL HARL 5FL 8x8x40x87 R0,5` came back as code `...R0` at a
    # quantity of 5 — a 0.5 mm corner radius turned into an order for five of a
    # product that is not the one asked for, and one that collides with a
    # genuine `R0`. 790 catalogue rows carry a decimal comma; this rule was
    # truncating every one that ended in it.
    re.compile(rf"^(?P<code>.*?)\s*,(?:\s+|(?<=\D,))\s*x?\s*(?P<qty>{_COUNT})\s*$",
               re.IGNORECASE),
    # "<code> x100"  ·  "<code>x100"
    re.compile(rf"^(?P<code>.*?)\s*\bx\s*(?P<qty>{_COUNT})\s*$", re.IGNORECASE),
    # "<code> qty 100" — the keyword standing in for the unit word.
    re.compile(r"^(?P<code>.*?)[\s,\t:\u2013\u2014-]+(?:qty|quantity)[\s.:-]*"
               rf"(?P<qty>{_COUNT})\s*[.]?$", re.IGNORECASE),
    # "qty 25 <code>"  ·  "qty: 25 of <code>"
    re.compile(rf"^(?:qty|quantity)[\s.:-]*(?P<qty>{_COUNT})(?![\d.,-])"
               r"[\s.:–—-]*(?:of\s+)?(?P<code>.+)$", re.IGNORECASE),
    # "10 x <code>"  ·  "5 off <code>" — leading, and what follows must be a code:
    # a letter, or an item number's worth of digits. `10 x 25 x 75` is a size.
    re.compile(r"^(?P<qty>\d{1,4})\s*(?:x|off)\s+(?P<code>(?:[A-Za-z]|\d{5}).*)$",
               re.IGNORECASE),
    # "<item number> 1,500"  ·  "<item number>:10" — an item number is the one
    # code that says where it ends, so less has to separate it from its count.
    re.compile(rf"^(?P<code>.*(?<![\w.,/-])\d{{7,10}})(?:\s+[–—-]?|\s*:)\s*"
               rf"(?P<qty>{_GROUPED}|\d{{1,{_BARE_QTY_DIGITS}}})\s*$"),
    # "<code>  100" — bare, and bounded. Last on purpose.
    re.compile(rf"^(?P<code>.*?)[\s\t]+(?P<qty>\d{{1,{_BARE_QTY_DIGITS}}})\s*$"),
)
_TIMES_QTY, _BARE_QTY = _QTY_PATTERNS[1], _QTY_PATTERNS[-1]

#: A bare number in front of the item: `10 2001174`, `50 CNMG 120408`. A number
#: that sizes the word after it — `20 MM BUTTON INSERT` — is not one.
_LEADING_QTY = re.compile(
    r"^(?P<qty>\d{1,4})(?P<dash>\s*[-–—])?\s+(?P<code>\d{7,10}"
    r"|(?!(?:mm|cm|inch|in|deg|fl|teeth|series)[a-z]*\b)[A-Za-z].*\d.*)$", re.IGNORECASE)

#: What a column of a pasted table holds, by its heading. First match wins, so
#: "Unit price" is a price and "Qty (nos)" is the quantity. ``skip`` is what a
#: quotation does not read from the customer: a rate, a tax, a classification.
_COLUMN_ROLES = tuple((role, re.compile(rx, re.IGNORECASE)) for role, rx in (
    ("qty", r"\b(?:qty|qnty|quantity)\b"),
    ("skip", r"\b(?:hsn|sac|rate|price|amount|amt|value|total|mrp|disc\w*|gst|igst|tax"
             r"|date|deliver\w*)\b"),
    ("unit", r"^(?:uom|units?|u/m|per)\b"),
    ("serial", r"^(?:s[rl]?[.\s/]*no\b|s[rl]\b|#|no\b|line\b|pos\b)"),
    ("item", r"\b(?:item|material|part|code|mm|cat\w*|sku|product|desc\w*|particulars?"
             r"|spec\w*|size|tool)\b"),
))


class _Reading(NamedTuple):
    """What one line of an enquiry was read as."""

    code: str
    qty: int = 1
    #: Why a person has to check it. Non-empty is what flags the line.
    doubt: str = ""
    #: True when ``qty`` is a bare number that stood in front of the item, which
    #: may number the line instead. ``_settle_leads`` decides that against the
    #: lines around it.
    leads: bool = False


def _unread(code: str, why: str = "") -> _Reading:
    """A quantity was meant and could not be read. One, and flagged."""
    return _Reading(code, 1, "quantity not read from this line — assumed 1. "
                    f"{why}{' ' if why else ''}Check it against what the customer wrote.")


def _unsure(code: str, qty: int, why: str, leads: bool = False) -> _Reading:
    """A quantity was read, and something else on the line argues with it."""
    return _Reading(code, qty, f"quantity {qty} — {why}. "
                    "Check it against what the customer wrote.", leads)


def _count(text: str) -> Optional[int]:
    """The quantity ``text`` writes — `10`, `1,500`, `10.00` — or None.

    Zero is not one, and reading it costs the code. `END MILL W4N1 12x12x26x83
    R2,0` is a 2.0 mm corner radius written with a European decimal comma; the
    comma rule read `,0` as an order of zero, clamped it to one, and handed on
    `…R2` — a *different product*, and one that collides with a genuine `R2`.
    Twenty catalogue rows are written that way.

    It also silently discarded a real quantity: because a pattern had matched,
    `250000 nos ENDMILL … Rad 1,0` never reached the rule that reads the 250000,
    so a quarter-million piece line travelled as one. None lets it.
    """
    if not re.fullmatch(_COUNT, text):
        return None
    return int(text.replace(",", "").partition(".")[0]) or None


def _tidy(code: str) -> str:
    """The code without the punctuation that joined it to its quantity, or the
    line's own number in front of an item number."""
    code = re.sub(r"^\d{1,4}\s+(?=\d{7,10}(?!\S))", "", code)
    code = re.sub(r"[\s,:=–—/(-]+$", "", code)
    code = re.sub(rf"[\s,:–—-]*\b{_UNIT_WORDS}[\s.]*$", "", code, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", code).strip()


def _without(body: str, m: "re.Match[str]") -> str:
    """``body`` less a quantity nobody can read, so the item in it can still be
    found — unless that takes the only number with it, which may be its size."""
    rest = f"{_tidy(body[:m.start()])} {body[m.end():].strip()}".strip()
    return rest if re.search(r"\d", rest) else body


def _read_line(body: str) -> _Reading:
    """One line of prose: the item, the quantity, and whether to trust it."""
    body = _DOZEN.sub(lambda m: f"{int(m[1]) * 12} nos", body.replace("×", "x"))
    body = _HSN_CLAUSE.sub("", body).strip()

    # What no single number on the line answers. Each of these used to come back
    # as whichever number a pattern reached first, unflagged: 5 for "10 x 5 nos",
    # 20 for "10-20 nos", 1 for "2 boxes", and one line for two items.
    if pack := _PACK_QTY.search(body):
        return _unread(_without(body, pack), f"It says “{pack[0]}”, and not how many "
                                             "pieces that is.")
    for m in _JOINED_QTY.finditer(body):
        lo, hi, op = _count(m["a"]), _count(m["b"]), m["op"]
        # A dash is a range where it runs upward and the first number is not the
        # end of the code: `CNMG 432 - 500 nos` is five hundred. An `x` is a
        # multiplication only of a number small enough to be a pack.
        if "." in m["a"] or (op.strip() in "xX" and len(m["a"]) > 3):
            continue
        if op.strip() in "-–—" and not (lo and hi and lo < hi and (
                op.strip() == op or _ENDS_THE_CODE.search(body[:m.start()]))):
            continue
        return _unread(_without(body, m), f"It says “{m[0].strip()}”.")
    if len({n for n in _ITEM_NUMBER.findall(body) if not _HSN.fullmatch(n)}) > 1:
        return _unread(body, "It names more than one item number.")

    stated = [m for m in _STATED_QTY.finditer(body) if _count(m["qty"]) and not (
        # Bare whitespace does not say where the code ended: `_BARE_QTY_DIGITS`.
        m["sep"].isspace() and not m["key"] and re.fullmatch(r"\d{5,}", m["qty"]))]
    if len(stated) > 1:
        return _unread(body, "It states more than one quantity.")
    if stated:
        m = stated[0]
        qty, before = _count(m["qty"]), _tidy(body[:m.start()])
        after = body[m.end():].strip()
        if after and not before:          # "100 nos <code>"  ·  "100 nos of <code>"
            read = _Reading(re.sub(r"^[\s.:]*(?:of\s+)?", "", after, flags=re.IGNORECASE), qty)
        elif not after.strip(",;."):      # "<code> - 100 nos"
            read = _Reading(before, qty)
        elif not any(ch.isalnum() for ch in after):       # "(100 nos)"  ·  "100 nos?"
            read = _unsure(before, qty, f"written as “{body[m.start():].strip()}”")
        else:
            # The quantity is not in doubt; what follows it is. `urgent` is a
            # courtesy, `with 0.4 radius` is the order, and nothing here can tell
            # them apart — so the words stay with the item and a person looks.
            rest = _RATE_CLAUSE.sub("", after).strip(" \t,+-")
            read = _unsure(f"{before} {rest}".strip(), qty,
                           f"the line also says “{after}”")
        if any(ch.isalnum() for ch in read.code):
            loose = _ITEM_THEN_NUMBER.search(read.code)
            return _unsure(read.code, qty, f"{loose[1]} is on the line too") if loose else read

    for pattern in _QTY_PATTERNS:
        m = pattern.match(body)
        qty = _count(m["qty"]) if m and any(ch.isalnum() for ch in m["code"]) else None
        if not qty:
            continue
        code, last = _tidy(m["code"]), m["code"].split()[-1].lower()
        # The two shapes where the number may be the item's own. `10 x 10 x 25 x
        # 75` and `drill 8.5 x 100` are sizes until somebody says otherwise, and
        # so is the only number in `End mill dia 12`; `x100`, closed up, is how a
        # count is written. Four digits on their own are as likely a grade: `CNMG
        # 120408-PM 4325` is one insert in grade 4325.
        if (pattern is _TIMES_QTY and body[m.start("qty") - 1].isspace()
                and re.fullmatch(r"\d{1,3}|\d+[.,]\d+", last)):
            return _unread(body, f"{m['qty']} could be a size or the quantity.")
        if pattern is _BARE_QTY and (
                last in _OWNS_NUMBER or not re.search(r"\d", code)
                or re.fullmatch(r"\d{1,4}|\d+[.,]\d+", last)
                or (len(m["qty"]) == _BARE_QTY_DIGITS and not _ITEM_NUMBER.search(code))):
            return _unread(body, f"{m['qty']} could be something other than the quantity.")
        if loose := _ITEM_THEN_NUMBER.search(code):
            return _unread(body, f"Both {loose[1]} and {m['qty']} are on it.")
        return _Reading(code, qty)

    if m := _LEADING_QTY.match(body):
        code, qty = m["code"], int(m["qty"])
        if qty and code.isdigit() and not m["dash"]:
            return _Reading(code, qty, leads=True)
        if qty:
            return _unsure(code, qty, "the number in front could be the line's or the item's",
                           leads=True)

    if loose := _ITEM_THEN_NUMBER.search(body):
        return _unread(body, f"{loose[1]} is on it and was not understood.")
    # No quantity found. A unit word left in the line says one was
    # meant — but only where it is *doing the work of a unit*, and the
    # test for that is adjacency to a number, not position in the line.
    #
    # `\d\s*{unit}\b` — the unit sits against a number, anywhere in the
    # line: `- 100 nos urgent`, `(100 nos)`, `100 nos TN2000`, and
    # `2001174nos` with no space at all. The last of those is why the
    # digit is inside the pattern rather than a `\b` in front of it: a
    # `\b` needs a boundary before the word and there is none between a
    # digit and a letter, so that shape used to default silently to 1.
    #
    # The separator between number and unit is `[\s.-]*`, not a space:
    # `100-nos` is how plenty of people write it, and a hyphen there
    # cost the flag entirely.
    #
    # `\b{strong}[\s.-]*\d` — the unit can also come *first*:
    # `- nos 100 required`. Only the long forms are allowed to, because
    # that position is precisely where `WMT PC 805M` sits, so bare `pc`,
    # `no` and `ea` are excluded from this arm and only this one.
    #
    # `\b{unit}\W*$` — or the unit stands at the end with no number at
    # all: `insert, nos`. A marker with nothing to attach to is exactly
    # the case a human has to read. The trailing run is `\W*` rather
    # than an enumerated punctuation class, because the enumeration kept
    # being wrong by one character — `(nos)`, `nos?`, `nos —` and
    # WhatsApp's `*nos*` each defeated a list that did not name them,
    # and `\W*` cannot swallow a digit, so it stays specific.
    #
    # `\bqty|quantity\b` — and the explicit keyword counts wherever it
    # appears, because unlike `nos` or `pc` it is never a grade token or
    # an English word in a description: it occurs in 0 of the 6,717
    # corpus rows. `CNMG 120408-MP - qty to be confirmed` is the
    # customer saying the number is not settled, which is the strongest
    # evidence there is that a person must supply it — and adjacency
    # alone would miss it, since there is no digit to be adjacent to.
    #
    # What neither arm matches is a unit word that is merely *present*,
    # which the previous rule (a bare search) treated as evidence. It
    # read the grade token in `WMT PC 805M MOULDED INSERTS` as `pcs` and
    # the English in `DOV-LOK PCD MINI TIP INSERT NO WIPER` as a count —
    # ten real catalogue rows blocked for a unit that was not one, and a
    # flag that fires on ordinary descriptions is one people learn to
    # click through.
    #
    # Measured, not reasoned about: over all 6,717 corpus rows in three
    # shapes this flags none where the bare search flagged ten, and it
    # holds every quantity-bearing shape an adversarial pass could
    # construct. An earlier attempt anchored to the end of the line
    # alone; it cleared the false flags and lost the flag on `- 100 nos
    # urgent`, which is a hundred pieces quoted as one, in silence.
    if re.search(rf"(?:\b{_QTY_KEYWORD}\b"
                 rf"|\d[\s.-]*{_UNIT_WORDS}\b"
                 rf"|\b{_UNIT_STRONG}[\s.-]*\d"
                 rf"|\b{_UNIT_WORDS}\W*$)", body, re.IGNORECASE):
        return _unread(body)
    return _Reading(re.sub(r"\s{2,}", " ", body.rstrip(",").strip()))


def _cells(line: str, sep: str) -> List[str]:
    """``line``'s columns split on ``sep``, or [] where that gives fewer than two."""
    if sep not in line or len(line) > 2000:
        return []
    try:
        cells = (next(csv.reader([line], delimiter=sep)) if sep in ",;"
                 else line.strip("\r\n").split(sep))
    except csv.Error:
        return []
    cells = [c.strip().strip('"').strip() for c in cells]
    return cells if sum(map(bool, cells)) > 1 else []


def _column_roles(cells: List[str], prose: bool = False) -> List[str]:
    """What each column holds, where ``cells`` is a header row; otherwise [].

    A header names columns, so it carries no digits, and it has to name an item
    or a quantity and one other thing known here. A heading nobody listed is read
    as part of the item: "Remarks" can hold half the requirement.
    """
    if any(len(c) > 40 or re.search(r"\d", c) for c in cells):
        return []
    roles = [next((role for role, rx in _COLUMN_ROLES if rx.search(c)), "text") for c in cells]
    known = [r for r in roles if r != "text"]
    if not {"qty", "item"} & set(known) or len(known) < 2 or roles.count("qty") > 1:
        return []
    # "Please quote price, quantity and delivery" is a sentence: words set off by
    # a comma and a space are headings only where every one of them is.
    return [] if prose and (len(known) < len(roles)
                            or any(len(c.split()) > 2 for c in cells)) else roles


def _read_under_header(cells: List[str], roles: List[str]) -> Optional[_Reading]:
    """One row read by its table's header, or None where the header does not fit it."""
    # A quantity of seven digits or more is an item or a tariff number, so the
    # columns are not the ones the header names.
    if any(cells[len(roles):]) or any(
            (role == "serial" and len(c) > 6)
            or (role in ("qty", "unit") and re.fullmatch(r"\d{7,}", c))
            for c, role in zip(cells, roles)):
        return None
    text = [c for c, role in zip(cells, roles) if c and role in ("item", "text")]
    # SAP numbers its lines `00010` in a column headed "Item", beside the material.
    if len(text) > 1 and re.fullmatch(r"0*\d{1,4}", text[0]):
        text = text[1:]
    if not text:
        return None
    code = " ".join(text)
    stated = " ".join(c for want in ("qty", "unit") for c, role in zip(cells, roles)
                      if c and role == want)
    if "qty" not in roles or not stated:
        return _unread(code, "The table gives no quantity for it.")
    m = re.fullmatch(rf"({_COUNT})(?:[\s-]*{_UNIT_WORDS}\.?)*",
                     _DOZEN.sub(lambda m: f"{int(m[1]) * 12} nos", stated), re.IGNORECASE)
    qty = _count(m[1]) if m else None
    return (_Reading(code, qty) if qty
            else _unread(code, f"The quantity column says “{stated}”."))


def _kind(cell: str) -> str:
    """What one cell of a row with no header can be."""
    for kind, rx in (
            ("blank", r"[-–—?.]*|tb[acd]|n\.?/?a\.?|nil"),
            ("stated", rf"{_COUNT}[\s-]*{_UNIT_WORDS}\.?"),
            ("pack", rf"(?:{_COUNT}[\s-]*)?{_PACK_WORDS}\.?"),
            ("unit", rf"{_UNIT_WORDS}\.?"),
            ("hsn", _HSN.pattern),
            ("item", r"\d{7,10}"),
            ("number", rf"{_GROUPED}|\d{{1,6}}"),
            # A price, a percentage or a date: the customer's own columns.
            ("money", r"(?:@|₹|rs\.?|inr)\s*[\d,.]+(?:/-)?|[\d,]+\.\d\d|[\d,.]+\s*(?:/-|%)"
                      r"|\d{1,2}([-/.])\d{1,2}\1\d{2,4}")):
        if re.fullmatch(rx, cell, re.IGNORECASE):
            return kind
    return "text"


def _read_table_row(cells: List[str]) -> Optional[_Reading]:
    """One row of a table with no header, or None where no cell names an item.

    The rule used to be "the last number on the line", which in the order a
    purchase system writes — item, quantity, rate, amount — is the rate or the
    amount: `2001174⇥10⇥450` was an order for 450, EXACT and ready to send.

    The number against a unit is the quantity wherever it sits. Without one it is
    the first whole number after the item, because that is the order; and where a
    second one follows, the line is flagged, because `item, rate, quantity` is
    written too and nothing in the row says which this is. A rate that keeps its
    decimals (`450.00`) says so itself.
    """
    row: List[str] = []
    for c in cells:                       # "10 | Nos" is one fact in two cells
        if row and _kind(c) in ("unit", "pack") and re.fullmatch(_COUNT, row[-1]):
            row[-1] += f" {c}"
        else:
            row.append(c)
    row = [_DOZEN.sub(lambda m: f"{int(m[1]) * 12} nos", c) for c in row]
    kinds = [_kind(c) for c in row]
    if "item" not in kinds:
        # `120408 | 10` is a shorter code, or a tariff number that is the only one.
        # `CNMG | 120408 | TN2000` is an ISO size in a column of its own.
        numeric = "text" not in kinds
        for i, c in enumerate(row):
            code = numeric and kinds[i] in ("number", "hsn") and re.fullmatch(r"\d{5,}", c)
            size = (i and kinds[i] == "number" and re.fullmatch(r"\d{6}", c)
                    and kinds[i - 1] == "text" and not re.search(r"\d", row[i - 1]))
            if code or size:
                kinds[i] = "text"
                break
    named = [i for i, k in enumerate(kinds) if k in ("item", "text")]
    if not named:
        return None
    first = kinds.index("item") if "item" in kinds else named[0]
    stated = [i for i, k in enumerate(kinds) if k == "stated" and _STATED_QTY.match(row[i])]
    if any(kinds[i] == "text" and _STATED_QTY.search(row[i]) for i in named):
        # `CNMG 120408 - 10 nos | 450`: the prose holds the quantity, and the
        # numbers beside it are the customer's.
        return _read_line(" ".join(row[i] for i in named))
    numbers = [i for i, k in enumerate(kinds) if k == "number" and _count(row[i])]
    leading, after = [i for i in numbers if i < first], [i for i in numbers if i > first]
    at = stated[0] if stated else after[0] if after else len(row)
    # `8.5` beside a description is its size. After the quantity, or beside an item
    # number, it is a rate written without its last decimal.
    named = [i for i in named if not (re.fullmatch(r"\d+[.,]\d+", row[i])
                                      and (kinds[first] == "item" or i > at))]
    # A number before the quantity with words after it is a column of sizes.
    sizes = [i for i in range(first + 1, min(at, named[-1])) if i not in named
             and kinds[i] in ("number", "money")]
    code = " ".join(row[i] for i in sorted(named + sizes))

    if kinds.count("item") > 1:
        return _unread(" ".join(row), "It names more than one item number.")
    if "pack" in kinds:
        return _unread(code, f"It says “{row[kinds.index('pack')]}”, and not how many "
                             "pieces that is.")
    if len(stated) > 1:
        return _unread(code, "It states more than one quantity.")
    if stated:
        qty = _count(_STATED_QTY.match(row[at])["qty"])
        spare = [row[i] for i in after if i < at and i not in sizes]
        return _unsure(code, qty, f"{spare[0]} is on the line too") if spare else _Reading(code, qty)
    if after:
        if not any(ch.isdigit() for i in named for ch in row[i]) and (
                len(after) > 1 or "money" in kinds[first:at]):
            # `Drill | 10 | 75 | 5`: the text gives no size, so any of them may.
            return _unread(" ".join(row), "The numbers beside it may be sizes.")
        qty = _count(row[at])
        if "blank" in kinds[first:at]:
            # `2001174 | | 450`: the quantity's own column may be the empty one.
            return _unread(code, f"{row[at]} may be the quantity, but the column before "
                                 "it is empty.")
        if len(after) > 1:
            return _unsure(code, qty, f"{row[after[1]]} could be the quantity instead")
        if re.fullmatch(r"\d{5,}", row[at]):
            return _unsure(code, qty, "that is a long number to stand on its own")
        return _Reading(code, qty)
    if leading:
        qty = _count(row[leading[-1]])
        if len(leading) > 1:
            return _unsure(code, qty, f"{row[leading[0]]} is on the line too")
        return _Reading(code, qty, leads=True)
    if whole := [c for i, c in enumerate(row) if i not in sizes and _count(c)
                 and kinds[i] in ("money", "hsn")]:
        return _unread(code, f"{whole[0]} may be the quantity, and may be another column.")
    # `2001174 | TBC` says there is a quantity to come; an empty cell says nothing.
    said = "unit" in kinds or any(k == "blank" and row[i] for i, k in enumerate(kinds))
    return _unread(code) if said else _Reading(code)


def _table_cells(body: str) -> List[str]:
    """``body``'s cells where it is a table row on its own evidence, else [].

    A tab or a pipe is a column boundary and nothing else. A comma or a semicolon
    is ordinary punctuation, so it is one only where nothing follows it with a
    space and an item number stands alone between two of them.
    """
    for sep in "\t|":
        if cells := _cells(body, sep):
            return cells
    for sep in ";,":
        cells = [] if re.search(rf"{sep}\s", body) else _cells(body, sep)
        if any(re.fullmatch(r"\d{7,10}", c) for c in cells):
            return cells
    return []


def _settle_leads(reads: List[_Reading], numbers: List[Optional[int]]) -> List[_Reading]:
    """Tell a quantity in front of the item from the line's own number.

    `10 2001174` is ten of an item. `1 2001174` above `2 2561455` above `3
    2045826` is a numbered list, and nothing on any one of those lines says so —
    only the count running down them does. A run from one with nothing else to
    read is a list of bare codes, one each. Any other run could be either.

    ``numbers`` is the number each line starts with, whatever it was read as, so
    a line with a blank quantity is not read as ordering its own line number.
    """
    out, start = list(reads), 0
    for i in range(1, len(reads) + 1):
        if i < len(reads) and None not in (numbers[i], numbers[i - 1]) \
                and numbers[i] == numbers[i - 1] + 1:
            continue
        run, begun = reads[start:i], numbers[start]
        plain = begun == 1 and len(run) > 2 and all(r.leads for r in run)
        for j in range(start, i) if len(run) > 1 else ():
            if reads[j].leads:
                out[j] = _Reading(reads[j].code) if plain else _unread(
                    reads[j].code, f"{numbers[j]} could be the line's number or the quantity.")
        start = i
    return out


def _split_rfq(text: str) -> List[Dict[str, Any]]:
    """Split pasted RFQ text into (raw, code, qty) rows.

    Accepts ``code, qty`` / ``code  qty`` / ``code xNN`` / ``code - NN nos`` /
    ``NN nos code`` / bare ``code``, and a table's rows, with its header or
    without one. Every non-empty line comes back as a row, a header included.

    **A quantity that was stated and not read is flagged, never defaulted.** The
    original rule matched only a trailing bare number, so every one of these came
    back as one unit, silently:

        CNMG 120408 TN2000 - 100 nos
        CNMG 120408-MP insert 100 nos
        100 nos CNMG 120408 TN2000

    Priced end to end that is a quotation out by a factor of a hundred, and it
    also picks the wrong quantity band, which is what decides the margin floor a
    manager signs against. Three of the five shapes a reviewer tried failed.

    **Nor is one read past a number that argues with it.** The rule that replaced
    that one still took the last number on the line, so the rate column of a
    pasted table became the quantity, `1,500 nos` became 500, and `10-20 nos`
    became 20 — each on a line reading EXACT and ready to send. A number is read
    as the quantity where the line says it is one; where another could be, the
    likelier is proposed and the line is flagged, and where neither is likelier
    it is one and flagged.

    A bare code still means one, because pasting a column of codes is a
    documented and common way to use this screen and flagging all of it would
    make the feature unusable. What is flagged is the middle case: a line
    carrying a unit word this parser did not turn into a quantity. The unit word
    is the evidence that a number was meant, so failing to find it is a gap to
    report rather than a default to take — `CLAUDE.md` §1, absence of evidence is
    not a pass.

    A flagged row travels as ``proposed`` with a ``reading``, which is the
    machinery a model-read line already uses: status ``CONFIRM READING``,
    technical, so ``blockers`` stops the estimate until a person clears it one
    line at a time. ``Line.reading``'s docstring named "a quantity implied" as an
    example from the beginning; this is the path that finally produces one.
    """
    raws: List[str] = []
    reads: List[_Reading] = []
    header: List[str] = []                # the roles of the table's columns
    header_sep = ""
    for line in (text or "").splitlines():
        raw = line.strip()
        if not raw:
            continue
        raws.append(raw)

        for sep in "\t|;,":
            if roles := _column_roles(_cells(line, sep), bool(re.search(r"[;,]\s", line))):
                header, header_sep = roles, sep
                reads.append(_Reading(raw, 1, "the headings of a table, not an item. "
                                              "Remove this line"))
                break
        else:
            body = _LIST_MARKER.sub("", raw).strip() or raw
            cells = _cells(line, header_sep) if header else []
            read = _read_under_header(cells, header) if cells else None
            if read is None and (cells := _table_cells(body)):
                read = _read_table_row(cells)
            reads.append(read or _read_line(body))

    numbers = [int(m[1]) if (m := re.match(r"(\d{1,4})[\s|;,]", raw)) else None for raw in raws]
    rows: List[Dict[str, Any]] = []
    for raw, read in zip(raws, _settle_leads(reads, numbers)):
        row: Dict[str, Any] = {"raw": raw, "code": read.code, "qty": read.qty}
        if read.doubt:
            row["proposed"] = True
            row["reading"] = read.doubt
        rows.append(row)
    return rows


def _identity_candidate(res: Resolution) -> Optional[str]:
    """The record the engine proposed as this line's identity, if it did.

    Narrow on purpose. It is only the unconfirmed cross-namespace proposal —
    "this customer's code is probably MM# X, confirm it" — which pie-parser
    returns as a single CANDIDATE match under NEEDS_REVIEW. Selecting that code
    is a person answering the question the engine asked, and worth remembering
    forever. Selecting anything else is a substitution on one quote, which is
    not a fact about what the customer's code means.

    **It reads ``Resolution.identity_candidate`` rather than deciding.** This
    function used to decide, with ``outcome == "NEEDS_REVIEW" and
    len(candidates) == 1``, and that predicate was WRONG — not subtly, and not
    only once the sellable pool existed. ``PieService._map`` reaches its
    suggestion branch with the engine's outcome carried through verbatim, so a
    *scored equivalence suggestion*, alone in the list, arrives here as
    NEEDS_REVIEW with one candidate and was returned as confirmable. Reproduced
    before it was fixed: a single suggestion at ``rel="POSSIBLE"`` came back
    from this function as a proposal, and ``confirm_proposed_identity`` checks
    only that the selection equals the proposal — so it would have been written
    into ``ConfirmedCodeMapping`` as asserted identity, which is precisely the
    ``tolerance ∘ tolerance`` licence CLAUDE.md §1 says this gate prevents.

    The distinction — ``matches`` or ``suggestions`` — exists only inside
    ``_map``'s branch structure and appears in none of its output fields. So
    ``_map`` sets it and this reads it. Kept as a function rather than inlined
    at its three call sites because it is the documented boundary and the one
    place a test can pin; see ``tests/test_identity_confirmation_gate.py``.
    """
    return res.identity_candidate


@dataclass
class Line:
    id: str
    raw: str
    reqCode: str
    reqDesc: str
    reqQty: int
    rel: str
    supplyCode: Optional[str]
    candidates: List[Candidate]
    outcome: str
    semantics: str
    #: The part of ``raw`` that says which item, as the customer wrote it. Not
    #: ``reqCode``, which on an answered line is the catalogue's own number for
    #: what they wrote: resolving *that* again under another customer hands them
    #: the first one's confirmed code. ``None`` on a line saved before this was
    #: kept.
    asked: Optional[str] = None
    notes: List[str] = field(default_factory=list)
    #: The identity this line was resolved under, if the customer is linked.
    #: Remembered rather than re-derived, so a confirmation is filed under the
    #: same scope the question was asked in even if the quote is re-pointed at
    #: another customer afterwards.
    customerScope: Optional[str] = None
    #: The record the engine proposed as this line's identity but declined to
    #: assert — "your code probably means this; confirm it". Selecting exactly
    #: this code is a confirmation of the proposal, which is a fact worth
    #: keeping; selecting anything else is a substitution on one quote, which
    #: is not. See store.select_supply.
    identityCandidate: Optional[str] = None
    #: True when a model read this line out of prose rather than a person
    #: typing it. Cleared by ``confirm_reading`` and by nothing else.
    proposed: bool = False
    #: What the reader had to interpret, where it did — an abbreviation
    #: expanded, a quantity implied. Empty for a line taken straight off the
    #: text. Shown next to the customer's own words so the confirmation is
    #: against what they wrote, not against the tidied version.
    reading: str = ""
    # supply selection
    sel: str = "AUTO"                 # AUTO | USER | MANUAL
    # zoho-derived
    supplyDesc: str = ""
    #: The supply product's id in the books this quote is bound to, when the
    #: adapter had one. Server-side only and never serialized: it is how the
    #: estimate names the item it already resolved rather than matching the
    #: code a second time at send time — a call per line against the rate
    #: limit, and a second chance to land on a different item.
    itemId: Optional[str] = None
    inBooks: Optional[bool] = None
    avail: Optional[int] = None
    listPrice: Optional[float] = None
    cost: Optional[float] = None
    #: Where ``cost`` came from. ``BOOKS`` is the connected ledger's own landed
    #: cost; ``DEMO`` is the offline stand-in adapter's hashed figure, which is
    #: not a purchase price and must never be read as one. ``None`` when no
    #: cost was returned at all.
    #:
    #: Carried for the same reason ``priceSource`` is: without it the two are
    #: rendered identically, and a deployment left in mock mode showed a
    #: management pricing card reading "Cost ₹2,830" for an item nobody had
    #: ever bought — ``sha256(code)`` at 82% of a list price from the same
    #: hash, in the same weight as a real one.
    costSource: Optional[str] = None   # None | BOOKS | DEMO
    #: The cost a person put on this line by hand — the second cost basis.
    #:
    #: The books answer "what have we paid for this item", which is the wrong
    #: question for an item nobody has bought yet: a first-time part quoted
    #: against a supplier's fresh ADR has a real cost that no bill and no item
    #: master holds. Without somewhere to put it the desk either quotes blind
    #: or invents a price, and every downstream number — margin, the floors,
    #: the approval gate — rests on a cost that is missing.
    #:
    #: It takes precedence over ``cost`` for this line and only this line. It is
    #: never written back to the item master: this is what *this* deal costs,
    #: not a fact about the product. See ``effective_cost``.
    customCost: Optional[float] = None
    #: Why that number — the supplier, the offer, the date it holds until.
    customCostNote: str = ""
    #: Who recorded it and when, because a cost with no author is a cost
    #: nobody can question later.
    customCostBy: Optional[str] = None
    customCostAt: Optional[str] = None
    #: True when a manager or owner recorded it. A custom cost entered by the
    #: desk is the desk's own number — a supplier quote they obtained — and
    #: returning it to them discloses nothing the platform knows and they do
    #: not. One entered by management is management's number and stays
    #: management's: §1's rule is that our cost does not reach a salesperson,
    #: and "we typed it into the quote" is not an exemption from it.
    customCostRestricted: bool = False
    family: Optional[str] = None
    #: The tax rate the books hold against this line's item, as a percentage.
    #: ``None`` means the books did not state one — which is why the summary
    #: counts assumed lines rather than quietly applying the default to them.
    taxPercent: Optional[float] = None
    # commercial
    quoted: Optional[float] = None
    #: Where ``quoted`` came from. ``LIST`` is the catalogue rate this line
    #: opened at; ``USER`` is a number a person put there.
    #:
    #: A resolved line is auto-quoted at list so a forty-line tender is not
    #: forty numbers to type, and that default is genuinely useful — but it is
    #: indistinguishable from a considered price unless something says which is
    #: which. It was not distinguished: the screen said "nothing is priced for
    #: you" in three places while every line arrived priced, and a quote nobody
    #: had looked at showed a Quotation total ready to send.
    priceSource: str = "LIST"          # LIST | USER
    createPhase: Optional[str] = None  # None | progress | failed
    service: Optional[str] = None      # None | BOOKS | AVAIL | PIE
    incompatReason: Optional[str] = None
    # When the books facts on this line were last true — ``None`` for a live
    # read, a date for one answered from a sync. See ``ZohoItem.as_of``.
    booksAsOf: Optional[str] = None
    # Which adapter answered this line's books facts — in-books, stock, cost,
    # tax. ``LIVE`` is the connected ledger, read at ``booksReadAt``;
    # ``SYNCED`` the last pull's master, true as of ``booksAsOf``; ``DEMO``
    # the offline stand-in, whose figures are hashed from the code. ``None``
    # when no adapter has answered — an unresolved line, or a row persisted
    # before this field existed, which must never be read as LIVE. Copied
    # from the adapter's own claim (``ZohoItem.source``), never inferred from
    # a stamp: the synced master can answer without one.
    #
    # The sibling of ``costSource``, for the stock figure and the in-books
    # claim: a hashed 20 and a ledger's 20 were the same glyphs on screen,
    # and the only cue was a quote-level alert keyed on a process-wide flag.
    booksSource: Optional[str] = None   # None | LIVE | SYNCED | DEMO
    # Which quantity ``avail`` is. See ``ZohoItem.stock_kind``.
    stockKind: Optional[str] = None     # None | AVAILABLE | ACTUAL_AVAILABLE | ON_HAND
    # When a live read happened. See ``ZohoItem.read_at``.
    booksReadAt: Optional[str] = None

    # ── derivation ───────────────────────────────────────────────────────────
    def is_request(self, code: Optional[str]) -> bool:
        """Whether ``code`` is the product that was asked for.

        One predicate, through ``normalize_sku``, because the books search
        returns the SKU as the ledger spells it and the request was typed by
        a person: ``cnmg 120408 uc-d2`` and ``CNMG120408-UC-D2`` are one part
        number. Compared raw in four places, a pick spelt the ledger's way
        read as EXACT here and as a substitution there — READY · SUBST on a
        line the same object called AUTO.
        """
        return bool(code) and normalize_sku(code) == normalize_sku(self.reqCode)

    def substituted(self) -> bool:
        return bool(self.supplyCode) and not self.is_request(self.supplyCode)

    def shortage(self) -> Optional[int]:
        if self.avail is None or not self.supplyCode:
            return None
        return max(0, self.reqQty - self.avail)

    def effective_cost(self) -> Optional[float]:
        """The cost this line is actually priced against.

        A hand-entered cost wins over the books. It is the more specific claim
        — a number somebody sourced for this deal, against a general one the
        ledger holds for the item — and it is the only one available at all for
        an item with no purchase history, which is the case that made it
        necessary.
        """
        return self.customCost if self.customCost is not None else self.cost

    def cost_basis(self) -> Optional[str]:
        """Which of the two costs ``effective_cost`` returned, and from where.

        Safe for either role: it says where a number came from, not what it is
        — the same rule ``priceSource`` is serialized under.
        """
        if self.customCost is not None:
            return "CUSTOM"
        return self.costSource if self.cost is not None else None

    def economics(self, th: Optional[pricing.CommercialThresholds] = None
                  ) -> pricing.Economics:
        """What this line makes, under ``th`` — the organization's own policy.

        ``None`` is the deployment's defaults, which is right for a line that
        belongs to no quote yet and wrong for one that does: ``Quote`` passes
        the policy its workspace read, so a floor or target an owner has moved
        moves the figures on the grid with it.
        """
        return pricing.compute_economics(self.effective_cost(), self.listPrice,
                                         self.quoted, self.family, th)

    def status(self) -> Dict[str, str]:
        """(kind, label) — matches the design's status taxonomy."""
        # First, and `technical` on purpose. `blockers` is every technical line,
        # so this one classification is what stops a quote going out on a line
        # a model read and nobody checked — rather than a second gate beside
        # the one that already exists. CNMG 120408-MP and -MS are different
        # tools and the difference reaches a customer.
        if self.proposed:
            return {"kind": "technical", "label": "CONFIRM READING"}
        rel = self.rel
        if self.service == "PIE" or rel == "PIE_DOWN":
            return {"kind": "technical", "label": "PIE OFFLINE"}
        if rel == "UNRESOLVED":
            return {"kind": "technical", "label": "UNRESOLVED"}
        if rel == "AMBIGUOUS":
            return {"kind": "technical", "label": "AMBIGUOUS"}
        if rel == "INCOMPATIBLE":
            return {"kind": "technical", "label": "INCOMPATIBLE"}
        if self.createPhase == "failed":
            return {"kind": "operational", "label": "CREATE FAILED"}
        if self.createPhase == "progress":
            return {"kind": "operational", "label": "CREATING…"}
        if self.service == "BOOKS":
            return {"kind": "operational", "label": "BOOKS OFFLINE"}
        if self.inBooks is False:
            return {"kind": "operational", "label": "NOT IN BOOKS"}
        if self.quoted is None:
            return {"kind": "commercial", "label": "NO PRICE"}
        return {"kind": "ready", "label": "READY · SUBST" if self.substituted() else "READY"}

    def flags(self) -> Dict[str, bool]:
        st = self.status()
        kind = st["kind"]
        sh = self.shortage()
        return {
            "attention": kind in ("technical", "operational", "commercial"),
            "procurement": sh is not None and sh > 0,
            "missingBooks": (self.inBooks is False or self.service == "BOOKS"
                             or self.createPhase in ("failed", "progress")),
            "manualReview": self.sel == "MANUAL" or self.rel in ("INCOMPATIBLE", "AMBIGUOUS"),
            "unresolved": self.rel in ("UNRESOLVED", "AMBIGUOUS", "INSUFF") or self.service == "PIE",
            "substituted": self.substituted(),
        }

    # ── serialization (role-gated) ───────────────────────────────────────────
    def to_dict(self, mgmt: bool,
                th: Optional[pricing.CommercialThresholds] = None) -> Dict[str, Any]:
        st = self.status()
        econ = self.economics(th)
        sh = self.shortage()
        base: Dict[str, Any] = {
            "id": self.id, "raw": self.raw,
            "reqCode": self.reqCode, "reqDesc": self.reqDesc, "reqQty": self.reqQty,
            "rel": self.rel, "relLabel": _REL_LABELS.get(self.rel, self.rel),
            "proposed": self.proposed, "reading": self.reading,
            "supplyCode": self.supplyCode, "supplyDesc": self.supplyDesc,
            "sel": self.sel,
            "avail": self.avail, "availUnknown": self.avail is None and bool(self.supplyCode),
            "inBooks": self.inBooks,
            "shortage": sh,
            "quoted": self.quoted,
            # Whose number this is. Safe for both roles — it says where a rate
            # came from, not what it cost.
            "priceSource": self.priceSource if self.quoted is not None else None,
            "recommended": econ.recommended,   # decision support, safe for both roles
            # Which cost the numbers above rest on, and whether one exists at
            # all. Both roles: it names a source, never a value — the same line
            # `priceSource` sits on — and the desk cannot decide whether to
            # enter a cost for this line without being told there is none.
            "costBasis": self.cost_basis(),
            "customCostSet": self.customCost is not None,
            "lineTotal": (self.quoted * self.reqQty) if self.quoted is not None else None,
            "createPhase": self.createPhase,
            "service": self.service,
            # Both roles: a date, never a value. The one thing a synced answer
            # must say about itself is how old it is.
            "booksAsOf": self.booksAsOf,
            # Both roles, and the same rule: sources and stamps, never values.
            # Which adapter answered, which quantity the stock figure is, and
            # when a live read happened.
            "booksSource": self.booksSource,
            "stockKind": self.stockKind,
            "booksReadAt": self.booksReadAt,
            "incompatReason": self.incompatReason,
            "status": st,
            "flags": self.flags(),
            "candidates": [c.to_dict() for c in self.candidates],
            "notes": self.notes,
            "substituted": self.substituted(),
        }
        # The number itself, under the rule `customCostRestricted` states: the
        # desk reads back what the desk recorded, and never what management
        # recorded. `recommended` above still moves with either — that is the
        # residual §1 already accepts and documents, and it is not a licence to
        # hand over the figure as a field on top of it.
        if mgmt or not self.customCostRestricted:
            base["customCost"] = self.customCost
            base["customCostNote"] = self.customCostNote
            base["customCostBy"] = self.customCostBy
            base["customCostAt"] = self.customCostAt
        if mgmt:
            base["economics"] = econ.to_dict()
        return base

    # ── persistence ──────────────────────────────────────────────────────────
    def to_state(self) -> Dict[str, Any]:
        """Every field, cost included — the server's own copy.

        Not ``to_dict``: that is the role-gated view for a screen, and it
        derives status and flags that would only have to be dropped on the
        way back in. This is the row, and the row may hold cost because the
        gate is applied on the way out (``to_dict(mgmt)``), never on the way
        in.
        """
        return asdict(self)

    @classmethod
    def from_state(cls, state: Dict[str, Any]) -> "Line":
        """The inverse of ``to_state``, tolerant of fields this version does
        not know — a row written by a newer build must still open."""
        known = {f.name for f in fields(cls)}
        data = {k: v for k, v in state.items() if k in known}
        data["candidates"] = [_candidate_from_state(c)
                              for c in (data.get("candidates") or [])]
        return cls(**data)


#: A hand-entered cost and everything that says whose it is. Moved together or
#: not at all: the number without ``customCostRestricted`` is management's cost
#: with nothing keeping it from the desk.
_CUSTOM_COST = ("customCost", "customCostNote", "customCostBy", "customCostAt",
                "customCostRestricted")


def _candidate_from_state(state: Dict[str, Any]) -> Candidate:
    known = {f.name for f in fields(Candidate)}
    return Candidate(**{k: v for k, v in state.items() if k in known})


@dataclass
class Quote:
    id: str
    customer: str
    number: str
    #: The tenant that owns this quote. Every read seam checks it — a
    #: signed-in user from any tenant could otherwise name another tenant's
    #: quote id on ``GET /api/v1/quotes/{id}``, ``/intake``, the approval gate
    #: or ``quote-intelligence/assess`` and read — or mutate — it, cost and
    #: margin included. The ids are UUIDs now rather than an enumerable
    #: counter, which narrows the guess and changes nothing about the rule:
    #: stamped at creation from ``principal.organization_id`` and checked in
    #: ``quote_workspace.load``, which every seam goes through.
    organizationId: str = ""
    #: Which connected company this quote is raised from, and therefore whose
    #: decoded catalogue its lines resolve against.
    #:
    #: A quote belongs to one legal entity — it is that entity that will
    #: invoice — and each entity decodes its own item master. Without this a
    #: line has no catalogue it may honestly search: an organization reading
    #: three books has three, and picking one on the quote's behalf would put a
    #: different company's product on a customer's quote under a real stamp.
    #: Stamped at ``create``; silent where the organization has exactly one
    #: company, because a picker with one option is a question with one answer.
    connectionId: Optional[str] = None
    #: The platform's own id for the customer, when one was picked rather than
    #: typed.
    #:
    #: The name alone is not identity: "ABC Industries" can exist in all three
    #: connected books and be three different customers, which is the whole
    #: reason ``domain/origin.py`` exists. Every downstream reader resolves
    #: through ``_resolve_customer``, which tries the id *before* any name
    #: match — so carrying the id turns a tolerant guess into an exact lookup,
    #: and the name stays for the header to print.
    customerId: Optional[str] = None
    #: The key any Zoho estimate for this quote is written under, and the whole
    #: of this quote's idempotency. ``number`` is not enough on its own — it is
    #: derived from a truncated clock and repeats about once a day — and an
    #: estimate keyed on a value that repeats would let one quote silently
    #: return another's.
    reference: str = ""
    lines: List[Line] = field(default_factory=list)
    savedAt: Optional[str] = None
    #: Who owns this quote — whoever started it, until it is handed over. Only
    #: the owner changes a quote, plus whoever the organization's policy lets
    #: (``quote_workspace.may_edit``); the name is joined on by the router.
    ownerId: Optional[str] = None
    #: Quote-level details, keyed by the organization's field definitions —
    #: ``quote_fields``. Stored as given; which are mandatory is judged there.
    fields: Dict[str, Any] = field(default_factory=dict)
    #: Whether this is a quote or a form somebody still has open.
    #:
    #: False means it came from ``quote_form_drafts``: no number, no reference,
    #: in no listing, and nothing downstream keys on it until Save promotes it.
    #: An explicit field rather than something a reader infers from an empty
    #: ``number``, because the producer is the only thing that knows which
    #: table answered — a consumer re-deriving it would be guessing, which is
    #: the mistake CLAUDE.md §1 records against ``_identity_candidate``.
    #: Defaults True so every quote built any other way is unchanged.
    saved: bool = True
    #: The ERP quote this one was started from, as ``{"connection_id", "ref"}``
    #: — set once, at creation, by the row that says so; ``None`` for a quote
    #: that revises nothing. The company's *name* is added by the router,
    #: which has a session; this object does not.
    revisionOf: Optional[Dict[str, str]] = None
    #: The organization's commercial policy, as ``quote_workspace`` read it for
    #: this request. Not part of the quote and never written back: it is what
    #: the lines are judged under, and it is attached here because this module
    #: holds no session to read it with. ``None`` for a quote built outside the
    #: workspace, which is judged under the deployment's defaults.
    thresholds: Optional[pricing.CommercialThresholds] = None
    #: What a line with no rate in the books is taxed at in this company, as the
    #: caller serializing the quote read it (``company.sales_tax_for``). Attached
    #: for the reason ``thresholds`` is. ``None`` for a quote built outside the
    #: workspace, which takes the deployment's.
    salesTax: Optional[SalesTax] = None
    #: The quote as this request read it, so the save can tell this request's
    #: changes from everybody else's (``quote_workspace.save``). ``None`` for a
    #: quote that was built rather than read, which has nothing to compare with.
    base: Optional[Dict[str, Any]] = field(default=None, repr=False, compare=False)
    #: When its row last changed, for a quote and a form alike — ``savedAt`` is
    #: the desk's word for the first of those only. Two answers about one quote
    #: can arrive in the other order, and this says which is the later one.
    changedAt: Optional[str] = None

    @property
    def customer_ref(self) -> str:
        """What to resolve this quote's customer by. Id if we have it."""
        return self.customerId or self.customer

    @property
    def has_customer(self) -> bool:
        """Whether anybody has said who this quote is for.

        Empty is the default now — a quote opens with no customer and the desk
        chooses one — so every path that needs a customer (pricing history,
        the books to send into, the send itself) asks this rather than reading
        a placeholder name as if it were one.
        """
        return bool(self.customerId or self.customer.strip())

    def lines_state(self) -> List[Dict[str, Any]]:
        """The lines as the row stores them — see ``Line.to_state``."""
        return [ln.to_state() for ln in self.lines]

    def to_dict(self, mgmt: bool) -> Dict[str, Any]:
        line_dicts = [ln.to_dict(mgmt, self.thresholds) for ln in self.lines]
        subtotal = sum(
            (ln.quoted * ln.reqQty) for ln in self.lines if ln.quoted is not None
        )
        # Tax per line, from the rate the books hold against that line's item,
        # and the configured rate only where they hold none.
        #
        # This used to be `subtotal * sales_tax_rate()` — one blended rate over
        # the whole quote — while `zoho_books_service` sends no tax field at
        # all, so Zoho priced each line from its own item settings. Two tax
        # authorities, disagreeing on any item off the default rate, and the one
        # the customer receives was the one this screen did not compute.
        #
        # The default is still applied where nothing is on record, because a
        # quote desk needs a number and a pasted RFQ line has no item behind it
        # to ask. What changed is that the assumption is now *counted* and
        # reported rather than folded invisibly into one figure — a total
        # assembled from four known rates reads differently from the same total
        # assembled from four guesses, and only one of them is worth sending.
        # A company that has not said what it charges has no default. Its lines
        # are counted the same way and nothing is added for them.
        own = self.salesTax
        default_rate = sales_tax_rate() if own is None else own.rate
        tax = 0.0
        taxed_known = taxed_assumed = 0
        applied: set[Optional[float]] = set()
        for ln in self.lines:
            if ln.quoted is None:
                continue
            line_total = ln.quoted * ln.reqQty
            if ln.taxPercent is None:
                line_rate = default_rate
                taxed_assumed += 1
            else:
                line_rate = ln.taxPercent / 100.0
                taxed_known += 1
            if line_rate is not None:
                tax += line_total * line_rate
            applied.add(line_rate)

        # One rate to print only when every priced line was actually taxed at
        # it. Naming a single rate over a mixed quote is the same misstatement
        # in a smaller font.
        #
        # Keyed on the rates *applied* rather than on the ones the books stated,
        # so a quote where the known rate and the configured default coincide
        # still prints the number they agree on — and an empty quote, which has
        # no line to disagree, reports the rate that would be used rather than
        # refusing to name one. `taxBasis` below is what says how much of this
        # rested on the default; the rate itself is not the place to carry that.
        if not applied:
            rate: Optional[float] = default_rate
        elif len(applied) == 1:
            rate = next(iter(applied))
        else:
            rate = None
        counts = self._filter_counts(mgmt)
        return {
            "id": self.id, "customer": self.customer,
            "customerId": self.customerId, "number": self.number,
            # Whether a quote exists for this yet. False while somebody has the
            # form open: the builder shows Save rather than a number, and the
            # send is refused until it has one.
            "saved": self.saved,
            # Which company's catalogue answered every line on this quote. On
            # the wire because a resolution is only interpretable against the
            # catalogue that produced it — the screen says which one, rather
            # than leaving the reader to assume there is only ever one.
            "connectionId": self.connectionId,
            # Which ERP quote this revises, if any — the builder says so above
            # the lines, and the ERP page shows the revision exists.
            "revisionOf": dict(self.revisionOf) if self.revisionOf else None,
            # Shown so that when a send fails in a way nobody can resolve from
            # here, the person has the string to search for in Zoho.
            "reference": self.reference,
            "savedAt": self.savedAt,
            "changedAt": self.changedAt,
            "ownerId": self.ownerId,
            "fields": dict(self.fields),
            "lines": line_dicts,
            "summary": {
                "subtotal": round(subtotal, 2),
                # The rate and its name travel with the amount. The screen used
                # to print the literal "GST 18%" beside a number computed from a
                # literal 0.18 in this file — two hardcoded copies of one fact,
                # in different languages, either of which could be edited alone.
                "tax": round(tax, 2),
                "taxLabel": sales_tax_label() if own is None else own.label,
                # null where the priced lines do not share one rate. A screen
                # that prints "GST 18%" over a quote holding 18% and 12% lines
                # is stating something false about a document a customer will
                # receive, so there is deliberately no single number to print.
                "taxRate": rate,
                # How the tax above was arrived at. `assumed` is the count of
                # priced lines the books held no rate for, which took the
                # configured default — the honest version of what used to be
                # applied to every line without saying so. With no default on
                # record `defaultRate` is null, and they are in `grand` untaxed.
                "taxBasis": {"known": taxed_known, "assumed": taxed_assumed,
                             "defaultRate": default_rate},
                "grand": round(subtotal + tax, 2),
                "total": len(self.lines),
                # What the total does and does not yet contain. A quote of four
                # lines where two are unresolved still printed a Quotation
                # total, in the same weight as a finished one, with nothing
                # saying it was the total of half a quote.
                "unpriced": sum(1 for ln in self.lines if ln.quoted is None),
                # Priced, but at the rate the catalogue opened the line with —
                # nobody has agreed to it. See Line.priceSource.
                "atListPrice": sum(1 for ln in self.lines
                                   if ln.quoted is not None and ln.priceSource == "LIST"),
            },
            "filterCounts": counts,
            # Both margin keys are *absent* for a salesperson rather than null or
            # zero. §1 asks for absent, and here the difference is not cosmetic:
            # see `_filter_counts`.
            **({"marginFloor": self._margin_floor()} if mgmt else {}),
            # ``estimate`` is added by the router, from the persisted document
            # rather than from this object. It used to be three attributes
            # here, which a restart erased — so a quote that had been sent
            # looked unsent, and the send button offered to send it again.
        }

    def _filter_counts(self, mgmt: bool) -> Dict[str, int]:
        fl = [ln.flags() for ln in self.lines]
        counts = {
            "ALL": len(self.lines),
            "NEEDS": sum(f["attention"] for f in fl),
            "PROC": sum(f["procurement"] for f in fl),
            "BOOKS": sum(f["missingBooks"] for f in fl),
            "MANUAL": sum(f["manualReview"] for f in fl),
            "UNRES": sum(f["unresolved"] for f in fl),
            "SUBST": sum(f["substituted"] for f in fl),
        }
        # MFLOOR is a margin fact and it used to be sent to everyone, two lines
        # below the guard that correctly withheld `marginFloor`. On its own it
        # looks harmless — a count. It is a yes/no oracle on the floor price:
        # re-price one line and read the count back, and about twenty probes
        # bisect the floor to the rupee. The floor is cost x (1 + margin floor),
        # so that recovers the cost. The Quote Builder already hid the chip
        # behind `{mgmt && ...}`, which is exactly the failure §1 names —
        # "absent from the response, not hidden in the browser".
        #
        # Omitted, not zeroed. A zero still answers "is any line below the
        # floor?" with "no", and that is the same oracle at lower resolution.
        if mgmt:
            counts["MFLOOR"] = len(self._below_floor())
        return counts

    def _below_floor(self) -> List[pricing.Economics]:
        return [e for e in (ln.economics(self.thresholds) for ln in self.lines)
                if e.below_floor]

    def _margin_floor(self) -> Optional[Dict[str, Any]]:
        below = self._below_floor()
        if not below:
            return None
        return {
            "count": len(below),
            "worst": round(min(e.margin for e in below if e.margin is not None), 4),
            "floor": (self.thresholds.margin_floor if self.thresholds is not None
                      else pricing.MARGIN_FLOOR),
        }


def _priced_lines(quote: "Quote") -> str:
    return "|".join(
        f"{ln.supplyCode}:{ln.reqQty}:{ln.quoted}"
        for ln in quote.lines if ln.supplyCode)


#: Marks a digest of the lines and the details. A row without it was written
#: when this was the lines themselves, spelled out.
_DIGESTED = "v2:"


def _priced_fingerprint(quote: "Quote", *, details: bool = True) -> str:
    """What a Zoho estimate is built from, as one comparable string.

    Exactly what reaches ``QuoteWriter.create_sales_quotes`` — product, quantity
    and rate, per line, in order, and the details the desk filled in. Everything
    else about a quote can move without changing what was sent, and a fingerprint
    that also covered, say, the filter counts would call an unchanged quote changed.

    ``details=False`` leaves the details out, for a document whose system was
    not given them: changing one afterwards does not make that document wrong,
    and a re-send would put a second, identical quote in somebody's books.

    A digest because ``quote_documents.fingerprint`` is 128 characters wide.
    Spelled out, five lines did not fit: PostgreSQL refused the row, and a quote
    that was in the customer's books was not on record here as sent.
    """
    parts = [_priced_lines(quote)]
    if details:
        held = quote.fields or {}
        parts.append(json.dumps([held.get(key) or "" for key in DETAIL_KEYS]))
    return _DIGESTED + ":".join(
        hashlib.sha256(part.encode("utf-8")).hexdigest()[:32] for part in parts)


def _still_covers(held: str, quote: "Quote") -> bool:
    if held.startswith(_DIGESTED):
        return held in (_priced_fingerprint(quote),
                        _priced_fingerprint(quote, details=False))
    # Judged as it was recorded. The details were not part of it, and reading
    # their absence as a change would mark every quote already sent as amended.
    return held == _priced_lines(quote)


class QuoteStore:
    """The operations the desk performs on a quote.

    Stateless. It used to be the registry as well — one dict of every quote
    the process had seen — and ``get`` / ``create`` / ``line_cost`` lived
    here. They are ``quote_workspace``'s now, where a session can reach the
    row; what is left is the working object and what may be done to it.
    """

    # ── line construction ────────────────────────────────────────────────────
    def build_lines(self, rows: List[Dict[str, Any]], zoho: ZohoService,
                    customer_scope: Optional[str] = None,
                    bands: Optional[Bands] = None,
                    mapping_store: Any = None,
                    connection_id: Optional[str] = None,
                    pool: Any = None,
                    book: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
                    ) -> List[Line]:
        """``pool`` is this organization's sellable book as candidate records.

        A **built** pool, never a session — the same rule ``mapping_store``
        follows and for the same reason: this store imports pricing, the engine
        and Zoho, and nothing else. ``sellable_catalog.SellableCatalogSource``
        snapshots its records at construction and holds no session, so passing
        one keeps that property exactly as it is.

        Built once by the caller and reused for every row, which is the whole
        of why it is a parameter rather than something obtained per line: an
        RFQ is many lines, and building the pool costs 154-164 ms against the
        18-23 ms a line spends searching it.

        ``connection_id`` names the company whose decoded catalogue the lines
        resolve against. The two are different halves of the same question —
        which catalogue, and which book beside it — and both reach
        ``pie_service.resolve``.

        ``book`` answers "which item in this company's own master *is* this
        code" — ``ReadModelRepository.exact_item`` bound to the quote's
        company, passed as a function for the reason ``pool`` is a built
        object: this store holds no session. It is asked only when the engine
        selected nothing; see :meth:`_take_from_book`.
        """
        lines: List[Line] = []
        for row in rows:
            # This quote's company, and only its catalogue. A line with no
            # company resolves against nothing and comes back UNRESOLVED,
            # which is the honest answer — never against whichever catalogue
            # happened to be loaded.
            res: Resolution = pie_service.resolve(row["code"], customer_scope, bands,
                                                  mapping_store,
                                                  connection_id=connection_id,
                                                  pool=pool)
            ln = Line(
                id=_line_id(),
                proposed=bool(row.get("proposed")),
                reading=str(row.get("reading") or ""),
                raw=row["raw"],
                asked=row["code"],
                reqCode=res.reqCode or row["code"],
                reqDesc=res.reqDesc or row["code"],
                reqQty=row["qty"],
                rel=res.rel,
                supplyCode=res.supplyCode,
                candidates=res.candidates,
                outcome=res.outcome,
                semantics=res.semantics,
                notes=res.notes,
                customerScope=customer_scope,
                identityCandidate=_identity_candidate(res),
                service="PIE" if res.pie_offline else None,
            )
            if ln.supplyCode is None and book is not None:
                self._take_from_book(ln, book(ln.reqCode))
            self._enrich_from_zoho(ln, zoho)
            lines.append(ln)
        return lines

    @staticmethod
    def _take_from_book(ln: Line, hit: Optional[Dict[str, Any]]) -> None:
        """Put the item a line names on it, when the engine could not.

        A customer who writes ``22000865`` has written this business's own
        SKU for ``CNMG120408-UC-D2 YC0014``. The engine resolves against the
        manufacturers' catalogues, which do not hold a distributor's SKUs, so
        it answered UNRESOLVED — or, down, nothing at all — and the line asked
        "which item is this?" about an item the books hold under exactly that
        code. That is an identity lookup, not an equivalence: ``hit`` is the
        one active item whose SKU or name *is* the code, and nothing is
        scored, ranked or remembered. So it is EXACT and selected, the way an
        exact catalogue hit is — and it asserts no mapping: the line's
        ``identityCandidate`` is left as the engine set it, so confirming this
        writes nothing the engine will later read as a customer's code.

        Asked only when the engine selected nothing. An engine answer is never
        overridden by this one; the books are the fallback, not the rival.

        The supply code is the line's own ``reqCode``, not the item's name.
        ``hit`` is by definition the item whose SKU or name normalises to that
        code, and everything that reads a supply code back — the books' own
        ``get_item``, ``quote_service._resolve_products`` — normalises before
        comparing, so it names the same item. Using the name instead made the
        line read as a substitution of ``22000865`` by
        ``CNMG120408-UC-D2 YC0014``, which is one item written two ways.
        """
        if not hit:
            return
        code = ln.reqCode
        desc = hit.get("name") or code
        ln.candidates = [Candidate(code=code, desc=desc, rel="EXACT",
                                   brand=hit.get("manufacturer"))] + [
            c for c in ln.candidates if c.code != code]
        ln.supplyCode = code
        ln.supplyDesc = desc
        ln.reqDesc = desc
        ln.rel, ln.sel = "EXACT", "AUTO"
        # The line is answered, whether or not the engine was reachable for
        # it — the books did the answering.
        ln.service = None
        ln.notes = [f"Found in this company's item master: {desc}."
                    ] + list(ln.notes)

    def add_rfq(self, quote: Quote, text: str, zoho: ZohoService,
                customer_scope: Optional[str] = None,
                bands: Optional[Bands] = None,
                mapping_store: Any = None,
                rows: Optional[List[Dict[str, Any]]] = None,
                pool: Any = None,
                book: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
                ) -> List[Line]:
        """``customer_scope`` is the customer's cross-connector identity.

        It arrives as an opaque string rather than being looked up here: this
        store is deliberately database-free — it imports pricing, the engine and
        Zoho, and nothing else — and giving it a session to resolve an identity
        would be the first crack in that.
        """
        # `rows` when something upstream already read the enquiry — see
        # ai/reading.py. Falling back to the regex here rather than at the call
        # site keeps the store's behaviour identical with no reader present,
        # which is what makes the whole feature removable.
        #
        # The company is read off the quote rather than taken as an argument:
        # it was decided once when the quote was created, and a caller able to
        # supply a different one per intake could put two companies' decodes in
        # one grid, where the lines are read as comparable.
        new = self.build_lines(rows or _split_rfq(text), zoho, customer_scope,
                               bands, mapping_store,
                               connection_id=quote.connectionId, pool=pool,
                               book=book)
        quote.lines.extend(new)
        return new

    def _enrich_from_zoho(self, ln: Line, zoho: ZohoService,
                          code_changed: bool = True) -> None:
        """Attach commercial facts + auto-price a resolved, in-books line.

        ``code_changed`` says whether this call follows a move to a *different*
        supply product. It does on a fresh line and when somebody picks another
        candidate; it does not when the same product is re-read.
        """
        if not ln.supplyCode:
            return
        if code_changed:
            # A different product: nothing the books said about the last one
            # holds for this one. Cleared before the read rather than after,
            # so an early return below — books offline, a read that failed —
            # leaves the honest "not answered" rather than the previous
            # product's stock, cost and provenance standing under the new
            # code. A same-product re-read that fails keeps the last answer,
            # which is still that product's, with its stamp.
            ln.inBooks = ln.itemId = ln.avail = ln.listPrice = ln.cost = None
            ln.costSource = ln.taxPercent = ln.booksAsOf = None
            ln.booksSource = ln.stockKind = ln.booksReadAt = None
        if not zoho.available:
            ln.service = "BOOKS"
            return
        try:
            item = zoho.get_item(ln.supplyCode)
        except SourceUnavailable:
            # A live adapter can fail mid-intake — a revoked token, a throttle,
            # a price Zoho sent in a shape that is not a number. That is the
            # BOOKS OFFLINE state on this line, not a 500 for the whole RFQ.
            ln.service = "BOOKS"
            return
        if item is None:
            ln.inBooks = False
            return
        # The request's description only where the supply *is* the request.
        # For anything else ``reqDesc`` describes a different product — or,
        # on a line the engine never answered, holds its status message: an
        # item picked by name from the books search (code == name) was shown
        # as "CNMG120408-UC-D2 YC0014 / Awaiting PIE".
        if item.name != ln.supplyCode:
            ln.supplyDesc = item.name
        elif ln.is_request(ln.supplyCode):
            ln.supplyDesc = ln.reqDesc
        else:
            ln.supplyDesc = ""
        ln.inBooks = item.in_books
        ln.itemId = item.item_id
        ln.avail = item.stock
        ln.listPrice = item.list_price
        ln.cost = item.cost
        # Said, not assumed. A stand-in adapter's figure and a ledger's figure
        # arrive through the same field and are worth different amounts.
        ln.costSource = None if item.cost is None else ("DEMO" if item.synthetic
                                                        else "BOOKS")
        ln.taxPercent = item.tax_percentage
        ln.booksAsOf = item.as_of
        ln.booksSource = item.source
        ln.stockKind = item.stock_kind if item.stock is not None else None
        ln.booksReadAt = item.read_at
        ln.family = self._family_of(ln)
        if item.in_books and item.list_price is not None:
            # Auto-quote at list so a long tender is not a column of typing —
            # but marked as the catalogue's number rather than a person's, so
            # the screen can show which rates nobody has looked at yet. A price
            # somebody set survives a re-resolution of the same product; moving
            # the line to a *different* product is a different catalogue rate
            # and the default comes back.
            if ln.quoted is None or ln.priceSource != "USER" or code_changed:
                ln.quoted = item.list_price
                ln.priceSource = "LIST"

    @staticmethod
    def _family_of(ln: Line) -> Optional[str]:
        for c in ln.candidates:
            fam = (c.attributes or {}).get("product_family")
            if fam:
                return fam
        return None

    # ── mutations ────────────────────────────────────────────────────────────
    def select_supply(self, ln: Line, code: str, zoho: ZohoService, manual: bool = False) -> None:
        """Put ``code`` on the line as the product being offered.

        What a person had entered for a *different* product goes with that
        product: its negotiated rate gives way to this one's list price, and a
        supplier's cost for the other part is not a cost of this one. What they
        entered while the line had no product yet stays. It was entered for
        this request — a price brought over from the ERP, a supplier's offer
        for a part nobody has bought — and saying which item that is does not
        change it.
        """
        cand = next((c for c in ln.candidates if c.code == code), None)
        was_exact = ln.is_request(code)
        code_changed = ln.supplyCode is not None and (
            normalize_sku(ln.supplyCode) != normalize_sku(code))
        ln.supplyCode = code
        if was_exact:
            ln.rel, ln.sel = "EXACT", "AUTO"
        elif manual:
            ln.rel = cand.rel if cand else "COMPAT"
            ln.sel = "MANUAL"
        else:
            ln.rel = cand.rel if cand else "COMPAT"
            ln.sel = "USER"
        ln.service = None
        ln.incompatReason = None
        if code_changed:
            self.set_custom_cost(ln, None, user_id=None)
        self._enrich_from_zoho(ln, zoho, code_changed=code_changed)
        if cand:
            ln.supplyDesc = cand.desc

    def set_quantity(self, ln: Line, quantity: float) -> None:
        """Correct how many of this line the customer asked for.

        A whole number of at least one, refused otherwise rather than rounded:
        what is typed here is what they are sent. The product, its rate and
        whoever set that rate stay as they are — how many is a fact about the
        request — and so does a reading still to be checked, because the number
        being right says nothing about the code beside it.
        """
        if not (math.isfinite(quantity) and quantity >= 1
                and quantity == int(quantity)):
            raise ValueError("A quantity must be a whole number, one or more. "
                             "Remove the line if none are wanted.")
        ln.reqQty = int(quantity)

    def set_price(self, ln: Line, price: Optional[float]) -> None:
        """Set — or clear, with ``None`` — the rate on this line.

        A negative rate, or one that is not a number, is refused: neither can be
        a price, and both used to be stored, totalled and sent. Zero is a price.
        Goods are given away on purpose sometimes, and whether *this* line may be
        is the approval rule's question (``quote_exceptions.NO_CHARGE``).
        """
        if price is not None and not (math.isfinite(price) and price >= 0):
            raise ValueError("A price must be zero or more. Clear the field to "
                             "leave the line without one.")
        ln.quoted = price
        # A number a person typed, including one that happens to equal list.
        # Clearing the field puts the line back to having no price at all, so
        # there is nothing left to attribute.
        ln.priceSource = "USER" if price is not None else "LIST"

    def set_custom_cost(self, ln: Line, cost: Optional[float], *,
                        user_id: Optional[str], note: str = "",
                        restricted: bool = False) -> None:
        """Record — or clear — the cost a person sourced for this line.

        ``None`` clears it and the line falls back to the books, attribution
        and all, because a cleared entry is not a correction of the number to
        nothing: there is simply no hand-entered cost any more.

        A zero or negative cost is refused rather than stored. It is the same
        rule ``quote_intelligence`` applies to a cost record and
        ``line_economics`` to a bill line — a zero there is a placeholder
        somebody has not filled in, and letting one through here would make
        every price on the line read as pure profit.
        """
        if cost is None:
            ln.customCost = None
            ln.customCostNote = ""
            ln.customCostBy = None
            ln.customCostAt = None
            ln.customCostRestricted = False
            return
        if not (math.isfinite(cost) and cost > 0):
            raise ValueError(
                "A cost price must be greater than zero. Clear the field to go "
                "back to the cost on record.")
        ln.customCost = float(cost)
        ln.customCostNote = (note or "").strip()[:500]
        ln.customCostBy = user_id
        ln.customCostAt = clock.iso(clock.now())
        ln.customCostRestricted = restricted

    def delete_line(self, quote: Quote, line_id: str) -> Line:
        line = next((ln for ln in quote.lines if ln.id == line_id), None)
        if line is None:
            raise KeyError(line_id)
        quote.lines.remove(line)
        return line

    def set_customer(self, quote: Quote, customer: str,
                     customer_id: Optional[str], zoho: ZohoService,
                     customer_scope: Optional[str] = None,
                     bands: Optional[Bands] = None,
                     mapping_store: Any = None,
                     pool: Any = None,
                     book: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
                     ) -> int:
        """Point the quote at a customer, re-resolving what is already on it.

        The quote opens with no customer and the desk chooses one — often
        after the RFQ has been pasted, because the enquiry is what arrived and
        the customer is who it is from. So the lines already on the quote
        were resolved with no identity scope, and they are resolved again
        here under the customer's: a confirmed mapping filed for this
        customer, or an equivalence the engine only proposes within their
        scope, is exactly what choosing them is supposed to bring in.

        Re-resolved from ``asked`` — the customer's own words — and not from any
        previous answer. ``reqCode`` is one: on a line a confirmed code
        answered it holds the *catalogue's* number, so one customer's private
        code came back exact, and ready to send, for the next one. Feeding a
        derived code back in as the next resolution's input is the composition
        CLAUDE.md §1 forbids, and the request is the one operand that never
        composes.

        What a person put on a line survives when it still applies: a price or
        a cost they entered stays where the same product came back, and a
        reading they confirmed stays confirmed. A substitution they chose does not — it
        was a choice among that scope's candidates, and this is a new scope.
        Returns how many typed prices were carried over, for the sentence the
        screen says.
        """
        quote.customer = customer.strip()
        quote.customerId = customer_id or None
        if not quote.lines:
            return 0
        rows = [{"raw": ln.raw, "code": ln.asked or ln.reqCode, "qty": ln.reqQty,
                 "proposed": ln.proposed, "reading": ln.reading}
                for ln in quote.lines]
        # The same pool and book the lines were first resolved with. Without
        # them, naming the customer re-resolved every line against the
        # manufacturer catalogue alone, and a line the books had answered
        # went back to "which item is this?".
        fresh = self.build_lines(rows, zoho, customer_scope, bands, mapping_store,
                                 connection_id=quote.connectionId, pool=pool,
                                 book=book)
        kept = 0
        for old, new in zip(quote.lines, fresh):
            # Same id: the snapshots and approval requests filed under this
            # line are about this request, and the request has not changed.
            new.id = old.id
            if new.supplyCode != old.supplyCode:
                continue
            for name in _CUSTOM_COST:
                setattr(new, name, getattr(old, name))
            if old.priceSource == "USER" and old.quoted is not None:
                new.quoted, new.priceSource = old.quoted, "USER"
                kept += 1
        quote.lines[:] = fresh
        return kept

    def apply_discount(self, lines: List[Line], pct: float) -> int:
        """Take ``pct`` off the rate each line is currently quoting.

        Off the *quoted* rate, not off the catalogue rate. It used to recompute
        from ``listPrice``, which made a control labelled "apply 10% discount"
        raise prices: a line negotiated down from ₹530 to ₹300 and then included
        in a 10% discount came back at ₹477 — up 59% — and pressing the button
        again changed nothing, because the answer never depended on where the
        line actually was. Discounting what is on the line compounds the way the
        label says and can only ever move a price down.

        A line with no rate yet has nothing to take a percentage of, so it falls
        back to list; a line with neither is skipped and not counted, which is
        what the caller reports back as "N line(s) discounted".

        A percentage outside 0–100 is refused. Below nought it raises prices
        under a label that says it lowers them, and past a hundred it writes a
        negative rate — the one ``set_price`` already refuses.
        """
        if not (math.isfinite(pct) and 0 <= pct <= 100):
            raise ValueError("A discount is between 0 and 100 percent.")
        n = 0
        for ln in lines:
            base = ln.quoted if ln.quoted is not None else ln.listPrice
            if base is None:
                continue
            ln.quoted = pricing.discounted(base, pct)
            ln.priceSource = "USER"
            n += 1
        return n

    def create_item(self, ln: Line, zoho: ZohoService) -> str:
        """Create the supply product in the books. Returns "" or why it failed.

        A failed write leaves the line in CREATE FAILED, which the status
        taxonomy already has and nothing ever set: the mock could not fail, so
        ``createPhase`` moved to "progress" and back with no path between.
        Against a real ledger the write does fail — a rejected token, a name
        Zoho will not accept — and a line stuck on "CREATING…" forever while the
        request 500s is the version of that a salesperson cannot act on.
        """
        if not ln.supplyCode:
            return ""
        ln.createPhase = "progress"
        try:
            # The code is the last fallback, not the request's description:
            # on a line the engine never answered that field is empty now and
            # used to hold the engine's status, which would have become the
            # item's name in the books.
            item = zoho.create_item(ln.supplyCode,
                                    ln.supplyDesc or ln.reqDesc or ln.supplyCode,
                                    ln.listPrice)
        except (SourceWriteRefused, SourceWriteUnknown, SourceUnavailable) as e:
            ln.createPhase = "failed"
            return str(e)
        ln.inBooks = True
        ln.createPhase = None
        ln.itemId = item.item_id or ln.itemId
        ln.cost = item.cost
        ln.costSource = None if item.cost is None else ("DEMO" if item.synthetic
                                                        else "BOOKS")
        if ln.quoted is None and item.list_price is not None:
            ln.quoted = item.list_price
            ln.priceSource = "LIST"
        return ""

    def confirm_reading(self, ln: Line) -> None:
        """A person has checked this line against what the customer wrote.

        One line at a time, and there is deliberately no "confirm all": the
        whole risk this guards against is a grade suffix nobody looked at, and
        a button that clears forty lines at once is a button that gets pressed
        without reading forty lines.
        """
        ln.proposed = False

    def blockers(self, quote: Quote) -> List[Line]:
        """Technical-status lines that must be resolved before an estimate."""
        return [ln for ln in quote.lines if ln.status()["kind"] == "technical"]

    @staticmethod
    def priced_fingerprint(quote: Quote, *, details: bool = True) -> str:
        """The quote's sendable content, for deciding whether a re-send is one."""
        return _priced_fingerprint(quote, details=details)

    @staticmethod
    def still_covers(held: str, quote: Quote) -> bool:
        """Whether a document recorded under ``held`` is this quote as it stands."""
        return _still_covers(held, quote)


store = QuoteStore()
