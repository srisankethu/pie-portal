"""The offline RFQ splitter — what it reads, and what it refuses to guess.

`_split_rfq` is the path a fresh clone runs on: with no AI provider configured
the reader in `ai/reading.py` degrades to this, so these are the quantities a
quotation is actually built from most of the time.

Two defects are pinned here, and the second is the worse one.

A reviewer tried five ways of writing a hundred pieces and three came back as
one, silently — priced end to end that is a quotation out by a factor of a
hundred, and it also selects the wrong quantity band, which is what decides the
margin floor a manager signs against.

The other was already there and nobody had reported it: the rule matched *any*
trailing number after whitespace, so `DNMG 150608` — an ordinary insert code —
became code `DNMG` at a quantity of 150,608. The code mangled and the quantity
invented, from one line.
"""
from __future__ import annotations

import pytest

from app.store import _split_rfq


def _one(text: str) -> dict:
    rows = _split_rfq(text)
    assert len(rows) == 1, rows
    return rows[0]


# ── the formats this screen documents, which must not regress ────────────────
@pytest.mark.parametrize("line,code,qty", [
    ("2001174, 20", "2001174", 20),
    ("2045826 x30", "2045826", 30),
    ("CNMG 120408 TN2000  100", "CNMG 120408 TN2000", 100),
    ("CNMG 120408-MP", "CNMG 120408-MP", 1),
])
def test_the_formats_the_sample_text_uses_still_parse(line, code, qty):
    row = _one(line)
    assert (row["code"], row["qty"]) == (code, qty)
    assert not row.get("proposed"), "a documented format is not a guess"


# ── the three the review found silently wrong ───────────────────────────────
@pytest.mark.parametrize("line", [
    "CNMG 120408 TN2000 - 100 nos",
    "CNMG 120408-MP insert 100 nos",
    "100 nos CNMG 120408 TN2000",
    "CNMG 120408 TN2000 qty 100",
    "qty 100 CNMG 120408 TN2000",
    "100 pcs of CNMG 120408 TN2000",
    "TNMG 160404 - 100nos.",
])
def test_a_hundred_pieces_is_a_hundred_however_it_is_written(line):
    assert _one(line)["qty"] == 100, line


def test_the_reviews_numbered_prose_paste_reads_every_quantity():
    """The exact text from the salesperson review, which produced `reqQty: 1`
    on all four lines."""
    rows = _split_rfq(
        "1. CNMG 120408-MP insert - 100 nos\n"
        "2. DNMG 150608-MP insert - 50 nos\n"
        "3. 25mm shank turning holder - 5 nos\n"
        "4. 8.0mm HSS-Co machine reamer - 10 nos\n")
    assert [r["qty"] for r in rows] == [100, 50, 5, 10]
    assert [r["code"] for r in rows] == [
        "CNMG 120408-MP insert", "DNMG 150608-MP insert",
        "25mm shank turning holder", "8.0mm HSS-Co machine reamer"]


def test_a_list_marker_is_never_read_as_the_quantity():
    """`1.` is how a person numbers an enquiry. Reading it as the quantity would
    quote one of a hundred and look deliberate."""
    row = _one("1. CNMG 120408-MP insert - 100 nos")
    assert row["qty"] == 100
    assert not row["code"].startswith("1")


# ── the code-mangling hazard ─────────────────────────────────────────────────
@pytest.mark.parametrize("line", [
    "DNMG 150608",
    "CNMG 120408",
    "TNMG 160404",
])
def test_a_two_token_code_ending_in_digits_is_a_code_not_a_quantity(line):
    row = _one(line)
    assert row["code"] == line, "the code must survive intact"
    assert row["qty"] == 1


def test_an_explicit_separator_still_lifts_the_digit_bound():
    """The bound is on *bare* whitespace only. A comma, an `x` or a dash is
    somebody saying "this is a quantity", and a large order is allowed."""
    assert _one("2001174, 250000")["qty"] == 250000
    assert _one("2001174 x250000")["qty"] == 250000
    assert _one("2001174 - 250000 nos")["qty"] == 250000
    assert _one("2001174 qty 250000 nos")["qty"] == 250000


