"""The live Zoho Books quote adapter, against an injected fake transport.

Nothing here touches the network. The fake stands in for ``httpx.Client``, so
the adapter's own auth, pacing, retry, refusal and recovery logic all run for
real — the same code path a live tenant would take.

What these tests are actually protecting is narrow and specific: that a write
into a real ledger is never replayed on a guess, and that no failure is ever
reported as a success. Everything else here is in service of those two.
"""
from __future__ import annotations

import pytest

from app.config import settings
from app.ingestion.zoho_books_service import ZohoBooksService
from app.ingestion.zoho_client import ZohoCredentials, ZohoTransport
from app.zoho import (
    QuoteDetails,
    MockZoho,
    UnavailableZoho,
    ZohoUnavailable,
    ZohoWriteRefused,
    ZohoWriteUnknown,
    select_zoho_service,
)

from .test_zoho_client import FakeHttp, FakeResponse

CREDS = ZohoCredentials(organization_id="60036630487", client_id="cid",
                        client_secret="csec", refresh_token="rtok")

ITEM = {
    "item_id": "4400000001", "name": "CNMG 120408 KCP25", "sku": "CNMG120408KCP25",
    "rate": "1250.00", "purchase_rate": "980.50", "available_stock": "42",
    "status": "active",
}


class FakeBooks(FakeHttp):
    """``FakeHttp``, with ``routes`` optional because most write tests set none.

    The write side used to be defined here and now lives on the base, because
    the transport's own tests send a POST through ``_request`` and needed the
    same thing. Two fakes answering one question is the copy worth avoiding:
    they are what the suites measure *against*, so a divergence between them
    shows up as two suites disagreeing about the adapter rather than about the
    fake.
    """

    def __init__(self, routes=None, writes=None, token_body=None):
        super().__init__(routes or {}, token_body=token_body, writes=writes)


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    """Run the real retry and pacing logic at test speed."""
    monkeypatch.setattr(ZohoTransport, "_sleep", lambda self, seconds: None)
    monkeypatch.setattr(settings, "ZOHO_MAX_RETRIES", 3)
    monkeypatch.setattr(settings, "ZOHO_HEALTH_TTL_SECONDS", 60.0)


def _service(**kw) -> tuple[ZohoBooksService, FakeBooks]:
    http = FakeBooks(**kw)
    return ZohoBooksService(credentials=CREDS, http=http), http


def _items(rows):
    return {"code": 0, "items": rows, "page_context": {"has_more_page": False}}


def _estimates(rows):
    return {"code": 0, "estimates": rows, "page_context": {"has_more_page": False}}


# ── selection ───────────────────────────────────────────────────────────────
def test_mock_is_the_default_and_live_needs_saying_so(monkeypatch):
    monkeypatch.setattr(settings, "ZOHO_QUOTE_SERVICE", "mock")
    assert isinstance(select_zoho_service(CREDS), MockZoho), \
        "configuration decides the adapter; passing credentials must not force live"