# ── the unit word must not lift the bound, nor eat the code ──────────────────
@pytest.mark.parametrize("line,code", [
    ("DNMG 150608 nos", "DNMG 150608"),
    ("CNMG 120408 nos", "CNMG 120408"),
    ("TNMG 160404 pcs", "TNMG 160404"),
])
def test_a_unit_word_after_a_numeric_code_does_not_make_it_a_quantity(line, code):
    """`_BARE_QTY_DIGITS` exists because `DNMG 150608` was read as 150,608 of a
    code called `DNMG`. Lifting that bound whenever a unit word appeared let the
    same defect back in through the other door: the unit sits *after* the
    number, so it says nothing about which digits were meant.

    The line still carries a unit word nobody could attribute, so it travels
    flagged — the estimate is blocked until a person confirms the reading,
    rather than a quotation going out for a hundred and fifty thousand.
    """
    row = _one(line)
    assert row["qty"] == 1, f"{line!r} states no quantity"
    assert row["code"].startswith(code), "the code must survive intact"
    assert row.get("proposed") is True, "a stated-but-unread unit word is flagged"


@pytest.mark.parametrize("line", [
    "2001174 nos",
    "2001174 pcs",
    "6739214 units",
    "2001174 NOS",
])
def test_a_unit_word_is_never_matched_as_a_prefix_of_the_next_token(line):
    """The leading rule read `no` out of `nos` and kept the leftover `s` as the
    product code, so `2001174 nos` became two million of a code one character
    long. The number in these lines is the part, not the quantity."""
    row = _one(line)
    assert row["qty"] == 1, f"{line!r} names a part, not a quantity"
    assert row["code"].startswith(line.split()[0]), "the part number must survive"
    assert len(row["code"]) > 1, "the code is not the tail of a chopped unit word"


def test_the_shapes_that_do_state_a_quantity_still_read_it():
    """The guard above must not cost the readings it was put in to protect."""
    assert _one("100 nos 2001174")["qty"] == 100
    assert _one("100 nos of CNMG 120408")["qty"] == 100
    assert _one("50 pieces DNMG 150608")["qty"] == 50
    assert _one("100 no. CNMG 120408")["qty"] == 100
    assert _one("CNMG 120408 100 nos")["qty"] == 100


# ── a dimension is not a quantity ────────────────────────────────────────────
@pytest.mark.parametrize("line,code", [
    ("ENDMILL HARL 5FL 8x8x40x87 R0,5", "ENDMILL HARL 5FL 8x8x40x87 R0,5"),
    ("ENDMILL 5777 12x12x26x83 RAD 0,75", "ENDMILL 5777 12x12x26x83 RAD 0,75"),
    ("KSSM 8+ MILL. INSERT IC=10 x 4,45", "KSSM 8+ MILL. INSERT IC=10 x 4,45"),
    ("END MILL W4N1 12x12x26x83 R2,0", "END MILL W4N1 12x12x26x83 R2,0"),
    ("SC-Machine-Reamer, spiral, \u00d84,0", "SC-Machine-Reamer, spiral, \u00d84,0"),
])
def test_a_european_decimal_comma_is_not_a_quantity(line, code):
    """`R0,5` is a 0.5 mm corner radius. The comma rule read `,5` as an order of
    five and handed on `...R0` — a different product, and one that collides with
    a genuine `R0`. Both halves of the line wrong from one character.

    790 of the 6,717 catalogue rows carry a decimal comma, and this rule
    truncated every one that ended in it. A comma separates a quantity when it
    is followed by whitespace (`2001174, 20`) or when what precedes it is not a
    digit (`CNMG 120408-MP, 10`); `digit,digit` with nothing between is a
    decimal.
    """
    row = _one(line)
    assert row["code"] == code, "the dimension must survive intact"
    assert row["qty"] == 1, "a decimal fraction is not an order quantity"


@pytest.mark.parametrize("line,code", [
    ("END MILL W4N1 12x12x26x83 R2,0", "END MILL W4N1 12x12x26x83 R2,0"),
    ("DEFINED SURFACE FINISH PCD CARTRIDGE R 0", "DEFINED SURFACE FINISH PCD CARTRIDGE R 0"),
])
def test_zero_is_never_read_as_a_quantity(line, code):
    """Nobody orders none of something. A matched quantity of zero was clamped
    to one and the code truncated to pay for it, and because a pattern had
    *matched*, a real quantity earlier in the line never reached the rules that
    would have read it: `250000 nos ENDMILL ... Rad 1,0` travelled as one piece.
    """
    row = _one(line)
    assert row["code"] == code
    assert row["qty"] == 1


def test_a_quantity_before_a_decimal_dimension_still_reads():
    """The zero and decimal guards exist so the *right* rule gets the line, not
    so the line stops being read."""
    row = _one("250000 nos ENDMILL 57N8 10x10x22-30x76 Rad 1,0")
    assert row["qty"] == 250000
    assert row["code"] == "ENDMILL 57N8 10x10x22-30x76 Rad 1,0"


# ── the part that must not default silently ──────────────────────────────────
def test_a_unit_word_we_could_not_attribute_is_flagged_not_defaulted():
    """A unit word is evidence a quantity was meant. Failing to read it is a gap
    to report — §1, absence of evidence is not a pass — so the line travels as
    `proposed`, which is the machinery that blocks the estimate until a person
    clears it."""
    row = _one("CNMG 120408-MP insert, nos")
    assert row["qty"] == 1
    assert row.get("proposed") is True
    assert "quantity" in row["reading"].lower()


@pytest.mark.parametrize("line", [
    "2001174nos",
    "2001174NOS",
    "6739214pcs",
])
def test_a_unit_word_glued_to_the_part_number_is_still_flagged(line):
    """The flag used to need a word boundary before the unit word, and there is
    none between a digit and a letter. So `2001174nos` came back quantity 1 and
    *unflagged* — the benign default §1 says is never the answer, hiding in the
    one shape nobody writes deliberately."""
    row = _one(line)
    assert row["qty"] == 1
    assert row.get("proposed") is True, f"{line!r} states a unit and no quantity"


@pytest.mark.parametrize("line", [
    "CNMG 120408 TN2000 - 100 nos urgent",
    "CNMG 120408 (100 nos)",
    "CNMG 120408 - 100 nos TN2000",
    "DNMG 150608 - 250 nos, need by friday",
    "Pls quote 100 nos CNMG 120408 TN2000",
    "Need 20 nos of TCMT 110204",
    "TPG 321 K68 - 50 nos?",
    "WNMG 080408 100 nos @ 250/-",
    "CNMG 120408 100 nos, delivery 2 weeks",
    "M760 WIPER INSERT - 50 pcs balance",
    "TCMT 110204 HP - 20 pcs & 10 pcs of CNMG",
])
def test_a_quantity_no_pattern_could_read_is_flagged_wherever_it_sits(line):
    """Every one of these states a quantity that `_QTY_PATTERNS` does not read,
    because something follows it — a courtesy word, a grade, a delivery clause,
    a bracket, a rate. The line must not travel as one unit in silence.

    This is the class an earlier version of the flag lost. It had been anchored
    to the end of the line to stop a grade token being read as a unit, and the
    anchor took this with it: `- 100 nos urgent` is a hundred pieces quoted as
    one, with nothing on screen to say so. The rule tests adjacency to a number
    instead, so where the unit sits stopped mattering.
    """
    row = _one(line)
    assert row.get("proposed") is True, (
        f"{line!r} states a quantity nothing read — it must be flagged")