def test_in_production_not_live_is_no_books_rather_than_the_mock(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    for value in ("mock", "", "fixture"):
        monkeypatch.setattr(settings, "ZOHO_QUOTE_SERVICE", value)
        svc = select_zoho_service(CREDS)
        assert isinstance(svc, UnavailableZoho) and svc.available is False
        with pytest.raises(ZohoWriteRefused):
            svc.create_sales_quotes("Pitti", [], customer_ref="1", reference="r")
    monkeypatch.setattr(settings, "ZOHO_QUOTE_SERVICE", "live")
    assert isinstance(select_zoho_service(CREDS), ZohoBooksService)


def test_live_without_credentials_refuses_rather_than_falling_back(monkeypatch):
    monkeypatch.setattr(settings, "ZOHO_QUOTE_SERVICE", "live")
    svc = select_zoho_service(reason="no connection")
    assert isinstance(svc, UnavailableZoho)
    assert svc.available is False
    with pytest.raises(ZohoWriteRefused):
        svc.create_sales_quotes("Pitti", [], customer_ref="1", reference="r")


def test_live_with_credentials_selects_the_books_adapter(monkeypatch):
    monkeypatch.setattr(settings, "ZOHO_QUOTE_SERVICE", "live")
    assert isinstance(select_zoho_service(CREDS), ZohoBooksService)


# ── happy path ──────────────────────────────────────────────────────────────
def test_get_item_reads_real_price_cost_and_stock():
    svc, _ = _service(routes={"/items": _items([ITEM])})
    item = svc.get_item("CNMG 120408 KCP25")
    assert item.in_books is True
    assert item.list_price == 1250.0
    assert item.cost == 980.5
    assert item.stock == 42
    assert item.item_id == "4400000001"


def test_a_code_zoho_does_not_hold_is_not_in_books_and_has_no_price():
    svc, _ = _service(routes={"/items": _items([])})
    item = svc.get_item("XZ-NOTREAL")
    assert item.in_books is False and item.list_price is None and item.cost is None


def test_the_match_is_exact_not_zohos_ranking():
    """``search_text`` is fuzzy. Quoting the first hit would price CNMG 120408
    at the rate of CNMG 120412."""
    near = dict(ITEM, item_id="9", sku="CNMG120412KCP25", rate="1900.00")
    svc, _ = _service(routes={"/items": _items([near, ITEM])})
    assert svc.get_item("CNMG120408KCP25").item_id == "4400000001"


def test_an_item_with_no_stock_tracking_reports_unknown_not_zero():
    bare = {k: v for k, v in ITEM.items() if k != "available_stock"}
    svc, _ = _service(routes={"/items": _items([bare])})
    item = svc.get_item("CNMG120408KCP25")
    assert item.stock is None
    assert item.stock_kind is None, "no figure, no kind"
    assert item.read_at, "asked, and it said so — the stamp is the answer's, not the figure's"


def test_the_stock_figure_says_which_quantity_it_is_and_when_it_was_read():
    svc, _ = _service(routes={"/items": _items([ITEM])})
    item = svc.get_item("CNMG120408KCP25")
    assert (item.stock, item.stock_kind) == (42, "AVAILABLE")
    assert item.source == "LIVE", "the adapter says which it is; nothing infers it"
    assert item.read_at and item.read_at.endswith("+00:00"), "an ISO stamp, UTC"
    assert item.as_of is None, "live: no pull date to claim"


def test_the_on_hand_fallback_is_named_on_hand_not_free():
    """``stock_on_hand`` includes committed stock. The adapter falls back to
    it when Zoho carries no available figure, and used to hand it over as a
    bare integer that the line then called "free"."""
    only_on_hand = {k: v for k, v in ITEM.items() if k != "available_stock"}
    only_on_hand["stock_on_hand"] = "7"
    svc, _ = _service(routes={"/items": _items([only_on_hand])})
    assert (svc.get_item("CNMG120408KCP25").stock,
            svc.get_item("CNMG120408KCP25").stock_kind) == (7, "ON_HAND")


def test_a_code_zoho_does_not_hold_is_absent_as_of_now():
    svc, _ = _service(routes={"/items": _items([])})
    item = svc.get_item("XZ-NOTREAL")
    assert item.in_books is False and item.stock_kind is None
    assert item.source == "LIVE"
    assert item.read_at, "absent as of a moment, like every other answer"


def test_an_inactive_item_is_not_quotable():
    svc, _ = _service(routes={"/items": _items([dict(ITEM, status="inactive")])})
    assert svc.get_item("CNMG120408KCP25").in_books is False


def test_available_is_true_only_when_this_org_is_visible_to_the_token():
    orgs = {"code": 0, "organizations": [{"organization_id": "60036630487",
                                          "name": "SLS Engineers"}]}
    svc, http = _service(routes={"/organizations": orgs})
    assert svc.available is True
    before = len(http.gets)
    assert svc.available is True
    assert len(http.gets) == before, "the reachability probe must be cached per line"


def test_available_is_false_when_the_token_cannot_see_this_organization():
    orgs = {"code": 0, "organizations": [{"organization_id": "999", "name": "Someone else"}]}
    svc, _ = _service(routes={"/organizations": orgs})
    assert svc.available is False


def test_create_item_returns_what_zoho_actually_stored():
    svc, http = _service(writes={"/items": FakeResponse({"code": 0, "item": ITEM})})
    item = svc.create_item("CNMG120408KCP25", "CNMG 120408 KCP25", 1250.0)
    assert item.in_books is True and item.item_id == "4400000001"
    assert http.posts[0][1]["sku"] == "CNMG120408KCP25"


def test_the_details_go_on_the_estimate_and_only_the_ones_filled_in():
    """Expiry is a field a ledger acts on; the rest is the note the customer
    reads. Not ``terms``: that is where the books keep the legal ones, and a
    value sent for it replaces them."""
    def posted(details):
        svc, http = _service(
            routes={"/estimates": _estimates([])},
            writes={"/estimates": FakeResponse({"code": 0, "estimate": {
                "estimate_id": "77", "estimate_number": "EST-000123"}})})
        svc.create_sales_quotes(
            "Pitti", [{"code": "2001174", "itemId": "4400000001", "qty": 10, "rate": 1040.0}],
            customer_ref="3300000009", reference="QB-1", details=details)
        return http.posts[0][1]

    body = posted(QuoteDetails(valid_until="2027-01-31", note="Payment terms: 30 days"))
    assert body["expiry_date"] == "2027-01-31"
    assert body["notes"] == "Payment terms: 30 days"
    assert body["reference_number"] == "QB-1" and "terms" not in body
    for nothing in (None, QuoteDetails()):
        assert not {"expiry_date", "notes", "terms"} & set(posted(nothing))


def test_create_sales_quotes_posts_the_resolved_item_ids_and_the_reference():
    created = {"estimate_id": "77", "estimate_number": "EST-000123",
               "customer_name": "Pitti Engineering Ltd",
               "line_items": [{"item_id": "4400000001"}]}
    svc, http = _service(routes={"/estimates": _estimates([])},
                         writes={"/estimates": FakeResponse({"code": 0,
                                                             "estimate": created})})
    est = svc.create_sales_quotes(
        "Pitti Engineering Ltd",
        [{"code": "CNMG120408KCP25", "itemId": "4400000001", "qty": 10, "rate": 1250.0}],
        customer_ref="3300000009", reference="QB-01234-abcd1234")
    assert est.number == "EST-000123" and est.already_existed is False
    _, body = http.posts[0]
    assert body["customer_id"] == "3300000009"
    assert body["reference_number"] == "QB-01234-abcd1234"
    assert body["line_items"] == [{"item_id": "4400000001", "quantity": "10",
                                   "rate": "1250.0"}]


# ── refusals: nothing is invented to make a write succeed ───────────────────
def test_an_estimate_without_a_contact_id_is_refused_not_guessed_by_name():
    svc, http = _service()
    with pytest.raises(ZohoWriteRefused):
        svc.create_sales_quotes("Pitti Engineering Ltd", [{"code": "X", "itemId": "1",
                                                       "qty": 1, "rate": 10}],
                            reference="r")
    assert http.posts == [], "a refusal must not have reached Zoho"


def test_an_estimate_without_a_reference_is_refused_as_unrecheckable():
    svc, http = _service()
    with pytest.raises(ZohoWriteRefused):
        svc.create_sales_quotes("Pitti", [{"code": "X", "itemId": "1", "qty": 1, "rate": 10}],
                            customer_ref="9")
    assert http.posts == []


def test_lines_not_in_these_books_are_refused_and_named():
    svc, http = _service(routes={"/estimates": _estimates([])})
    with pytest.raises(ZohoWriteRefused) as e:
        svc.create_sales_quotes("Pitti", [{"code": "MISSING-1", "itemId": None,
                                       "qty": 1, "rate": 10}],
                            customer_ref="9", reference="r")
    assert e.value.codes == ["MISSING-1"]
    assert http.posts == []


def test_an_unpriced_line_is_refused_rather_than_priced_by_zoho():
    """Sending no rate lets Zoho fill one in from the item master — a number the
    salesperson never agreed to, on a document the customer will read."""
    svc, http = _service(routes={"/estimates": _estimates([])})
    with pytest.raises(ZohoWriteRefused) as e:
        svc.create_sales_quotes("Pitti", [{"code": "CNMG", "itemId": "44", "qty": 1,
                                       "rate": None}],
                            customer_ref="9", reference="r")
    assert e.value.codes == ["CNMG"]
    assert http.posts == []


# ── idempotency ─────────────────────────────────────────────────────────────
def test_sending_the_same_quote_twice_returns_the_first_estimate():
    prior = {"estimate_id": "77", "estimate_number": "EST-000123",
             "reference_number": "QB-1-abcd", "customer_name": "Pitti",
             "line_items": [{"item_id": "44"}]}
    svc, http = _service(routes={"/estimates": _estimates([prior])})
    est = svc.create_sales_quotes("Pitti", [{"code": "CNMG", "itemId": "44", "qty": 1,
                                         "rate": 10}],
                              customer_ref="9", reference="QB-1-abcd")
    assert est.number == "EST-000123" and est.already_existed is True
    assert http.posts == [], "the pre-flight found it; nothing may be created again"


def test_a_revision_reference_is_not_the_first_documents_reference():
    """An amended quote goes out under ``<reference>-r2``, and the pre-flight
    must not hand it the revision-1 document: the whole point of the suffix is
    that Zoho *creates* the amended estimate. The re-check is exact on the
    reference, so a server that answered the filter loosely would still not
    match — and a match here would record the new content against the old
    number, which is what happened before revisions existed."""
    prior = {"estimate_id": "77", "estimate_number": "EST-000123",
             "reference_number": "QB-1-abcd", "customer_name": "Pitti",
             "line_items": [{"item_id": "44"}]}
    created = {"estimate_id": "78", "estimate_number": "EST-000124",
               "reference_number": "QB-1-abcd-r2", "customer_name": "Pitti",
               "line_items": [{"item_id": "44"}]}
    svc, http = _service(routes={"/estimates": _estimates([prior])},
                         writes={"/estimates": FakeResponse({"code": 0,
                                                             "estimate": created})})
    est = svc.create_sales_quotes("Pitti", [{"code": "CNMG", "itemId": "44", "qty": 1,
                                         "rate": 12}],
                              customer_ref="9", reference="QB-1-abcd-r2")
    assert est.number == "EST-000124" and est.already_existed is False
    assert http.posts[0][1]["reference_number"] == "QB-1-abcd-r2"


# ── failure modes ───────────────────────────────────────────────────────────
def test_auth_failure_reads_as_books_unavailable():
    svc, _ = _service(token_body={"error": "invalid_client"})
    with pytest.raises(ZohoUnavailable):
        svc.get_item("CNMG120408KCP25")


def test_auth_failure_makes_available_false_rather_than_raising():
    svc, _ = _service(token_body={"error": "invalid_client"})
    assert svc.available is False


class Throttled(FakeBooks):
    """Every read refused by the rate limiter, however many times it is asked."""

    def get(self, url, params=None, headers=None, **kw):
        self.gets.append((url, dict(params or {})))
        return FakeResponse({}, status=429)


def test_a_rate_limited_read_is_unavailable_not_a_wrong_price():
    svc = ZohoBooksService(credentials=CREDS, http=Throttled())
    with pytest.raises(ZohoUnavailable):
        svc.get_item("CNMG120408KCP25")


def test_a_rate_limited_write_is_settled_by_reading_not_by_waiting_and_re_sending():
    """Same verdict as before this test was rewritten, reached the opposite way.

    It used to assert ZohoWriteRefused on the reasoning that "a 429 is the
    limiter declining the call outright, so nothing was written". That is not
    knowable from here — a front end can throttle a call its own backend has
    already accepted — and the transport no longer claims it. The refusal now
    comes from evidence instead: the write is abandoned as uncertain, the
    settle read looks for the reference, and it is the read finding nothing
    that says nothing landed.

    Which is why the post count is asserted too. The old assertion would still
    have passed against a transport that waited out the backoff and sent the
    estimate a second time.
    """
    svc, http = _service(routes={"/estimates": _estimates([])},
                         writes={"/estimates": FakeResponse({}, status=429)})
    with pytest.raises(ZohoWriteRefused):
        svc.create_sales_quotes("Pitti", [{"code": "C", "itemId": "44", "qty": 1, "rate": 10}],
                            customer_ref="9", reference="r")
    assert len(http.posts) == 1, "the estimate must not be sent a second time"


def test_a_write_is_never_replayed_after_a_server_error():
    """The central rule. A 5xx cannot be told from a write that landed and lost
    its response, so replaying it is how one quote becomes two estimates."""
    svc, http = _service(routes={"/estimates": _estimates([])},
                         writes={"/estimates": FakeResponse(None, status=503)})
    with pytest.raises(ZohoWriteRefused):
        svc.create_sales_quotes("Pitti", [{"code": "C", "itemId": "44", "qty": 1, "rate": 10}],
                            customer_ref="9", reference="r")
    assert len(http.posts) == 1, "the write must be attempted exactly once"


def test_an_estimate_zoho_created_but_could_not_describe_is_found_by_reading():
    """HTTP 201 with a body that will not parse — the document is in the books.

    An intercepting proxy or a truncated transfer is enough. Reported as a
    refusal, which is what it was, the desk is told the estimate does not exist
    while it sits under its reference in the customer's ledger, and the quote
    stays DRAFT: a salesperson who re-keys it by hand or tells the customer the
    send failed has been given the wrong answer by the platform. The status had
    already said the call landed, so the only honest next move is the read.
    """
    landed = {"estimate_id": "77", "estimate_number": "EST-000900",
              "reference_number": "QB-9-zz", "line_items": [{"item_id": "44"}]}
    seen = {"n": 0}

    def estimates(params):
        seen["n"] += 1
        return _estimates([] if seen["n"] == 1 else [landed])

    svc, http = _service(routes={"/estimates": estimates},
                         writes={"/estimates": FakeResponse(None, status=201)})
    est = svc.create_sales_quotes("Pitti", [{"code": "C", "itemId": "44", "qty": 1, "rate": 10}],
                              customer_ref="9", reference="QB-9-zz")
    assert est.number == "EST-000900" and est.already_existed is True
    assert len(http.posts) == 1, "the estimate must not be sent a second time"
    assert seen["n"] == 2, "the answer has to come from a read, not from a guess"


def test_a_forbidden_estimate_is_settled_by_reading_rather_than_declared_unwritten():
    """403, which Books is not documented to send and an edge in front of it is.

    This used to fall past the auth branch into "Zoho refused the estimate —
    nothing was written" with no read behind it. The gateway that can answer
    401 after the backend accepted the call answers 403 the same way, so the
    settle read is what decides, exactly as it does for the 401.
    """
    svc, http = _service(routes={"/estimates": _estimates([])},
                         writes={"/estimates": FakeResponse(
                             {"message": "Forbidden"}, status=403)})
    with pytest.raises(ZohoWriteRefused) as e:
        svc.create_sales_quotes("Pitti", [{"code": "C", "itemId": "44", "qty": 1, "rate": 10}],
                            customer_ref="9", reference="QB-9-zz")
    assert len(http.posts) == 1, "the estimate must not be sent a second time"
    # Refused in the end, but on evidence: the read looked and found nothing,
    # which is the only thing that makes "send it again" safe to say.
    assert "safe" in str(e.value)


def test_a_network_timeout_is_settled_by_reading_not_by_sending_again():
    """The estimate did land. Re-sending would duplicate it; reporting failure
    would leave a real document nobody knows about."""
    landed = {"estimate_id": "77", "estimate_number": "EST-000900",
              "reference_number": "QB-9-zz", "line_items": [{"item_id": "44"}]}
    seen = {"n": 0}

    def estimates(params):
        seen["n"] += 1
        # Empty on the pre-flight, present once the lost write has landed.
        return _estimates([] if seen["n"] == 1 else [landed])

    def die(_body):
        raise TimeoutError("connection timed out")

    svc, http = _service(routes={"/estimates": estimates}, writes={"/estimates": die})
    est = svc.create_sales_quotes("Pitti", [{"code": "C", "itemId": "44", "qty": 1, "rate": 10}],
                              customer_ref="9", reference="QB-9-zz")
    assert est.number == "EST-000900" and est.already_existed is True
    assert len(http.posts) == 1


def test_a_timeout_that_left_nothing_behind_is_refused_as_safe_to_retry():
    def die(_body):
        raise TimeoutError("connection timed out")

    svc, _ = _service(routes={"/estimates": _estimates([])}, writes={"/estimates": die})
    with pytest.raises(ZohoWriteRefused) as e:
        svc.create_sales_quotes("Pitti", [{"code": "C", "itemId": "44", "qty": 1, "rate": 10}],
                            customer_ref="9", reference="QB-9-zz")
    assert "safe" in str(e.value)


def test_a_timeout_that_cannot_be_re_read_is_reported_as_unknown():
    """The one outcome that is neither success nor failure. It must not be
    rounded to either, and it must carry the reference to look up."""
    calls = {"n": 0}

    def estimates(params):
        calls["n"] += 1
        if calls["n"] == 1:
            return _estimates([])
        return None                      # non-JSON: the re-read fails too

    def die(_body):
        raise TimeoutError("connection timed out")

    svc, _ = _service(routes={"/estimates": estimates}, writes={"/estimates": die})
    with pytest.raises(ZohoWriteUnknown) as e:
        svc.create_sales_quotes("Pitti", [{"code": "C", "itemId": "44", "qty": 1, "rate": 10}],
                            customer_ref="9", reference="QB-9-zz")
    assert e.value.reference == "QB-9-zz"
    assert "QB-9-zz" in str(e.value)


# ── the item write, and the same three outcomes ─────────────────────────────
def test_an_uncertain_item_write_is_settled_by_reading_not_by_sending_again():
    """A 5xx on the item POST cannot be told from an item that was created and
    lost its reply, so the read settles it and the item that is there is
    reported — the same rule the estimate write follows."""
    svc, http = _service(routes={"/items": _items([ITEM])},
                         writes={"/items": FakeResponse(None, status=503)})
    item = svc.create_item("CNMG120408KCP25", "CNMG 120408 KCP25", 1250.0)
    assert item.in_books is True and item.item_id == "4400000001"
    assert len(http.posts) == 1, "the write must be attempted exactly once"


def test_an_item_zoho_refused_and_never_stored_is_refused_and_named():
    """Zoho answered and said no, and the re-read finds nothing under the code —
    so nothing was written, and the line that has to be fixed is named."""
    refusal = FakeResponse({"code": 1001, "message": "Invalid value passed for sku"},
                           status=400)
    svc, http = _service(routes={"/items": _items([])}, writes={"/items": refusal})
    with pytest.raises(ZohoWriteRefused) as e:
        svc.create_item("CNMG120408KCP25", "CNMG 120408 KCP25")
    assert e.value.codes == ["CNMG120408KCP25"]
    assert len(http.posts) == 1


def test_an_item_write_that_cannot_be_re_read_is_reported_as_unknown():
    """Neither success nor failure: the POST's fate is in doubt and the lookup
    that would settle it failed too. It must name the code to look up, because
    looking it up in Zoho is the only thing that resolves this state."""
    svc, _ = _service(routes={"/items": None},        # non-JSON: the re-read fails too
                      writes={"/items": FakeResponse(None, status=503)})
    with pytest.raises(ZohoWriteUnknown) as e:
        svc.create_item("CNMG120408KCP25", "CNMG 120408 KCP25")
    assert "CNMG120408KCP25" in str(e.value)


def test_an_item_that_exists_but_is_archived_is_refused_not_called_created():
    """Zoho refuses the duplicate SKU and the re-read finds the item inactive.
    Returning it would report a create that did not happen, for an item that
    still cannot be put on an estimate."""
    refusal = FakeResponse({"code": 1001, "message": "Item with same name exists"},
                           status=400)
    svc, _ = _service(routes={"/items": _items([dict(ITEM, status="inactive")])},
                      writes={"/items": refusal})
    with pytest.raises(ZohoWriteRefused) as e:
        svc.create_item("CNMG120408KCP25", "CNMG 120408 KCP25")
    assert e.value.codes == ["CNMG120408KCP25"]
    assert "inactive" in str(e.value)


def test_a_transport_fault_on_an_item_write_is_settled_by_reading_not_by_sending_again():
    """A dropped connection never reaches the transport's retry logic, so it
    used to leave ``create_item`` unwrapped and surface as a 500 — no outcome
    the caller could act on, for a write that had in fact landed."""
    def die(_body):
        raise TimeoutError("connection timed out")

    svc, http = _service(routes={"/items": _items([ITEM])}, writes={"/items": die})
    item = svc.create_item("CNMG120408KCP25", "CNMG 120408 KCP25", 1250.0)
    assert item.in_books is True and item.item_id == "4400000001"
    assert len(http.posts) == 1, "the write must be attempted exactly once"


def test_a_fault_on_both_the_item_write_and_the_settling_read_is_unknown():
    """The realistic shape of a dropped connection, and the one the settle path
    kept missing: the fault that loses the write has not healed a moment later,
    so the read meant to settle it faults too. That read used to escape
    ``_recover_item``'s ``except ZohoError`` unwrapped — a 500, with the quote
    line stuck on CREATING because nothing cleared it."""
    def die(_body):
        raise TimeoutError("connection timed out")

    svc, http = _service(routes={"/items": die}, writes={"/items": die})
    with pytest.raises(ZohoWriteUnknown) as e:
        svc.create_item("CNMG120408KCP25", "CNMG 120408 KCP25")
    assert "CNMG120408KCP25" in str(e.value)
    assert len(http.posts) == 1, "the write must be attempted exactly once"


def test_an_uncertain_item_write_the_read_proves_never_landed_is_safe_to_retry():
    """The read succeeded and found nothing. That is evidence, not an absence of
    it — reporting UNKNOWN here would discard what the read just established and
    send someone hunting Zoho by hand. The estimate path reaches the same verdict
    on the same evidence, and a caller cannot tell the two writes apart."""
    svc, http = _service(routes={"/items": _items([])},
                         writes={"/items": FakeResponse(None, status=503)})
    with pytest.raises(ZohoWriteRefused) as e:
        svc.create_item("CNMG120408KCP25", "CNMG 120408 KCP25")
    assert e.value.codes == ["CNMG120408KCP25"]
    assert "safe" in str(e.value)
    assert len(http.posts) == 1


def test_a_malformed_price_fails_loudly_rather_than_becoming_a_number():
    """``float('1,250.00')`` raises and ``float('')`` raises; the danger is a
    value that parses into something plausible and wrong. Money goes through the
    ingestion parser, and an unusable one stops the line."""
    svc, _ = _service(routes={"/items": _items([dict(ITEM, rate="1,250.00")])})
    with pytest.raises(ZohoUnavailable):
        svc.get_item("CNMG120408KCP25")


def test_a_malformed_payload_shape_does_not_become_a_priced_line():
    svc, _ = _service(routes={"/items": {"code": 0, "items": "not-a-list"}})
    with pytest.raises(ZohoUnavailable):
        svc.get_item("CNMG120408KCP25")