@pytest.mark.parametrize("line", [
    "CNMG 120408 TN2000 (nos)",
    "CNMG 120408 TN2000 - nos?",
    "CNMG 120408 TN2000 - nos \u2014",
    "*CNMG 120408 TN2000 - nos*",
    "CNMG 120408 TN2000 - 100-nos urgent",
    "CNMG 120408 - nos 100 required",
    "need cnmg120408, 20 pcs urgent",
])
def test_the_punctuation_around_a_unit_word_does_not_decide_whether_it_counts(line):
    """Each of these lost the flag to one character.

    An enumerated trailing class — `[\\s.,:;-]*$` — kept being wrong by exactly
    the punctuation the writer happened to use: a closing bracket, a question
    mark, an em dash, WhatsApp's bold asterisk. A hyphen between the number and
    its unit (`100-nos`) defeated the adjacency arm the same way, and a unit
    written *before* its number (`nos 100`) had no arm at all.

    None of that is a distinction a customer is making. The last case is the
    repository's own inbound seed set — `underspec-wa-no-grade`, channel
    WhatsApp — so it is what a real enquiry looks like, not a construction.
    """
    row = _one(line)
    assert row.get("proposed") is True, f"{line!r} lost its flag to punctuation"


@pytest.mark.parametrize("line", [
    "CNMG 120408-MP - qty to be confirmed",
    "CNMG 120408 - qty TBC",
    "DNMG 150608 quantity to follow",
])
def test_an_explicit_qty_keyword_counts_wherever_it_appears(line):
    """"Qty to be confirmed" is the customer saying the number is not settled —
    the strongest evidence there is that a person has to supply it, and the one
    shape with no digit for an adjacency test to find.

    `qty` and `quantity` are carved out of the adjacency rule because, unlike
    `nos` or `pc` or `ea`, they never appear inside product prose: 0 of the
    6,717 corpus rows contain either. So they may be matched anywhere without
    reintroducing the false flags the adjacency rule exists to stop.
    """
    row = _one(line)
    assert row["qty"] == 1
    assert row.get("proposed") is True, f"{line!r} says the quantity is unsettled"


@pytest.mark.parametrize("line", [
    "WMT PC 805M MOULDED INSERTS",
    "WMT PC 400M PRECISION PROFILING",
    "DOV-LOK PCD MINI TIP INSERT NO WIPER",
])
def test_a_unit_word_inside_a_description_is_not_read_as_one(line):
    """These are real catalogue descriptions, and all three used to travel
    flagged: `PC` read as `pcs` and the English `NO` in "NO WIPER" read as a
    count. Ten rows of the 6,717-row corpus were blocked for a unit word that
    was a grade token or a preposition.

    A quantity marker nobody could attribute sits at the *end* of the line —
    `CNMG 120408-MP insert, nos` — which is what the anchor tests for. `PC` in
    front of a dimension is not a unit, and a flag that fires on it is a flag
    people learn to click through.
    """
    row = _one(line)
    assert row["qty"] == 1
    assert not row.get("proposed"), f"{line!r} is a description, not a quantity"


def test_a_bare_code_is_one_unit_and_is_not_flagged():
    """Pasting a column of codes is a documented way to use this screen, and
    flagging every line of it would make the flag meaningless."""
    rows = _split_rfq("CNMG 120408-MP\nDNMG 150608-MP\n")
    assert [r["qty"] for r in rows] == [1, 1]
    assert not any(r.get("proposed") for r in rows)


def test_blank_lines_are_dropped_and_nothing_else_is():
    """Prose the parser cannot read stays a line on purpose. It resolves
    UNRESOLVED, which is a technical blocker somebody sees and deletes — whereas
    a heuristic that dropped it could drop a real requirement instead."""
    rows = _split_rfq("Please quote for the following:\n\nCNMG 120408-MP, 10\n")
    assert len(rows) == 2
    assert rows[0]["code"] == "Please quote for the following:"


# ── a row copied out of a spreadsheet ────────────────────────────────────────
#
# The rule was "the last number on the line", and in the order every purchase
# system writes — item, quantity, rate, amount — the last number is money.
# `2001174⇥10⇥450` was an order for four hundred and fifty, EXACT, and ready to
# send.

@pytest.mark.parametrize("line,code,qty", [
    ("2001174\t5\t450.00", "2001174", 5),
    ("3\t2001174\t10\t450.00", "2001174", 10),
    ("2001174\t10\tNos\t450\t4500", "2001174", 10),
    ("5\t2001174\t10\tNos\t450", "2001174", 10),
    ("2001174\t82090090\t10", "2001174", 10),
    ("2001174\t10\t82090090", "2001174", 10),
    ("2001174\t1,500\t450.00", "2001174", 1500),
    ("2001174\t10\t450.5", "2001174", 10),
    ("2001174\t10\t@450\t18%", "2001174", 10),
    ("Drill\t8.5\t10\t450.5", "Drill 8.5", 10),
    ("1\t2001174\tCNMG 120408-49 - TN2000\t10\t450.00",
     "2001174 CNMG 120408-49 - TN2000", 10),
    ("CNMG\t120408\tTN2000\t10", "CNMG 120408 TN2000", 10),
    ("| 2001174 | 10 |", "2001174", 10),
    ("2001174;10", "2001174", 10),
    ("1,2001174,CNMG 120408-49 TN2000,10,Nos,450", "2001174 CNMG 120408-49 TN2000", 10),
])
def test_a_table_row_is_read_by_its_columns(line, code, qty):
    row = _one(line)
    assert (row["code"], row["qty"]) == (code, qty)
    assert not row.get("proposed"), "nothing on this row argues with the quantity"


@pytest.mark.parametrize("line", ["2001174\t10\t450", "2001174\t10\t450\t4500",
                                  "3\t2001174\t10\t450", "2001174\t82090090\t10\t450"])
def test_a_rate_beside_the_quantity_is_never_the_quantity(line):
    """Ten, and flagged: `item, rate, quantity` is written too, and with both of
    them whole numbers nothing in the row says which this is."""
    row = _one(line)
    assert (row["code"], row["qty"]) == ("2001174", 10)
    assert row.get("proposed") is True and "450" in row["reading"]


@pytest.mark.parametrize("line", [
    "2001174\t\t450", "2001174\t-\t450", "2001174\tTBC\t450", "2001174\t8209",
    "2001174\t10.00\t450.00", "Drill\t10\t75\t5", "Drill\t8.50\t10",
])
def test_a_row_whose_quantity_cannot_be_told_is_one_and_flagged(line):
    row = _one(line)
    assert row["qty"] == 1
    assert row.get("proposed") is True, f"{line!r} was read as if it were settled"


def test_a_header_row_says_which_column_is_the_quantity():
    """With the columns named there is nothing to infer, whatever their order —
    and the heading itself stays a line, because nothing here drops one."""
    heading, first, second, blank = _split_rfq(
        "Sr No\tItem\tRate\tQty\tAmount\n"
        "1\t2001174\t450\t10\t4500\n"
        "2\t2561455\t500\t1,500\t750000\n"
        "3\t2045826\t500\t\t\n")
    assert heading.get("proposed") is True
    assert [(r["code"], r["qty"], r.get("proposed")) for r in (first, second)] == [
        ("2001174", 10, None), ("2561455", 1500, None)]
    assert (blank["code"], blank["qty"], blank.get("proposed")) == ("2045826", 1, True)


def test_a_sap_item_column_numbers_the_line_and_is_not_the_item():
    row = _split_rfq(
        "Item\tMaterial\tDescription\tHSN\tOrder Qty\tUOM\tNet Price\n"
        "00010\t2001174\tCNMG 120408-49 - TN2000\t82090090\t10\tNOS\t450.00\n")[1]
    assert (row["code"], row["qty"]) == ("2001174 CNMG 120408-49 - TN2000", 10)
    assert not row.get("proposed")


def test_a_header_is_not_applied_to_a_row_it_does_not_describe():
    """Its item number would land under "Sr No" and its quantity under "Item"."""
    row = _split_rfq("Sr No\tItem\tQty\tRate\n2001174\t10\t450\n")[1]
    assert (row["code"], row["qty"], row.get("proposed")) == ("2001174", 10, True)
    # A tariff column the heading forgot. `8250` has a tariff number's shape too,
    # and under "Qty" it is an order.
    misplaced, large = _split_rfq("Sr No\tItem\tQty\tRate\n1\t2001174\t82090090\t10\n"
                                  "2\t2561455\t8250\t450\n")[1:]
    assert (misplaced["qty"], misplaced.get("proposed")) == (10, None)
    assert (large["qty"], large.get("proposed")) == (8250, None)


def test_a_sentence_with_commas_is_not_a_header():
    rows = _split_rfq("Please quote price, quantity and part code, thanks\n"
                      "CNMG 120408, TN2000, 10 nos\n")
    assert (rows[1]["code"], rows[1]["qty"]) == ("CNMG 120408, TN2000", 10)


# ── digit groups ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("line,qty", [
    ("2001174 - 1,500 nos", 1500),
    ("2001174 1,500 nos", 1500),
    ("1,500 nos 2001174", 1500),
    ("2001174 qty 1,500", 1500),
    ("qty 1,500 2001174", 1500),
    ("2001174, 1,500", 1500),
    ("2001174 1,00,000 nos", 100000),
    ("2001174 - 1,00,000", 100000),
])
def test_a_grouped_number_is_one_number(line, qty):
    """`1,500 nos` was 500 of a code ending in 1: the comma that groups a number
    was read as the comma that separates one."""
    row = _one(line)
    assert (row["code"], row["qty"]) == ("2001174", qty)
    assert not row.get("proposed")


# ── a number in front of the item ────────────────────────────────────────────

@pytest.mark.parametrize("line", ["10 2001174", "10\t2001174", "10 x 2001174", "10 off 2001174",
                                  "10\tNos\t2001174"])
def test_a_quantity_may_come_first(line):
    row = _one(line)
    assert (row["code"], row["qty"]) == ("2001174", 10)
    assert not row.get("proposed")


@pytest.mark.parametrize("sep", [" ", "\t"])
def test_a_column_counting_one_two_three_numbers_the_lines(sep):
    rows = _split_rfq(f"1{sep}2001174\n2{sep}2561455\n3{sep}2045826\n")
    assert [(r["code"], r["qty"]) for r in rows] == [
        ("2001174", 1), ("2561455", 1), ("2045826", 1)]
    assert not any(r.get("proposed") for r in rows)


def test_a_line_number_is_not_ordered_when_the_quantity_is_missing():
    """Three lines of a numbered list and the third has no quantity. It is not an
    order for three."""
    rows = _split_rfq("1\t2001174\t10\n2\t2561455\t20\n3\t2045826\n")
    assert [r["qty"] for r in rows] == [10, 20, 1]
    assert [bool(r.get("proposed")) for r in rows] == [False, False, True]


def test_two_consecutive_numbers_could_be_either():
    rows = _split_rfq("10 2001174\n11 2561455\n")
    assert all(r["qty"] == 1 and r.get("proposed") for r in rows)


def test_the_serial_number_beside_a_stated_quantity_is_not_part_of_the_item():
    row = _one("5 2001174 10 nos")
    assert (row["code"], row["qty"]) == ("2001174", 10)


# ── the number against the unit is the quantity ──────────────────────────────

@pytest.mark.parametrize("line,code", [
    ("2001174 - 10 nos @ 450", "2001174"),
    ("2001174 10 nos Rs. 450/-", "2001174"),
    ("2001174 10 nos GST 18%", "2001174"),
    ("2001174 10 nos MRP 890", "2001174"),
    ("2001174 10 nos for Unit 2", "2001174 for Unit 2"),
    ("2001174 10 nos Plant 3", "2001174 Plant 3"),
    ("2001174 10 nos 450", "2001174 450"),
])
def test_a_later_number_does_not_replace_a_stated_quantity(line, code):
    """These were orders for 450, 450, 18, 890, 2, 3 and 450. Flagged, because
    what follows a quantity can be the requirement — but at the ten it says."""
    row = _one(line)
    assert (row["code"], row["qty"]) == (code, 10)
    assert row.get("proposed") is True


# ── a quantity stated, and not one this can read ─────────────────────────────

@pytest.mark.parametrize("line", [
    "2001174 10-20 nos", "2001174 10 to 20 nos", "2001174 10/20 nos", "2001174 10+2 nos",
    "2001174 10 x 5 nos", "2001174 2 boxes", "2001174 - 1 box", "2001174 5 sets",
    "2001174 3 pkts", "2001174 half dozen", "2001174 1.5 dozen",
])
def test_a_range_a_product_and_a_pack_are_flagged_not_guessed(line):
    """`10 x 5 nos` was five, `10-20 nos` twenty, `2 boxes` one."""
    row = _one(line)
    assert (row["code"], row["qty"]) == ("2001174", 1)
    assert row.get("proposed") is True
    assert "quantity" in row["reading"]


@pytest.mark.parametrize("line", [
    "2001174 10 450", "2001174 10 + 2 free", "2001174 10 pis", "2001174 10.00",
    "2001174 rev 2", "2001174 pack of 10", "CNMG 120408-PM 4325",
    "2001174, 2561455, 2045826", "2001174 - 10 nos, 2561455 - 20 nos",
])
def test_a_number_nobody_can_explain_is_flagged(line):
    row = _one(line)
    assert row["qty"] == 1
    assert row.get("proposed") is True, f"{line!r} was read as if it were settled"


@pytest.mark.parametrize("line,qty", [("2001174 1 dozen", 12), ("2001174 - 2 doz", 24)])
def test_a_dozen_is_twelve(line, qty):
    row = _one(line)
    assert (row["code"], row["qty"]) == ("2001174", qty)
    assert not row.get("proposed")


# ── dimensions ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("line", ["End mill 10 x 10 x 25 x 75", "drill 8.5 x 100", "Drill 8",
                                  "End mill dia 12", "CNMG 12 04 08"])
def test_the_last_dimension_is_not_the_quantity(line):
    """Seventy-five end mills of `10 x 10 x 25`: the size lost and the order made
    up out of it. Whole, one, and flagged."""
    row = _one(line)
    assert (row["code"], row["qty"]) == (line, 1)
    assert row.get("proposed") is True


@pytest.mark.parametrize("line,code,qty", [
    ("End mill 10 x 10 x 25 x 75 - 5 nos", "End mill 10 x 10 x 25 x 75", 5),
    ("drill 8.5 x 100 - 5 nos", "drill 8.5 x 100", 5),
    ("End mill 10x10x25x75 x5", "End mill 10x10x25x75", 5),
    ("Tap M10 x 1.5 - 5 nos", "Tap M10 x 1.5", 5),
    ("Drill 8 - 5 nos", "Drill 8", 5),
    ("CNMG 432 - 500 nos", "CNMG 432", 500),
    ("M6 SET SCREW 10 nos", "M6 SET SCREW", 10),
])
def test_a_stated_quantity_leaves_the_dimensions_alone(line, code, qty):
    row = _one(line)
    assert (row["code"], row["qty"]) == (code, qty)
    assert not row.get("proposed")


# ── shapes that worked before the table reader, and one typed character ──────

@pytest.mark.parametrize("line", [
    "2001174 - 10 nos", "2001174 x10", "2001174 x 10", "2001174, 10", "2001174 Qty-10",
    "2001174 10pcs", "10 nos 2001174", "1. 2001174 - 10 nos", "2) 2001174 10",
    "1\t2001174\t10", "82090090\t2001174\t10", "2001174 - 10", "2001174\t10", "2001174-10 nos",
    # …and these, which carried a bullet, a slash or an apostrophe into the code.
    "- 2001174 - 10 nos", "• 2001174 x 10", "2001174 / 10 nos", "2001174 10 no's",
    "2001174 - 10 nos,",
])
def test_ten_of_an_item_number(line):
    row = _one(line)
    assert (row["code"], row["qty"]) == ("2001174", 10)
    assert not row.get("proposed")
