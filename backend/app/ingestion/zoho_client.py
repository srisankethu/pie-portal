"""Live Zoho Books read client.

Read-only by construction: every call is a GET, and no method here can create,
update or delete anything in Zoho. The platform treats Zoho as the system of
record and never writes back.

Four things about the Books API shape the design:

1. **Data centre matters.** A refresh token issued in one DC (``.in``, ``.com``,
   ``.eu``, ``.com.au``, ``.jp``) is rejected by every other, and the token host
   is different from the API host. Both are configurable.
2. **List endpoints omit line items.** ``/invoices`` and ``/bills`` return
   summary rows; the lines a signal is computed from only appear on the detail
   record. So a pull is one list call per page plus one detail call per
   document, which is why the history window exists.
3. **Drafts and voids are not trade.** They are excluded, so a cancelled
   invoice never counts as revenue a customer stopped spending.
4. **The API is rate limited, and one call per document adds up fast.** Calls
   are therefore *paced* to stay under the limit rather than fired as fast as
   the network allows, and a 429 is backed off in tens of seconds — a rate
   limiter is not a transient fault, and retrying a second later just burns the
   retry budget. A pull that is throttled out anyway is resumable: the caller
   supplies a ``skip`` predicate for documents it already holds, so the next
   attempt pays only for what is missing.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Iterable, Iterator, Optional

from .. import cache as app_cache
from ..clock import utc_stamp
from ..config import settings
from .errors import (IngestionError, SourceAuthError, SourceScopeError,
                     SourceThrottleError, SourceWriteUncertain)

log = logging.getLogger("pie_portal.zoho")

# ``skip(doc_id, last_modified) -> bool``: True when the caller already holds
# this document unchanged and the detail call can be spared.
SkipPredicate = Callable[[str, str], bool]

# Invoice/bill statuses that do not represent real trade.
_EXCLUDED_INVOICE_STATUS = {"draft", "void"}
_EXCLUDED_BILL_STATUS = {"draft", "void"}
#: A draft credit note has been given to nobody and a void one has been taken
#: back. Neither ever reduced a receivable, so neither belongs in a
#: reconstruction of what was owed.
_EXCLUDED_CREDIT_NOTE_STATUS = {"draft", "void"}
#: Same two as every other document: a drafted or voided credit is not money
#: given back, so as far as this platform is concerned it never happened.
_EXCLUDED_VENDOR_CREDIT_STATUS = {"draft", "void"}

# ── the source's own clock ──────────────────────────────────────────────────
#
# ``created_time`` is when the *book* recorded a record, as against when the
# commercial fact happened (``date``) and when this platform synced it (the
# row's own ``created_at``). It is the point-in-time engine's only visibility
# clock: ``normalize._recorded_at`` reads exactly this key, and a record that
# reaches it without one is excluded from quote-diagnosis evidence and counted
# as excluded — never dated from its own ``date``, because a bill dated before
# a quote but entered three weeks after it is not evidence the quoter had.
# Dropping it in a projection does not make the engine wrong, it makes it
# blind, and nothing fails while it happens: the sync reports success, the rows
# are written, the numbers are right, and every quote line comes back
# INSUFFICIENT_EVIDENCE. Three projections here carried it and the rest did
# not, for exactly that reason.
#
# So every projection below copies it, under this name, off whichever payload
# that projection already reads — and where Zoho sends none, nothing is put in
# its place. One endpoint in this client genuinely has no such field:
# ``/locations`` returns no ``created_time`` on any row (measured against the
# live SLS Engineers book, 2026-09-19; the endpoint offers no ``created_time``
# sort either, unlike every other list this client calls), so
# ``list_locations`` carries none and a location reaches ``normalize`` with no
# stamp. That gap is the API's, and it stays visible as one.
#
# ``created_time_formatted`` — Zoho's rendering of the same instant under this
# book's locale — is dropped everywhere, for the reason the custom-field twins
# below are: the value travels, the rendering does not.

# ── a record's own custom fields, whichever way Zoho spelled them ────────────
#
# What an administrator configured on this book, read off one record and handed
# to ``normalize`` under the envelope key it already reads. Carried, never
# interpreted: nothing in this platform reads a key out of the bag to decide a
# number, and mapping a source key onto a concept the platform reasons with is
# a separate, versioned exercise.
#
# **Zoho publishes them in two different shapes, and which one arrives is a
# property of the endpoint rather than of the module.** Measured against the
# live SLS Engineers book (2026-09-18), not assumed:
#
# * **List rows** — ``/items``, ``/estimates``, ``/salesorders``,
#   ``/purchaseorders``, ``/bills`` — flatten each field onto the record as
#   ``cf_<api_name>``, with two derived twins beside it,
#   ``cf_<api_name>_formatted`` and ``cf_<api_name>_unformatted``. There is no
#   ``custom_fields`` array on a list row.
# * **Detail records** — ``/estimates/{id}``, ``/bills/{id}``, ``/items/{id}``
#   — carry **no flat key at all**. They carry a ``custom_fields`` array of
#   objects (``label``, ``api_name``, ``value``, ``value_formatted``,
#   ``data_type``) and a ``custom_field_hash`` holding the flattened spelling.
# * **Contacts**, list and detail alike, only ever use the array and the hash.
#
# That difference is not academic: ``_item_payload`` read ``cf_item_type`` off
# the record, which is right for ``list_items`` and reads ``None`` for every
# item ``get_item`` fetches — so the master-read race this projection exists to
# repair wrote a product row with no taxonomy on it. Reading both shapes here
# is what fixes it, and it is why the two typed item fields below come through
# this function rather than off the record.
#
# **The key is the api name.** The label ("Vendor Internal Doc Reference #") is
# a human string an administrator can rename at any time, and a key that moves
# when somebody edits a caption is not a key. The api name is what Zoho itself
# uses for the flattened spelling and in ``custom_field_hash``, so the same
# record read through a list row and through its detail produces byte-identical
# bytes — which is the property a bag stored on every sync has to have.
#
# **The twins are one field, not three.** ``cf_x_unformatted`` is the field's
# own value and ``cf_x_formatted`` is Zoho's rendering of it under this book's
# locale — the same class of field as ``total_formatted`` and
# ``created_time_formatted``, which every projection here has always dropped.
# They are identical on a dropdown and genuinely differ on a date
# (``cf_vendor_internal_doc_date``: ``17/09/2026`` against ``2026-09-17``), so
# the *value* is taken and the rendering is not: one entry per field the
# administrator configured, holding what they entered. Nothing is narrowed —
# no configured field loses its value — and the array's ``value`` is the same
# string, which is what keeps the two shapes agreeing.
#
# A twin is only treated as one when its base key is on the record too, so a
# field genuinely named ``cf_notes_formatted`` still travels as itself.
_CUSTOM_FIELD_PREFIX = "cf_"
_CUSTOM_FIELD_TWINS = ("_formatted", "_unformatted")

#: Item custom fields this projection deliberately does not copy onto a product
#: row. ``cf_end_customer`` is a lookup onto a customer: copying it would put a
#: customer's identity on a catalogue row that every reader of the catalogue
#: can see, which is ``trust/``'s concern and is not solved by carrying it here
#: first. Named rather than filtered by shape, because the list row that most
#: items arrive on carries no ``data_type`` to filter on — and named here
#: rather than in ``normalize``, which must not hold one source's vocabulary.
#: ``test_the_customer_lookup_on_an_item_is_not_copied_onto_the_product`` pins
#: it. Every other field on an item travels, including one configured tomorrow.
_ITEM_FIELDS_NOT_COPIED = frozenset({"cf_end_customer"})


def _flattened_custom_fields(record: dict[str, Any]) -> dict[str, Any]:
    """The flattened spelling — top-level ``cf_`` keys and ``custom_field_hash``."""
    flat: dict[str, Any] = {}
    for source in (record, record.get("custom_field_hash")):
        if isinstance(source, dict):
            for key, value in source.items():
                if isinstance(key, str) and key.startswith(_CUSTOM_FIELD_PREFIX):
                    flat.setdefault(key, value)
    out: dict[str, Any] = {}
    for key, value in flat.items():
        if any(key.endswith(t) and key[: -len(t)] in flat
               for t in _CUSTOM_FIELD_TWINS):
            continue
        out[key] = flat.get(f"{key}_unformatted", value)
    return out


def _listed_custom_fields(record: dict[str, Any]) -> dict[str, Any]:
    """The ``custom_fields`` array, keyed on each field's api name."""
    out: dict[str, Any] = {}
    for field in record.get("custom_fields") or []:
        if not isinstance(field, dict):
            continue
        api_name = str(field.get("api_name") or "")
        if api_name:
            out.setdefault(api_name, field.get("value"))
    return out


def source_attributes(record: dict[str, Any]) -> dict[str, Any]:
    """This record's own custom fields, keyed on api name, values verbatim.

    Both shapes are read and merged, so a caller never has to know which
    endpoint its record came from. A blank is left in place rather than
    dropped: "absent stays absent" is ``normalize._source_attributes``' rule
    and it owns it, so this function translates the wire shape and decides
    nothing else.
    """
    found = _flattened_custom_fields(record)
    for api_name, value in _listed_custom_fields(record).items():
        found.setdefault(api_name, value)
    return found



@dataclass(frozen=True)
class ZohoCredentials:
    """One tenant's Zoho identity — everything that varies per organization.

    Deliberately narrow: pull tuning (pacing, retries, page size, history
    window) stays a shared, global operational setting in ``config.py``, since
    it's infrastructure behaviour, not an account identity. Only what actually
    differs between two Zoho Books organizations lives here.
    """

    organization_id: str          # the Zoho Books org id, NOT the platform's
    client_id: str
    client_secret: str
    refresh_token: str
    accounts_base: str = "https://accounts.zoho.in"
    api_base: str = "https://www.zohoapis.in/books/v3"
    #: Where these values were configured, in words, for the one message that
    #: has to send somebody to the right screen. Always a stored connection now
    #: (there is no environment fallback): an owner told to check
    #: ``ZOHO_ACCOUNTS_BASE`` — a variable — about a connection they typed into a
    #: form would go looking for something that has no bearing on it and cannot
    #: be edited from where they are, so the message names the connection.
    configured_in: str = "this connection"


# ── what Zoho's token endpoint is actually telling you ──────────────────────
#
# One sentence used to be appended to every refusal here — "check that
# ZOHO_ACCOUNTS_BASE matches the data centre the account belongs to" — and it is
# right for exactly one of these codes. For the most common one it is actively
# harmful: ``invalid_client_secret`` is Zoho saying it recognised the client id
# and rejected the *secret*, which means the data centre it was asked at is the
# one setting already known to be right. An owner who follows that advice
# switches the DC, the refresh token then fails as unknown there too, and one
# fixable connection has become two broken settings.
#
# Keyed by Zoho's own ``error`` string so a code this map does not know falls
# through to a fallback that names all three parts rather than picking one.
_TOKEN_ERROR_HELP: dict[str, str] = {
    "invalid_client_secret": (
        "Zoho recognised the client id and rejected the secret, so the data "
        "centre is not what is wrong here. Either the secret does not match the "
        "client id, or it was copied from another data centre's console — one "
        "client keeps its id everywhere but has a separate secret per data "
        "centre — or the refresh token was issued by a different client, which "
        "is what replacing only the token leaves behind. Rotate again, "
        "supplying the client id and secret alongside the token."),
    "invalid_client": (
        "Zoho does not recognise this client id at {accounts}. Either it is "
        "mistyped, or the app is registered in a different data centre from the "
        "one set in {configured_in}."),
    "invalid_code": (
        "Zoho rejected the refresh token itself — revoked, already replaced, or "
        "issued in a different data centre, since a token from one is refused by "
        "every other. The data centre is set in {configured_in} and is currently "
        "{accounts}."),
}

_TOKEN_ERROR_FALLBACK = (
    "Zoho refused the sign-in without saying which part of it failed. The "
    "client id, the client secret and the refresh token must all come from one "
    "app in one data centre; that data centre is set in {configured_in} and is "
    "currently {accounts}.")

#: Zoho's name for the refresh throttle, spelled exactly as the token endpoint
#: returns it. Capitalised, with a space, unlike every OAuth code beside it —
#: because it is not an OAuth code at all. Zoho issues at most ten access
#: tokens per refresh token per ten minutes and answers the eleventh with this,
#: which means it is the one entry in this map that is **not** about a
#: credential: nothing is wrong with the grant and nothing about it should be
#: changed. Classified as a throttle for that reason (see ``_access_token``),
#: so the sync stops to resume rather than sending an owner to rotate a secret
#: that is correct — a rotation that would spend more of the very quota that is
#: exhausted, and keep the connection shut for longer than doing nothing.
_TOKEN_THROTTLE_ERROR = "Access Denied"

_TOKEN_ERROR_HELP[_TOKEN_THROTTLE_ERROR] = (
    "This is Zoho's refresh throttle, not a rejected credential: it allows ten "
    "access tokens per refresh token per ten minutes, and this run asked for "
    "one too many. The connection is fine and nothing needs to be changed — "
    "rotating it now would spend the same quota and keep it shut. Wait ten "
    "minutes and sync again.")


#: The same endpoint, the same error strings, a different thing sent — so for
#: one code the sentence above is wrong rather than merely unhelpful. A
#: *one-time grant code* is exchanged here too (``oauth.exchange_code``), and
#: ``invalid_code`` against one means something an owner can actually act on:
#: a code is single-use and lives for minutes, so it is nearly always spent or
#: stale, not "revoked". Telling somebody their refresh token was revoked when
#: they had just pasted a fresh grant code is what sends them to regenerate the
#: Self Client — replacing a client pair that was correct.
#:
#: An *override* map, not a second copy: only ``invalid_code`` reads differently
#: between the two grants, and ``invalid_client``, ``invalid_client_secret`` and
#: the throttle say the same thing whichever was sent.
_CODE_ERROR_HELP: dict[str, str] = {
    "invalid_code": (
        "Zoho rejected the grant code. A code is single-use and expires in "
        "minutes, so this is almost always one that has already been exchanged, "
        "one that sat too long between Generate Code and here, or one generated "
        "in a different data centre — the one set in {configured_in} is "
        "currently {accounts}. Generate a fresh code for the same Self Client "
        "and paste it straight away."),
}


def token_error_help(error: Any, *, accounts_base: str, configured_in: str,
                     grant_type: str = "refresh_token") -> str:
    """What to actually go and change, for one Zoho token-endpoint refusal.

    ``grant_type`` is what was *sent*, spelled as OAuth spells it, because the
    remedy for a refused credential depends on which one it was.
    """
    key = str(error or "").strip()
    template = None
    if grant_type == "authorization_code":
        template = _CODE_ERROR_HELP.get(key)
    if template is None:
        template = _TOKEN_ERROR_HELP.get(key, _TOKEN_ERROR_FALLBACK)
    return template.format(accounts=accounts_base, configured_in=configured_in)


# ── the access token, shared by every source in a run ───────────────────────
#
# Zoho issues at most ten access tokens per refresh token per ten minutes, and
# each one is good for an hour — so a whole sync should need exactly one. It was
# asking for twenty, and the eleventh came back ``Access Denied``.
#
# The cause was a cache on the wrong object. ``jobs.execute_sync`` builds a
# fresh source per window (``source_for``) and that is correct — each source
# carries its own listing state, and ``modified_since`` in particular is a
# per-window high-water mark that would skip records if it leaked into the next
# window. But the token cache lived on the instance too, so it died with the
# window: nineteen windows plus the reference pass, times a company, against a
# quota of ten. Every construction site pays it — a Check button, a ping, a
# scope probe — which is why the fix is a cache the sources share rather than a
# source they share.
#
# Keyed on what the credential *authenticates as*, hashed: the same tuple
# ``merge_credentials`` uses to decide two rows hold one secret, so three
# companies under one grant hold one token between them, which is the entire
# point of merging them. The data centre is in the key because the same secret
# against another host is a different token. The organization id is deliberately
# **not**: the token belongs to the grant, not to the book, and keying by book
# would spend three refreshes to hold three copies of one token.
#
# Re-derivable by construction, so it obeys ``cache.py``'s rule that nothing may
# be true only inside a cache: drop it and the next call mints another.
#
# Entries are locked; the *refresh* is not. Two threads that miss together — a
# sync and somebody pressing Check — will both mint one, and that is the
# deliberate choice: holding a lock across a network call would serialise the
# pull behind it, and the cost of losing that race is one extra token against a
# quota of ten. What it must not become is a lock-free path that misses every
# time, which is the twenty-refresh bug this replaced.
_TOKEN_CACHE = app_cache.register(app_cache.Cache(
    "zoho_access_token", maxsize=64, ttl_seconds=3600))


class ZohoError(IngestionError):
    """A Zoho call failed. Carries the API's own message where there is one.

    Subclasses of the neutral taxonomy in ``ingestion/errors.py``, so the sync
    layer reacts to the *kind* of failure without knowing which system raised
    it; the Zoho names stay because callers and tests already catch them.
    """


class ZohoAuthError(ZohoError, SourceAuthError):
    """Credentials were rejected — wrong DC, revoked token, or bad client."""


class ZohoThrottleError(ZohoError, SourceThrottleError):
    """The rate limiter won. Distinct from other failures because the remedy is
    different: wait and resume, rather than fix a credential."""


class ZohoWriteUncertain(ZohoError, SourceWriteUncertain):
    """A write was sent and its outcome is unknown.

    Raised instead of retrying when a non-idempotent call fails in a way that
    cannot distinguish "Zoho never saw it" from "Zoho did it and the answer was
    lost": a dropped connection, a 429, a 5xx, a 401 or 403 whose body does not
    say the endpoint was outside the grant, and a 2xx whose body this adapter
    cannot read as a created record. Replaying any of those is how one quote
    becomes two estimates in a customer's inbox, so the caller is told the truth
    and given a way to look the record up instead.

    That list read "a 5xx, or a dropped connection" while the 401 and 429
    branches were still re-sending on their own reasoning. It is written out in
    full here because this docstring is where a caller deciding what to catch
    looks, and a taxonomy that under-reports its own membership invites exactly
    the second settlement path ``_request`` exists to make unnecessary.

    The last member arrived the same way the first two did — by someone reading
    the list back against the code. A 201 with a truncated body is Zoho saying
    the estimate exists; parsing it was what failed, and reporting that as
    "refused" is the one answer in this taxonomy that asserts nothing was
    written about a record that is there.
    """


class ZohoScopeError(ZohoAuthError, SourceScopeError):
    """The credentials are fine; this *endpoint* was not granted.

    A subclass of ``ZohoAuthError`` so nothing that already handles an auth
    failure stops working, but distinguishable because the remedy is completely
    different. A revoked token means re-authorise the connection; a missing
    scope means re-authorise it **asking for one more permission**, and telling
    somebody to check their client secret when the secret is correct is how an
    afternoon disappears.

    Zoho signals this as HTTP 401 with body code 57 on one endpoint while every
    other endpoint keeps working — which is exactly what a fresh, valid token
    with a narrow grant looks like.
    """

    def __init__(self, message: str, *, path: str, scope: Optional[str]) -> None:
        super().__init__(message, path=path, scope=scope)


#: Which OAuth scope each list endpoint needs, so a 401 can name the missing
#: permission instead of describing the symptom. Keyed on the first path
#: segment because detail calls (``customerpayments/12345``) need the same one.
SCOPE_FOR_PATH: dict[str, str] = {
    "contacts": "ZohoBooks.contacts.READ",
    "items": "ZohoBooks.settings.READ",
    "invoices": "ZohoBooks.invoices.READ",
    "creditnotes": "ZohoBooks.creditnotes.READ",
    # Locations and per-location stock both sit behind the settings scope, the
    # same one the item master already needs — so a connection that can read
    # items can read where they sit.
    "locations": "ZohoBooks.settings.READ",
    "itemdetails": "ZohoBooks.settings.READ",
    "bills": "ZohoBooks.bills.READ",
    "customerpayments": "ZohoBooks.customerpayments.READ",
    "purchaseorders": "ZohoBooks.purchaseorders.READ",
    "salesorders": "ZohoBooks.salesorders.READ",
    # Quotes. Zoho's noun for the document is "estimate" and the endpoint is
    # named for it; everything past this module calls it a quote, because the
    # other connectors do.
    #
    # Read back to settle a write, and to refuse a duplicate before sending — so
    # this one is needed by the *write* path too, even though it is a GET, and it
    # probes like any other read.
    "estimates": "ZohoBooks.estimates.READ",
    "vendorpayments": "ZohoBooks.vendorpayments.READ",
    # Credit taken back from a supplier. Its own scope, not `bills` — a
    # connection that reads bills perfectly still 401s here.
    "vendorcredits": "ZohoBooks.vendorcredits.READ",
    "users": "ZohoBooks.users.READ",
}

#: The same map for the writes, keyed the same way. Separate because a path is
#: not enough to name the grant: ``POST /items`` and ``GET /items`` are two
#: different permissions behind one word, and a single table keyed by path can
#: only hold one of them. It cannot feed ``probe_paths`` either — there is no
#: way to ask "may I create?" that does not create something.
WRITE_SCOPE_FOR_PATH: dict[str, str] = {
    "estimates": "ZohoBooks.estimates.CREATE",
    "items": "ZohoBooks.settings.CREATE",
}


def scope_for_path(path: str, verb: str = "GET") -> Optional[str]:
    """The scope a call needs, which depends on the verb as well as the path.

    Defaulted to ``GET`` so every existing read caller is unchanged. A refusal
    that names the wrong scope sends an owner to grant a permission they
    already hold, and then to conclude the platform is broken.
    """
    head = path.lstrip("/").split("/", 1)[0].split("?", 1)[0]
    if verb.upper() != "GET":
        return WRITE_SCOPE_FOR_PATH.get(head)
    return SCOPE_FOR_PATH.get(head)


#: Paths that cannot answer on their own — they need ids a previous call
#: produced, and a probe is meant to cost one request and carry no state.
_UNPROBEABLE = frozenset({"itemdetails"})


def probe_paths() -> dict[str, str]:
    """One cheap listing per distinct scope: ``{scope: path to ask it with}``.

    Derived from ``SCOPE_FOR_PATH`` rather than written out a second time, so an
    endpoint cannot be added with a scope the check never probes. First entry
    wins, which is why this returns a *scope* map and not a path map:
    ``settings.READ`` gates items, locations and per-location stock alike, and
    asking three times triples the cost of the answer without changing it.
    """
    out: dict[str, str] = {}
    for path, scope in SCOPE_FOR_PATH.items():
        if path not in _UNPROBEABLE:
            out.setdefault(scope, path)
    return out


class ZohoTransport:
    """Authenticated, paced, retrying HTTP against one Zoho Books company.

    Everything true of *any* Books call lives here: exchanging the refresh
    token, staying under the rate limit, backing off a 429, telling a missing
    scope apart from a bad token, and turning Zoho's own error body into the
    taxonomy above.

    It is a class of its own so the Quote Builder's write adapter
    (``zoho_books_service.ZohoBooksService``) shares it instead of growing a
    second OAuth stack. Two auth paths against one API is how a rotated
    credential ends up applied on one side and stale on the other.

    ``_request`` is method-aware on purpose. A GET may be replayed freely, so it
    keeps the full retry budget. Anything else is sent exactly once: a dropped
    connection, a 429 and a 5xx raise ``ZohoWriteUncertain``, and so do a 401
    and a 403 — unless Zoho's body says the endpoint was never in the grant,
    which is the one refusal that is definite about having refused before
    acting. So does an answer in the 2xx band that cannot be read back as a
    created record, because the status has already said the call landed.
    Uncertain hands the caller the only safe way to learn what happened, which
    is to read the record back.

    That paragraph used to end "replayed only where the request provably never
    reached the books — a rejected token, a rate-limit refusal", and neither of
    those is provable from here. A gateway can mint a 401 after the backend has
    accepted the call, and a front end can throttle a call its backend already
    took; both are the same bytes as the case where nothing happened.
    ``erp/transport.py`` — the same discipline written later, for the five other
    ERPs — refuses both readings, and one quote becoming two estimates in a
    customer's books is far too expensive for the two transports to hold two
    policies about it.
    """

    #: Methods safe to replay. Everything else goes exactly once, whatever the
    #: failure looks like — the failures that look safest to re-send are
    #: precisely the ones that duplicate a document.
    _REPLAYABLE = frozenset({"GET"})

    def __init__(self, http: Any = None,
                 credentials: Optional[ZohoCredentials] = None) -> None:
        # Credentials are required and come from the stored, per-organization
        # connection (``connections.credentials_for``). There is no environment
        # fallback: a multi-tenant platform cannot read one tenant's Zoho grant
        # from a process-wide ``ZOHO_*`` variable, and every real caller already
        # passes the decrypted credential for the connection it means.
        if credentials is None:
            raise ValueError(
                "ZohoTransport requires credentials for a specific connection. "
                "Add the company under Settings → Connections; there is no "
                "environment-variable fallback.")
        creds = credentials
        self._creds = creds
        self._base = creds.api_base.rstrip("/")
        self._accounts = creds.accounts_base.rstrip("/")
        self._org = creds.organization_id
        self._http = http                      # injectable for tests
        # The token itself lives in ``_TOKEN_CACHE``, keyed by this: the
        # credential's identity, hashed, so the key names the grant without
        # holding the secret. Computed once — the credential cannot change
        # under a source.
        self._token_key = app_cache.fingerprint(
            "zoho-access-token", creds.client_id, creds.client_secret,
            creds.refresh_token, self._accounts)
        self._last_call_at: float = 0.0
        # Observable so a sync run can report what the pull actually cost.
        self.calls = 0
        # Fetch-time SSRF guard over the two owner-supplied hosts this talks to
        # (accounts_base for tokens, api_base for data). Storage-time validation
        # proved them public when saved; this re-checks just before egress, so a
        # host repointed at an internal address since is refused. Only when we
        # own the socket — an injected transport (a test) has none to protect.
        from .url_safety import FetchGuard
        self._fetch_guard = FetchGuard() if http is None else None

    # ── transport ────────────────────────────────────────────────────────────
    def _client(self):
        if self._http is None:
            import httpx

            self._http = httpx.Client(timeout=settings.ZOHO_TIMEOUT_SECONDS)
        return self._http

    def _guard_fetch(self, url: str) -> None:
        """Refuse egress to an internal address, re-checked at request time."""
        if self._fetch_guard is None:
            return
        from .url_safety import UnsafeSourceUrl

        try:
            self._fetch_guard.check(url, field="Zoho URL")
        except UnsafeSourceUrl as e:
            raise ZohoError(str(e)) from e

    def _require_credentials(self) -> None:
        missing = [
            name
            for name, value in (
                ("organization_id", self._org),
                ("client_id", self._creds.client_id),
                ("client_secret", self._creds.client_secret),
                ("refresh_token", self._creds.refresh_token),
            )
            if not value
        ]
        if missing:
            raise ZohoAuthError(
                "Zoho credentials are incomplete — missing: " + ", ".join(missing))

    def _access_token(self) -> str:
        """Exchange the refresh token for an access token, cached until expiry.

        Zoho access tokens last an hour; refreshing on every call would burn the
        (limited) refresh quota for no benefit. Cached per credential rather
        than per source, because that is how Zoho meters the quota and because a
        run holds twenty sources — see the note above ``_TOKEN_CACHE``.
        """
        cached = _TOKEN_CACHE.get(self._token_key)
        if cached is not app_cache.MISS:
            token, expires_at = cached
            if time.monotonic() < expires_at:
                return token
        self._require_credentials()
        self._guard_fetch(f"{self._accounts}/oauth/v2/token")
        # **In the body, not the query string.** These four values are the whole
        # credential: anyone holding the refresh token and the client secret can
        # read this company's books. httpx logs every request URL at INFO, so as
        # query parameters they were written verbatim to stdout, to the log file,
        # and — once a run's log was kept with the run — into the database and
        # onto a screen. A form body is what OAuth specifies anyway; the query
        # string was the accident.
        resp = self._client().post(
            f"{self._accounts}/oauth/v2/token",
            data={
                "refresh_token": self._creds.refresh_token,
                "client_id": self._creds.client_id,
                "client_secret": self._creds.client_secret,
                "grant_type": "refresh_token",
            },
        )
        try:
            body = resp.json()
        except ValueError:
            raise ZohoAuthError(f"Token endpoint returned non-JSON (HTTP {resp.status_code})")
        token = body.get("access_token")
        if not token:
            # Zoho reports auth problems in the body, often with HTTP 200.
            error = body.get("error") or body
            # Zoho's own sentence about what went wrong, where it sent one.
            # Discarding it is how "You have made too many requests
            # continuously. Please try again after some time." reached an owner
            # as "Zoho refused the sign-in without saying which part of it
            # failed" — a fallback asserting the absence of the very evidence
            # the line above had just thrown away (CLAUDE.md §1).
            description = str(body.get("error_description") or "").strip()
            detail = f"Could not obtain an access token: {error}."
            if description:
                detail += f" Zoho said: {description}"
            detail += " " + token_error_help(
                error, accounts_base=self._accounts,
                configured_in=self._creds.configured_in)
            # A throttle and a rejected credential need opposite responses —
            # wait, versus go and change something — so they are different
            # classes, and the sync layer reads the class, not the sentence.
            if str(error).strip() == _TOKEN_THROTTLE_ERROR:
                raise ZohoThrottleError(detail)
            raise ZohoAuthError(detail)
        # Refresh a minute early so a call never races the expiry. Monotonic,
        # for the reason ``cache.py`` gives about its own TTL: a clock
        # adjustment must not resurrect a dead token or discard a live one.
        expires_at = time.monotonic() + max(60, int(body.get("expires_in", 3600))) - 60
        _TOKEN_CACHE.set(self._token_key, (str(token), expires_at))
        return str(token)

    def _forget_access_token(self) -> None:
        """Drop the shared token after Zoho has rejected it.

        Shared, so this is not bookkeeping on one object: a revoked token is
        dead for every source built from the same credential, and leaving it in
        the cache would hand it to the next window to be refused again.
        """
        _TOKEN_CACHE.invalidate(self._token_key)

    # ── throttling ───────────────────────────────────────────────────────────
    def _sleep(self, seconds: float) -> None:
        """Single seam for every wait, so tests can run the real retry logic."""
        if seconds > 0:
            time.sleep(seconds)

    def _pace(self) -> None:
        """Hold calls to ZOHO_REQUESTS_PER_MINUTE.

        Staying under the limit is worth far more than recovering from it: a
        pull is thousands of calls, and one 429 used to end the whole run.
        """
        rpm = settings.ZOHO_REQUESTS_PER_MINUTE
        if rpm <= 0 or self._last_call_at == 0.0:
            return
        self._sleep(self._last_call_at + (60.0 / rpm) - time.monotonic())

    @staticmethod
    def _retry_after(resp: Any) -> Optional[float]:
        """Zoho's own instruction, when it sends one, beats any guess."""
        try:
            raw = (getattr(resp, "headers", None) or {}).get("Retry-After")
            return max(0.0, float(raw)) if raw is not None else None
        except (TypeError, ValueError):
            return None

    def _request(self, method: str, path: str, *, json: Any = None,
                 **params: Any) -> dict[str, Any]:
        """One authenticated call, with retry bounded by what the method allows."""
        url = f"{self._base}/{path.lstrip('/')}"
        self._guard_fetch(url)
        params = {k: v for k, v in params.items() if v is not None}
        params["organization_id"] = self._org
        verb = method.upper()
        replayable = verb in self._REPLAYABLE

        last: Optional[str] = None
        throttled = False
        attempts = max(1, settings.ZOHO_MAX_RETRIES)
        for attempt in range(attempts):
            token = self._access_token()
            self._pace()
            kwargs: dict[str, Any] = {
                "params": params,
                "headers": {"Authorization": f"Zoho-oauthtoken {token}"},
            }
            if json is not None:
                kwargs["json"] = json
            # Both resolved outside the try: building the client sends
            # nothing and neither does looking up the method on it, so a
            # failure in either must not be reported as a write of unknown
            # fate. An injected transport missing the verb is a programming
            # error here, and dressing it as "check Zoho before sending it
            # again" sends someone to hunt a ledger for a record that was
            # never on the wire.
            client = self._client()
            send = getattr(client, verb.lower())
            try:
                resp = send(url, **kwargs)
            except Exception as e:                           # noqa: BLE001
                # A fault on this side of the answer is the same unknown as a
                # 5xx: the request may well have been received, acted on, and
                # answered into a socket that had gone. Raised raw it reaches a
                # write caller as a bare connection error, which reads as
                # "nothing happened" — which is why both write paths in
                # ``zoho_books_service`` grew a trailing ``except Exception``
                # that settles by reading. The fault belongs in the taxonomy
                # here, not in a second settlement path at each call site.
                if replayable:
                    raise
                raise ZohoWriteUncertain(
                    f"Zoho did not answer {verb} {path} ({type(e).__name__}: {e}). "
                    "Whether the record was written cannot be told from here, so it "
                    "has not been sent again — check Zoho before sending it again."
                ) from e
            self._last_call_at = time.monotonic()
            self.calls += 1

            # 403 alongside 401 because the argument for the 401 is about the
            # hop that answers, not about Zoho: a gateway, WAF or proxy in front
            # of the books can mint either one *after* the backend has accepted
            # the call. Books itself signals auth as 401 and nothing in this
            # repo has seen it send a 403 — which is the reason to cover it
            # rather than a reason not to. ``erp/transport.py`` pairs the two
            # without that proof; a 403 arriving here from an edge it did not
            # name would otherwise have fallen to the generic branch below and
            # been reported to a salesperson as "Zoho said no, nothing was
            # written", with no read to back the claim up.
            if resp.status_code in (401, 403):
                if not replayable:
                    # A write gets one attempt, so every answer it is ever going
                    # to get has to be read out of this one response.
                    scope = self._scope_refusal(path, verb, resp)
                    if scope is not None:
                        # Zoho declined before acting on the call, so this one
                        # is definite: nothing was written, and the owner needs
                        # a permission rather than a lookup. The read path below
                        # asks the same question only on the *second* refusal,
                        # and the difference in ordering is deliberate on both
                        # sides. A retry costs a read nothing, so it is worth
                        # minting one fresh token to rule out the cheap
                        # explanation before blaming the grant; a write never
                        # reaches a second attempt, so an answer only reachable
                        # from there is an answer never reached at all — and a
                        # connection simply missing estimates.CREATE would be
                        # reported as "may or may not have been written" for a
                        # call that certainly was not.
                        raise scope
                    self._forget_access_token()
                    # Everything else these two can mean is ambiguous. It is
                    # *usually* "nothing happened" — but only usually: a gateway
                    # can mint one after the backend accepted the call, and
                    # re-sending on that reading is how one quote becomes two.
                    # The token is dead for every source built on this
                    # credential either way, so it goes; the request does not.
                    raise ZohoWriteUncertain(
                        f"Zoho answered HTTP {resp.status_code} to {verb} {path} and the "
                        "access token has been dropped, but the call has not been sent "
                        "again — whether the record was written cannot be told from "
                        "here. Check Zoho before sending it again.")
                # Token may have been revoked mid-run; drop the cache and retry
                # once.
                self._forget_access_token()
                last = f"HTTP {resp.status_code} (unauthorized)"
                if attempt == 0:
                    continue
                # A *second* refusal on a freshly minted token is not a bad
                # token — the token endpoint just issued it. It is this endpoint
                # being outside the grant, and Zoho says so in the body.
                scope = self._scope_refusal(path, verb, resp)
                if scope is not None:
                    raise scope
                raise ZohoAuthError(
                    "Zoho rejected the access token. Confirm the refresh token, the "
                    "client credentials and the data centre all belong to the same account.")
            if resp.status_code == 429:
                if not replayable:
                    # Not "the limiter refused the call outright", which is what
                    # this branch used to assume. A front end can throttle a
                    # call its own backend has already accepted, and from here
                    # that is the same 429; waiting and re-sending bets a
                    # customer's books on the other reading.
                    raise ZohoWriteUncertain(
                        f"Zoho rate-limited {verb} {path} (HTTP 429). Whether the "
                        "record was written cannot be told from here, so it has not "
                        "been sent again — check Zoho before sending it again.")
                throttled = True
                last = "HTTP 429 (rate limited)"
                delay = self._retry_after(resp)
                if delay is None:
                    delay = min(settings.ZOHO_MAX_BACKOFF_SECONDS,
                                settings.ZOHO_THROTTLE_BACKOFF_SECONDS * (2 ** attempt))
                log.warning("zoho %s: rate limited, waiting %.0fs (attempt %d/%d)",
                            path, delay, attempt + 1, attempts)
                self._sleep(delay)
                continue
            if resp.status_code >= 500:
                if not replayable:
                    raise ZohoWriteUncertain(
                        f"Zoho returned HTTP {resp.status_code} to {verb} {path}. "
                        "Whether the record was written cannot be told from here, so "
                        "it has not been retried — check Zoho before sending again.")
                last = f"HTTP {resp.status_code}"
                self._sleep(min(settings.ZOHO_MAX_BACKOFF_SECONDS, 2 ** attempt))
                continue
            # Past every branch above, the status is in the 2xx band for a
            # 2xx answer and Zoho has therefore *taken* the call. Whatever goes
            # wrong from here is about reading the answer, not about whether
            # there is a record — and for a write those are opposite outcomes.
            # An unreadable 201 was the last member of the set the
            # ``ZohoWriteUncertain`` docstring writes out in full that still
            # left as a definite refusal: a truncating proxy on a POST that
            # created the estimate gave the desk "Zoho refused the estimate",
            # no settle read, and a quote left DRAFT beside a document sitting
            # in the customer's books under its reference.
            accepted = not replayable and 200 <= resp.status_code < 300
            try:
                body = resp.json()
            except ValueError as e:
                if accepted:
                    raise ZohoWriteUncertain(
                        f"Zoho answered HTTP {resp.status_code} to {verb} {path} and the "
                        "body could not be read. The status says the call reached the "
                        "books, so whether the record was written cannot be told from "
                        "here — check Zoho before sending it again.") from e
                raise ZohoError(f"Zoho returned non-JSON for {path} (HTTP {resp.status_code})")
            # Split from the status check below so the two stay distinguishable:
            # an error code in the body of a 2xx is Zoho's own application
            # answering, and that one really is definite. Only the status half
            # is ambiguous, and only a 2xx status this adapter cannot read as a
            # created record — a 202, say — reaches it.
            if body.get("code", 0) not in (0, None):
                raise ZohoError(
                    f"Zoho error on {path}: {body.get('message') or resp.status_code}")
            if resp.status_code not in (200, 201):
                if accepted:
                    raise ZohoWriteUncertain(
                        f"Zoho answered HTTP {resp.status_code} to {verb} {path}, which "
                        "this adapter cannot read as a created record. The status says "
                        "the call reached the books, so whether the record was written "
                        "cannot be told from here — check Zoho before sending it again.")
                raise ZohoError(
                    f"Zoho error on {path}: {body.get('message') or resp.status_code}")
            return body

        if throttled:
            raise ZohoThrottleError(
                f"Zoho rate limited the pull at {path} and did not recover after "
                f"{attempts} attempts. Everything fetched so far has been kept — run the "
                "sync again later and it will resume from where it stopped.")
        raise ZohoError(f"Zoho call to {path} failed after retries ({last}).")

    def _get(self, path: str, **params: Any) -> dict[str, Any]:
        return self._request("GET", path, **params)

    def _scope_refusal(self, path: str, verb: str,
                       resp: Any) -> Optional[ZohoScopeError]:
        """The error for "this endpoint was never in the grant", or None.

        One construction, because both 401 branches in ``_request`` can reach
        this conclusion and a second copy of the sentence would drift from the
        first. Named for the hook that does this job in ``erp/transport.py``; it
        takes the verb as well because a Zoho grant is per verb — ``POST items``
        and ``GET items`` are two permissions behind one word.

        Errs towards None the way that hook does: calling a revoked credential a
        missing permission sends an owner to widen a grant that is already wide.
        """
        scope = scope_for_path(path, verb)
        if not scope or not self._is_scope_refusal(resp):
            return None
        return ZohoScopeError(
            f"Zoho refused {path}: this connection was not granted "
            f"{scope}. The credentials are valid — everything else "
            f"is still readable. Re-authorise the connection with "
            f"{scope} added to the scope list to enable it.",
            path=path, scope=scope)

    @staticmethod
    def _is_scope_refusal(resp: Any) -> bool:
        """Whether a 401 body says "not authorized for this" rather than "bad token".

        Zoho uses code 57 for an out-of-scope call. The message is also matched
        because the code has moved between editions before, and treating an
        unparseable body as a scope problem would mislabel a genuinely revoked
        token — so this errs towards *not* claiming a scope issue.
        """
        try:
            body = resp.json()
        except Exception:                                    # noqa: BLE001
            return False
        if not isinstance(body, dict):
            return False
        if body.get("code") == 57:
            return True
        return "not authorized" in str(body.get("message") or "").lower()

    # ── health ───────────────────────────────────────────────────────────────
    def ping(self) -> dict[str, Any]:
        """Verify credentials and the organization id without pulling data."""
        body = self._get("organizations")
        orgs = body.get("organizations") or []
        match = next((o for o in orgs if str(o.get("organization_id")) == str(self._org)), None)
        return {
            "authenticated": True,
            "organization_id": self._org,
            "organization_found": match is not None,
            "organization_name": (match or {}).get("name"),
            "currency": (match or {}).get("currency_code"),
            # Zoho knows which zone the books are kept in; asking the operator
            # to type it again is asking them to get it wrong.
            "time_zone": (match or {}).get("time_zone"),
            # And which country they are kept in — the statutory screens gate
            # on it (commercial/jurisdiction), and Zoho states it on the same
            # organization profile the zone comes from.
            "country": (match or {}).get("country"),
            "visible_organizations": [
                {"organization_id": str(o.get("organization_id")), "name": o.get("name")}
                for o in orgs
            ],
        }

    def probe_scopes(self) -> list[dict[str, Any]]:
        """Ask Zoho, one listing per scope, what this grant can actually reach.

        ``ping`` cannot answer this and never could. It reads ``organizations``,
        which sits behind no scope at all — so a connection granted nothing but
        the login still pings green, which is precisely what a half-granted
        token looks like right up until the sync fails on it.

        Three answers, not two. A refusal is a definite no and a listing that
        returns is a definite yes, but a 5xx, a timeout or a throttle is
        ``None`` — *unknown*. Reporting an endpoint that could not be reached as
        granted is the benign default this codebase refuses to take: the caller
        is told which questions went unanswered rather than being handed a pass
        built out of missing evidence.

        Costs one call per granted scope and three per refused one (Zoho's 401
        is retried once against a freshly minted token before it counts as a
        scope refusal), so it belongs on a deliberate act — connecting,
        rotating, or pressing Check — and not on a page load.
        """
        probes = probe_paths()
        results: list[dict[str, Any]] = []
        for index, (scope, path) in enumerate(probes.items()):
            granted: Optional[bool]
            detail: Optional[str]
            try:
                self._get(path, per_page=1)
                granted, detail = True, None
            except ZohoScopeError as e:
                granted, detail = False, str(e)
            except ZohoAuthError:
                # The credential itself is the problem, so every remaining probe
                # would return the same answer for a reason that has nothing to
                # do with scopes. Raised rather than recorded ten times over.
                raise
            except ZohoThrottleError as e:
                # Every remaining probe would meet the same limiter, and each
                # one pays the full backoff before saying so. Stop, and mark
                # what was never asked as unknown rather than implying it passed.
                results.extend(
                    {"scope": s, "endpoint": p, "granted": None, "detail": str(e)}
                    for s, p in list(probes.items())[index:])
                break
            except ZohoError as e:
                granted, detail = None, f"{type(e).__name__}: {e}"
            results.append({"scope": scope, "endpoint": path,
                            "granted": granted, "detail": detail})
        return results


class ZohoApiSource(ZohoTransport):
    """Read-only Zoho Books client.

    Read-only by construction: every call it makes is a GET, and no method here
    can create, update or delete anything. The write side is
    ``zoho_books_service.ZohoBooksService``, which shares only the transport.

    ``since`` bounds how far back documents are pulled. When omitted it falls
    back to ``ZOHO_SYNC_FROM`` and then to the rolling ``ZOHO_HISTORY_DAYS``
    window, so an operator can choose an explicit start date per run without
    changing configuration.
    """

    def __init__(self, http: Any = None, since: Optional[date] = None,
                 credentials: Optional[ZohoCredentials] = None,
                 until: Optional[date] = None) -> None:
        super().__init__(http=http, credentials=credentials)
        self._since = since or configured_since()
        # Upper bound of the window this source reads. Set when a long pull is
        # split into calendar slices so each one asks Zoho for its own months
        # instead of every source walking the whole ledger.
        self._until = until
        # ── incremental listing ─────────────────────────────────────────────
        #
        # ``{document kind: the modification stamp its listing may stop at}``.
        # Set by ``SyncService`` on a nightly pull, so the listing sorts by
        # modification time and stops as soon as it reaches what the last
        # finished listing saw, instead of paging through every document in the
        # history window to discover that almost none of them moved.
        #
        # Per kind, not one stamp for the pull: invoices and bills move at
        # different rates, and a single mark would either re-list one of them
        # needlessly or — far worse — skip the other's changes.
        #
        # Empty for a full pass. A full pass costs those list calls on purpose:
        # it is the only thing that sees the *whole* book, and so the only thing
        # that can notice a document Zoho no longer has.
        self.modified_since: dict[str, str] = {}
        # Forces the complete, date-ordered listing even when a high-water mark
        # is available — the weekly reconciliation.
        self._full_listing = False
        self.documents_fetched = 0
        self.documents_resumed = 0
        # How many listings stopped early, for the run summary: a nightly pull
        # that reports zero of these did not go incremental and nobody would
        # otherwise know why it took an hour.
        self.listings_short_circuited = 0
        # ── what the listing saw, for mirroring ──────────────────────────────
        #
        # Every document id Zoho currently reports as real trade inside this
        # pull's window, per document kind — including the ones the resume
        # cursor then skipped. That inclusion is the whole point: a resumed
        # pull *yields* almost nothing, so a caller that reconciled against
        # what it received would conclude the entire book had been deleted.
        self.listed: dict[str, set[str]] = {}
        # Kinds whose listing ran to the end without raising. Only these may be
        # reconciled — a pull that was throttled out halfway saw part of the
        # book, and treating the part it missed as deleted would destroy real
        # history on a bad network day.
        self.listing_complete: set[str] = set()
        # Paths whose listing hit ``ZOHO_MAX_PAGES`` with more pages behind it.
        # A capped generator ends exactly like a finished one — the ``for``
        # simply runs out — so without this the two were indistinguishable to
        # the code that marks a listing complete, and the deletion sweep then
        # read every document past the cap as one Zoho had deleted. The
        # warning below was the only witness, and a log line is not a guard.
        self.truncated: set[str] = set()

    def _paginate(self, path: str, key: str, **params: Any) -> Iterator[dict[str, Any]]:
        """Yield every record across pages, bounded by ZOHO_MAX_PAGES.

        Reaching the cap is recorded in ``truncated`` rather than only logged:
        the two listing-complete sites consult it, because a listing that was
        cut off at page N is not evidence about anything on page N+1.
        """
        for page in range(1, settings.ZOHO_MAX_PAGES + 1):
            body = self._get(path, page=page, per_page=settings.ZOHO_PAGE_SIZE, **params)
            if key not in body:
                # An answer that is not a list is not an empty list. Read as
                # one, the deletion sweep would retire everything held.
                self.truncated.add(path)
                log.warning("zoho %s: the reply carried no %r on page %d, so "
                            "this listing is not treated as complete.",
                            path, key, page)
                return
            rows = body.get(key) or []
            for row in rows:
                yield row
            ctx = body.get("page_context") or {}
            if not ctx.get("has_more_page") or not rows:
                return
        self.truncated.add(path)
        log.warning("zoho %s: stopped at the ZOHO_MAX_PAGES limit (%d) — raise it if "
                    "the account has more history than that. This listing is NOT "
                    "treated as complete, so nothing past the cap is retired.",
                    path, settings.ZOHO_MAX_PAGES)


    # ── pulls (the ZohoSource protocol) ──────────────────────────────────────
    def list_contacts(self) -> Iterable[dict[str, Any]]:
        # ``Status.All`` is already Zoho's default for contacts — stated
        # explicitly so a change to that default cannot quietly start dropping
        # every dormant account, the way ``/items`` drops inactive stock.
        for c in self._paginate("contacts", "contacts", contact_type="customer",
                                filter_by="Status.All"):
            yield {
                "contact_id": str(c.get("contact_id")),
                # When the book itself recorded it. See "the source's own clock".
                "created_time": c.get("created_time"),
                "contact_name": c.get("contact_name") or c.get("company_name") or "",
                # The identity layer's strongest customer key. Zoho names it
                # gst_no on the India edition; other editions omit it entirely,
                # which the matcher treats as "no evidence", not "no match".
                "gst_no": c.get("gst_no") or c.get("gst_treatment_gstin"),
                "status": (c.get("status") or "active"),
                # Whatever this book configured on a contact. Contacts are the
                # one module that never flattens: the list row carries the
                # array and the hash, so a projection reading `cf_` keys off
                # it would find nothing at all.
                "source_attributes": source_attributes(c),
            }

    def list_items(self) -> Iterable[dict[str, Any]]:
        """The whole item master, **including inactive items.**

        ``filter_by`` is not optional here. Zoho's ``/items`` endpoint defaults
        to ``Status.Active``, and a distributor deactivates an item the moment
        the line is discontinued — but the bills and invoices that reference it
        do not disappear with it. Without this parameter every historical line
        for a retired item is skipped as UNKNOWN_PRODUCT, and because bills are
        where cost comes from, the effect is silently missing *margin* on real
        trade rather than a visibly missing item.

        Verified against a live book: ``Status.Inactive`` on 4U Precision
        returns pages of genuine tooling that ``Status.Active`` does not.

        Inactive items are stored with ``status`` as Zoho reports it, so they
        are still marked inactive downstream — the point is that they exist to
        be resolved against, not that they are treated as live.
        """
        for i in self._paginate("items", "items", filter_by="Status.All"):
            yield self._item_payload(i)

    def get_item(self, item_id: str) -> Optional[dict[str, Any]]:
        """One item by id, in exactly the shape ``list_items`` yields.

        The escape hatch for the master-read race. ``run_reference`` reads the
        item list once, at the start of a pull; the document stages run for
        minutes after it, against a live book where people are working. An item
        created between the two — created 12:48, invoiced 13:14, both inside
        one run, on a real Tuesday — is on the invoice and not in the master,
        and until this existed the only outcome was a placeholder row and an
        UNKNOWN_PRODUCT skip for an item that demonstrably exists.

        Answers ``None`` for an item Zoho no longer holds, because for the
        caller that is not an error: it is the one fact that separates "fetch
        it and carry on" from "this really was deleted, placeholder it". Auth
        and throttle failures still raise — a rate limit is a reason to stop
        the pull, never a reason to conclude an item does not exist.
        """
        try:
            payload = self._get(f"items/{item_id}")
        except (ZohoAuthError, ZohoThrottleError):
            raise
        except ZohoError:
            return None
        item = payload.get("item")
        if not item:
            return None
        return self._item_payload(item)

    @staticmethod
    def _item_payload(i: dict[str, Any]) -> dict[str, Any]:
        """One master item, as this source reports it.

        Shared by the list pull and the by-id fetch so the two cannot drift: a
        product row must look the same whether the master listing carried it or
        a document forced it to be fetched — otherwise the racing case would
        write a subtly different record and no test comparing either path alone
        would notice.
        """
        # Read once, off whichever shape this record arrived in: the master
        # list flattens its custom fields onto the row and `get_item` does not
        # carry a flat key at all. The two typed fields below come out of the
        # same reading, which is what keeps the racing by-id fetch from writing
        # a product with no taxonomy on it.
        custom = {key: value for key, value in source_attributes(i).items()
                  if key not in _ITEM_FIELDS_NOT_COPIED}
        return {
                "item_id": str(i.get("item_id")),
                # When the book itself recorded it. See "the source's own clock".
                "created_time": i.get("created_time"),
                "name": i.get("name") or "",
                # The identity layer's item key. Often blank in Zoho — an item
                # with no SKU simply gets no suggestion, which is the honest
                # outcome rather than a guess from the name.
                "sku": i.get("sku"),
                "unit": i.get("unit"),
                "hsn_or_sac": i.get("hsn_or_sac") or i.get("hsn_code"),
                # The catalogue's own line for this item, where the books use
                # Zoho's Inventory categories. Measured against the live
                # masters it is set on **none** of them — 0 of 800 on SLS
                # Engineers, 0 of 400 on 4U Precision — because the feature is
                # not turned on. Kept because it costs nothing, is a person's
                # answer where it exists, and reads as "no answer" otherwise;
                # but the HSN map is what actually places an item here, not the
                # fallback it was described as.
                "category_name": i.get("category_name") or i.get("category"),
                # Who makes the item. The one curated field these masters really
                # do keep — 67% of SLS items and 92% of 4U's, and *clean*: six
                # distinct principals in one book and two in the other, with no
                # spelling variants at all. It matters because it has no sync
                # horizon: an item sold today out of stock bought four years ago
                # has no bill inside the window and therefore no vendor, but it
                # still knows whose product it is. See
                # ``commercial/principals.py`` for where that fallback applies
                # and, more importantly, where it does not.
                #
                # ``brand`` is a *different* Zoho field, and these books do not
                # use it — 0 of 800 items on SLS Engineers, 3 of 400 on 4U
                # Precision. It is read behind ``manufacturer`` rather than
                # dropped because it costs nothing and a book that starts
                # filling it in should not need a code change to be heard. This
                # is the only place the two are weighed against each other:
                # everything downstream sees one value under one name, so
                # nothing else has to know there were two candidates.
                "manufacturer": i.get("manufacturer") or i.get("brand"),
                # The taxonomy somebody in this business actually maintains.
                # Two custom fields, both on the *list* payload the master pull
                # already reads, so this costs no extra call:
                #
                # * ``cf_item_type`` — the tool class. Insert, Drill, Endmill,
                #   Tap, Toolbit, Tool Holder, Measuring Instrument.
                # * ``cf_item_category`` — the operation. Milling, Holemaking,
                #   Threading, Turning, Toolholding, Grooving & Parting,
                #   General.
                #
                # Neither is ``category_name``, which is Zoho's own Inventory
                # category and is set on none of these items. Measured on the
                # live SLS master (2026-08-30): both present on 23 of 23 items
                # sampled across two distant slices of the name-sorted list,
                # against 0 of 800 for ``category_name``.
                #
                # Raw, and interpreted at read time, for exactly the reason
                # ``category`` and ``manufacturer`` are: the map from these
                # words onto anything the platform reasons with is policy, it
                # is versioned, and a value rewritten at sync time could never
                # be re-read under a corrected map without a full re-sync.
                #
                # Named ``source_item_*`` and not ``item_*``: this payload
                # already carries ``item_type``, which is Zoho's own
                # inventory-versus-service kind. The first cut of this used the
                # short name, the later key silently overwrote the earlier one,
                # and both fields read None.
                #
                # It is a person's answer, not a verified fact, and the
                # difference is visible in the data: "HSS Taper Shank Reamer
                # Dia 10mm" is filed Tap / Threading, and a reamer is neither.
                # Carry it as evidence about an item; do not gate on it.
                "source_item_type": custom.get("cf_item_type"),
                "source_item_category": custom.get("cf_item_category"),
                # Every other field this book keeps on an item, verbatim. The
                # two above keep their own keys because they have typed columns
                # and readers; they are not removed from the bag, because the
                # bag is what the source holds and a reader of it should not
                # have to know which two this platform happened to promote.
                "source_attributes": custom,
                # Three more item custom fields exist on this book, and what
                # is said about them here changed when the bag above landed.
                #
                # ``cf_bin_location`` and ``cf_catalog_status`` are configured
                # — both active in the field definitions — and set on 0 of the
                # 23 items sampled. Zoho omits an unset custom field entirely,
                # so absent here means unset rather than unconfigured. They now
                # travel in the bag the day somebody fills them in, with no
                # code change, which is the whole point of it. Promoting either
                # to a typed column is still a separate decision, and
                # ``cf_catalog_status`` needs one care when it is taken: it is
                # a dropdown whose *definition* defaults to REGULAR, so a
                # missing value must not be read as REGULAR — that is the
                # benign default this codebase refuses everywhere else. The bag
                # cannot make that mistake, because an unset field is absent
                # from it rather than defaulted into it.
                #
                # ``cf_estimate_delivery_date`` is a real lead-time signal and
                # is the first evidence found for decision 016, which is open.
                # It travels in the bag as data; *reading* it — persisting it
                # as a promised date anything computes from — still belongs in
                # that decision, and nothing here interprets it.
                #
                # ``cf_end_customer`` is the one that does not travel. See
                # ``_ITEM_FIELDS_NOT_COPIED``.
                "status": (i.get("status") or "active"),
                # Stock travels on the item list Zoho already returns, so this
                # costs nothing extra. Passed through raw — including the blank
                # reorder_level, which normalisation must not read as zero.
                "stock_on_hand": i.get("stock_on_hand"),
                "available_stock": i.get("available_stock"),
                "actual_available_stock": i.get("actual_available_stock"),
                "reorder_level": i.get("reorder_level"),
                "purchase_rate": i.get("purchase_rate"),
                "track_inventory": i.get("track_inventory"),
                "item_type": i.get("item_type"),
        }

    #: How many item ids one ``itemdetails`` call carries. Zoho accepts a list;
    #: batching is the whole reason per-location stock is affordable at all —
    #: the per-item detail endpoint would be one call per item, which on an
    #: 800-line master is 800 calls a sync to answer a question about three
    #: branches.
    #:
    #: 100, raised from 25 after a live book grew past 15,000 items: at 25 that
    #: is 608 calls, and at the pacer's 90 a minute the stock stage alone ran
    #: for the better part of half an hour on a sync whose documents took
    #: thirty seconds. The ids travel in the query string, which is what keeps
    #: this from being larger still — a Zoho item id is 19 characters, so 100
    #: of them plus separators is about 2 KB of URL, comfortably inside every
    #: limit in the path. Do not raise it without redoing that arithmetic.
    ITEM_DETAIL_BATCH = 100

    def list_locations(self) -> Iterable[dict[str, Any]]:
        """Where this company trades from.

        Small, unpaginated in practice, and read once per sync. On this book it
        returns three: a head office, a branch in another state with its own
        GSTIN, and an inactive godown nested under the head office.

        **No ``created_time``, and that is the endpoint rather than this
        projection.** ``/locations`` sends none on any row — the one list in
        this client that does not — so a location reaches ``normalize`` with no
        source clock and nothing is substituted for it. See "the source's own
        clock" above before adding one.
        """
        for loc in self._paginate("locations", "locations"):
            yield {
                "location_id": str(loc.get("location_id")),
                "location_name": loc.get("location_name") or "",
                "type": loc.get("type"),
                # Zoho nests one location under another. Passed through so a
                # roll-up can avoid counting a godown inside the head office
                # that already contains it.
                "parent_location_id": (str(loc["parent_location_id"])
                                       if loc.get("parent_location_id") else None),
                "is_location_active": loc.get("is_location_active"),
                "is_primary_location": loc.get("is_primary_location"),
                "tax_reg_no": loc.get("tax_reg_no"),
            }

    def list_item_locations(self, item_ids: list[str]) -> Iterable[dict[str, Any]]:
        """Per-location stock for the given items, in batches.

        The item *list* endpoint the master pull already reads carries only the
        organization-wide totals; ``locations`` appears on the detail payload.
        Rather than fetching one detail per item, ids go to ``itemdetails`` in
        batches of ``ITEM_DETAIL_BATCH``.

        Yields one row per (item, location) pair, so a caller never has to know
        the batching happened.

        One dead id must not cost the whole stage. Zoho answers a batch that
        names any nonexistent item with a single 404 — "Resource does not
        exist" — for the *entire* call, and it does not say which id it means.
        Before this was contained, one item deleted between the master pull and
        this stage failed per-location stock for every company, every sync,
        identically: the same three SUPPLY_STAGE_FAILED rows, until someone
        found the one id by hand. A failing batch is bisected instead, so the
        cost of a dead id is O(log batch) extra calls and exactly the dead ids
        are dropped — logged, never silently.

        Throttle and auth failures are not bisected: a rate limit refuses every
        call equally, and halving the batch would turn one clear signal into a
        storm of doomed requests.
        """
        for start in range(0, len(item_ids), self.ITEM_DETAIL_BATCH):
            batch = item_ids[start:start + self.ITEM_DETAIL_BATCH]
            if not batch:
                continue
            yield from self._item_locations_batch(list(batch))

    def _item_locations_batch(self, batch: list[str]) -> Iterator[dict[str, Any]]:
        try:
            payload = self._get("itemdetails", item_ids=",".join(batch))
        except (ZohoAuthError, ZohoThrottleError):
            raise
        except ZohoError as e:
            if len(batch) == 1:
                log.warning("zoho itemdetails: dropping item %s (%s) — it has "
                            "stock history but no longer answers by id",
                            batch[0], e)
                return
            mid = len(batch) // 2
            yield from self._item_locations_batch(batch[:mid])
            yield from self._item_locations_batch(batch[mid:])
            return
        yield from self._item_locations_rows(payload)

    @staticmethod
    def _item_locations_rows(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
        for item in (payload.get("items") or []):
            item_id = str(item.get("item_id") or "")
            if not item_id:
                continue
            for loc in (item.get("locations") or []):
                location_id = str(loc.get("location_id") or "")
                if not location_id:
                    continue
                yield {
                    "item_id": item_id,
                    "location_id": location_id,
                    # Named for what they are rather than for Zoho's
                    # `location_` prefix, which would read as redundant on a
                    # row already keyed by location.
                    "on_hand": loc.get("location_stock_on_hand"),
                    "available": loc.get("location_available_stock"),
                    # Zoho's own valuation of this location's holding. Cost.
                    "asset_value": loc.get("location_asset_value"),
                }

    def _cutoff(self) -> date:
        return self._since or (date.today() - timedelta(days=settings.ZOHO_HISTORY_DAYS))

    def _window(self) -> dict[str, Optional[str]]:
        """The date bounds, as Zoho's own list filters.

        Sent to the API rather than applied after the fact. Filtering in Python
        still costs one list call per page of *every* document the company has
        ever issued, which is the bulk of a pull's calls and is charged against
        the same rate limit as useful work. Zoho does the filtering server-side
        for free.
        """
        return {
            "date_start": self._cutoff().isoformat(),
            "date_end": self._until.isoformat() if self._until else None,
        }

    def _documents(self, path: str, list_key: str, detail_key: str, id_field: str,
                   excluded_status: set[str],
                   skip: Optional[SkipPredicate] = None) -> Iterator[dict[str, Any]]:
        """List documents, then fetch each one's detail for its line items.

        ``skip`` lets the caller say "I already have this one, unchanged", which
        turns a resumed pull from thousands of detail calls into a handful of
        list calls.
        """
        cutoff = self._cutoff()
        until = self._until
        kind = detail_key
        seen: set[str] = self.listed.setdefault(kind, set())

        # Incremental listing: ask Zoho for the most recently *modified* first
        # and stop at the mark this source was given. The resume predicate below
        # already saves the detail call for a document that has not changed —
        # this saves the *list* call as well, which is the rest of the bill. A
        # nightly pull over two years of history was paying one list call per
        # 200 documents to discover that almost none of them had moved.
        #
        # The cost is completeness, and it is charged honestly: a listing that
        # stopped early has not seen the whole book, so `listing_complete` is
        # not set for it and the deletion sweep in SyncService correctly refuses
        # to run. A document deleted or voided in Zoho is therefore caught by
        # the periodic full pass, not by this one. See `modified_since`.
        high_water = None if self._full_listing else self.modified_since.get(kind)
        sort_column = "last_modified_time" if high_water else "date"
        # The mark arrives canonical — `mark_ingested` rewrites every stamp it
        # can onto the UTC line (`clock.utc_stamp`) and `ingested_high_water`
        # maxes over only those — so the listed stamps below must be rewritten
        # the same way before comparing. Zoho lists in the book's own offset
        # dress; compared raw against a `Z` mark, a truly-newer edit can read
        # as at-or-below it and the listing stops before fetching it. The
        # fallback keeps a mark set verbatim (fixtures) comparing as before.
        high_water = utc_stamp(high_water) or high_water
        stopped_early = False

        for row in self._paginate(path, list_key, sort_column=sort_column,
                                  sort_order="D", **self._window()):
            if high_water:
                stamp = utc_stamp(str(row.get("last_modified_time") or ""))
                # Sorted newest-modified first, so the first row at or below the
                # high-water mark means every row after it is too. A stamp that
                # cannot be placed on the UTC line cannot be compared and never
                # stops the listing: listing too much is a cost, stopping on a
                # guess is a hole.
                if stamp and stamp <= high_water:
                    stopped_early = True
                    self.listings_short_circuited += 1
                    break
            status = str(row.get("status") or "").lower()
            if status in excluded_status:
                # Deliberately *not* recorded as seen. A voided or drafted
                # document is not trade, so as far as this platform is
                # concerned it is the same as absent — which is what makes
                # voiding an invoice in Zoho remove it from PIE.
                continue
            # Re-checked locally as well: the bounds above are a request to
            # Zoho, and a source that quietly ignored them would otherwise
            # double-count a document into two windows.
            raw_date = str(row.get("date") or "")
            try:
                doc_date = date.fromisoformat(raw_date)
            except ValueError:
                continue                      # unparseable date: skip, sync reports it
            if doc_date < cutoff or (until is not None and doc_date > until):
                continue
            doc_id = str(row.get(id_field))
            # Recorded before the resume check, not after. See `self.listed`.
            seen.add(doc_id)
            # The stamp the *list* reports. This is the value the resume check
            # will see next time, so it is also the value that must be stored —
            # see below.
            listed_stamp = str(row.get("last_modified_time") or "")
            if skip is not None and skip(doc_id, listed_stamp):
                self.documents_resumed += 1
                continue
            detail = self._get(f"{path}/{doc_id}").get(detail_key) or {}
            if detail:
                self.documents_fetched += 1
                # Overwrite the detail's own stamp with the list's.
                #
                # This is the whole of the "every sync re-reads the entire book"
                # bug. The sync stored `last_modified_time` from the *detail*
                # payload and the check above compares against the *list*
                # payload, and Zoho does not promise those two strings are
                # identical. Whenever they differ by so much as a format, every
                # document compares unequal on every run: nothing is ever
                # skipped, every document costs its detail call again, and every
                # row is re-upserted — which is what a full re-population looks
                # like from the outside.
                #
                # Fixed here rather than at the three call sites that store it,
                # because storing "whatever we will compare later" is a property
                # of the resume protocol and not of any one document type.
                detail = {**detail, "last_modified_time": listed_stamp}
                yield detail
        # Reached only when the loop above was not abandoned by an exception or
        # by the consumer breaking out early. An incremental listing that
        # stopped at the high-water mark is *deliberately* not complete: it saw
        # only what changed, so the set of ids it produced says nothing about
        # what Zoho no longer holds, and letting the deletion sweep read it as
        # authoritative would delete the entire unchanged book.
        # And not when the paginator hit its cap: a listing cut off at page N
        # says nothing about page N+1, and marking it complete would let the
        # sweep retire everything it never reached.
        if not stopped_early and path not in self.truncated:
            self.listing_complete.add(kind)

    def _window_rows(self, path: str, list_key: str, kind: str, id_field: str,
                     excluded_status: frozenset[str] | set[str] = frozenset(),
                     ) -> Iterator[dict[str, Any]]:
        """List rows inside this source's window, for a kind read whole each time.

        The counterpart of ``_documents`` for the kinds whose list row is worth
        reading on its own: the caller decides whether a row also needs its
        detail call. Never incremental — it sorts on ``date`` and has no mark to
        stop at.

        What it saw is recorded for the deletion sweep, before the caller's
        resume check and before the date is read. A resumed pull *yields* almost
        nothing, so a caller reconciling against what it received would conclude
        the whole book had been deleted; and a row whose date cannot be read is
        skipped, not gone.
        """
        cutoff = self._cutoff()
        until = self._until
        seen: set[str] = self.listed.setdefault(kind, set())
        for row in self._paginate(path, list_key, sort_column="date",
                                  sort_order="D", **self._window()):
            if str(row.get("status") or "").lower() in excluded_status:
                continue
            seen.add(str(row.get(id_field)))
            try:
                dated = date.fromisoformat(str(row.get("date") or ""))
            except ValueError:
                continue
            if dated < cutoff or (until is not None and dated > until):
                continue
            yield row
        # Reached only when the loop above ran to its end rather than being
        # abandoned by an exception or by the consumer breaking out early — the
        # guard ``_mirror`` needs before it may read absence as deletion. The
        # paginator hitting ``ZOHO_MAX_PAGES`` ends the loop the same way and is
        # the one case this must not read as "seen everything".
        if path not in self.truncated:
            self.listing_complete.add(kind)

    def list_invoices(self, skip: Optional[SkipPredicate] = None) -> Iterable[dict[str, Any]]:
        for inv in self._documents("invoices", "invoices", "invoice", "invoice_id",
                                   _EXCLUDED_INVOICE_STATUS, skip=skip):
            yield {
                "invoice_id": str(inv.get("invoice_id")),
                # When the book itself recorded it. See "the source's own clock".
                "created_time": inv.get("created_time"),
                "customer_id": str(inv.get("customer_id")),
                # The customer's name as the document states it. Diagnostics
                # only — resolution goes through customer_id — but the skip
                # report promises "the document, the date, the party", and it
                # was keeping that promise with a field this projection
                # dropped: every UNKNOWN_* row said who bought it in the blank.
                "customer_name": inv.get("customer_name"),
                "date": inv.get("date"),
                "last_modified_time": inv.get("last_modified_time"),
                # What this document is denominated in. Carried because no
                # money row in this schema has a currency, so the only place a
                # foreign-currency document can be *noticed* is here, at the
                # seam, before its numbers are summed with everything else's.
                # `sync` refuses a document whose currency is not the book's;
                # passing it through as a number would make the refusal
                # impossible further in, where the currency is no longer known.
                "currency_code": inv.get("currency_code"),
                # Zoho's own rate for that document. Not used to convert
                # anything — nothing here converts — but a mismatch reported
                # without it forces somebody back into Zoho to find out how
                # much money the refused document was.
                "exchange_rate": inv.get("exchange_rate"),
                # The receivable terms, from the document already fetched: no
                # extra call, no extra scope — the mirror of what `list_bills`
                # passes through for payables. These were missing when the
                # receivables state was added, so every invoice header arrived
                # with no balance, no due date and no status: the fold saw
                # nothing owed by anybody, and the collection and credit-
                # exposure cards could never fire against a real Zoho pull.
                # The tests passed throughout because the fixtures supply them.
                "invoice_number": inv.get("invoice_number"),
                "due_date": inv.get("due_date"),
                "status": inv.get("status"),
                "total": inv.get("total"),
                "balance": inv.get("balance"),
                # Zoho's own record of who owns the sale. Mapped onto a platform
                # user by the sync layer; never guessed at when it is absent.
                "salesperson_id": (str(inv["salesperson_id"])
                                   if inv.get("salesperson_id") else None),
                "salesperson_name": inv.get("salesperson_name"),
                # Whatever this book configured on an invoice. Read off the
                # *detail* payload `_documents` yields, which carries the
                # array and the hash and no flat key.
                "source_attributes": source_attributes(inv),
                # Which customer orders this invoice bills against. The detail
                # payload above already carries them, so this is a passthrough:
                # no extra call, no extra scope — the same trade `due_date` and
                # `balance` make two fields up.
                #
                # Both forms are passed on. The array is the truth — one invoice
                # can consolidate several orders, which is why Zoho returns a
                # list at all — and the scalar is Zoho's own "primary". Sending
                # only the scalar would silently drop every order past the first
                # on a consolidated invoice; sending only the array would lose
                # which one Zoho itself considered primary. `normalize.py`
                # unions them and marks the scalar.
                "salesorder_id": (str(inv["salesorder_id"])
                                  if inv.get("salesorder_id") else None),
                "salesorder_number": inv.get("salesorder_number"),
                "salesorders": [
                    {"salesorder_id": str(so.get("salesorder_id")),
                     "salesorder_number": so.get("salesorder_number")}
                    for so in (inv.get("salesorders") or [])
                    if so.get("salesorder_id")
                ],
                "line_items": [
                    {
                        "line_item_id": str(li.get("line_item_id")),
                        "item_id": str(li.get("item_id")),
                        # The item as written on the document. When the master
                        # has no such item, this line is the only place its
                        # name survives — which is precisely the claim
                        # ``sync._missing_item_context`` makes, and precisely
                        # the fields this projection used to strip. The skip
                        # report and the placeholder's display name both read
                        # from here; without these, every unknown item exported
                        # as a bare id and rendered as "Unnamed product".
                        "name": li.get("name"),
                        "description": li.get("description"),
                        "sku": li.get("sku"),
                        "quantity": li.get("quantity"),
                        "rate": li.get("rate"),
                        "item_total": li.get("item_total"),
                        # A line-item discount, and Zoho's own resolved values
                        # for it — passed through raw exactly as on bills;
                        # normalize.py decides which is authoritative. Without
                        # these the net selling price silently becomes the
                        # pre-discount list rate.
                        "discount": li.get("discount"),
                        "discount_amount": li.get("discount_amount"),
                    }
                    for li in (inv.get("line_items") or [])
                    # A line with no item_id is a comment/charge row, not a product.
                    if li.get("item_id")
                ],
            }

    def list_credit_notes(self,
                          skip: Optional[SkipPredicate] = None,
                          ) -> Iterable[dict[str, Any]]:
        """Credit notes, with the invoices each was applied to.

        Read through ``_documents`` rather than ``_paginate`` because the
        applications live on the detail payload — ``invoices_credited`` is not
        on the list response — and ``_documents`` is already fetching that
        detail for every other document type. No extra call beyond the one the
        detail fetch makes, and the same resume predicate applies.

        Line items are deliberately not passed through. A credit note's lines
        would be negative revenue against a product, and revenue already has one
        owner in ``SalesTxn``; a second signed source for the same quantity is
        how two screens start disagreeing about what was sold. What this pull is
        for is the *money*, at header and application grain.
        """
        for note in self._documents("creditnotes", "creditnotes", "creditnote",
                                    "creditnote_id", _EXCLUDED_CREDIT_NOTE_STATUS,
                                    skip=skip):
            yield {
                "creditnote_id": str(note.get("creditnote_id")),
                # When the book itself recorded it. See "the source's own clock".
                "created_time": note.get("created_time"),
                "creditnote_number": note.get("creditnote_number"),
                "customer_id": (str(note["customer_id"])
                                if note.get("customer_id") else None),
                "date": note.get("date"),
                "last_modified_time": note.get("last_modified_time"),
                "status": note.get("status"),
                "currency_code": note.get("currency_code"),
                "exchange_rate": note.get("exchange_rate"),
                "total": note.get("total"),
                # What is still unapplied. Zoho's own figure — never derived
                # from total minus the applications below, because a refund
                # against the note would make that subtraction overstate the
                # credit a customer still holds.
                "balance": note.get("balance"),
                "invoices_credited": [
                    {
                        "creditnote_invoice_id": ic.get("creditnote_invoice_id"),
                        "invoice_id": str(ic.get("invoice_id")),
                        "invoice_number": ic.get("invoice_number"),
                        "invoice_date": ic.get("invoice_date"),
                        "date": ic.get("date"),
                        "amount_applied": ic.get("amount_applied"),
                        "credited_amount": ic.get("credited_amount"),
                    }
                    for ic in (note.get("invoices_credited") or [])
                    if ic.get("invoice_id")
                ],
            }

    def list_bills(self, skip: Optional[SkipPredicate] = None) -> Iterable[dict[str, Any]]:
        for bill in self._documents("bills", "bills", "bill", "bill_id",
                                    _EXCLUDED_BILL_STATUS, skip=skip):
            yield {
                "bill_id": str(bill.get("bill_id")),
                # When the book itself recorded it. See "the source's own clock".
                "created_time": bill.get("created_time"),
                "date": bill.get("date"),
                "last_modified_time": bill.get("last_modified_time"),
                # The mirror of what `list_invoices` carries, and the more
                # load-bearing half: an import bill is the likeliest foreign
                # document in a distributor's book, and it is the cost side of
                # `gross_profit = revenue - cogs`.
                "currency_code": bill.get("currency_code"),
                "exchange_rate": bill.get("exchange_rate"),
                # The payable terms, from the document already fetched: no
                # extra call, no extra scope. Until these were passed through,
                # a bill was read purely for what the stock cost and the fact
                # that the money was still owed was thrown away — so accounts
                # payable and working capital had no source at all.
                "bill_number": bill.get("bill_number"),
                "vendor_id": bill.get("vendor_id"),
                "vendor_name": bill.get("vendor_name"),
                "due_date": bill.get("due_date"),
                "status": bill.get("status"),
                "total": bill.get("total"),
                "balance": bill.get("balance"),
                # Read off the detail payload, same as the invoice. On this
                # book that is the vendor's own document reference and date —
                # the one place a bill records what the supplier called it.
                "source_attributes": source_attributes(bill),
                "line_items": [
                    {
                        "line_item_id": str(li.get("line_item_id")),
                        "item_id": str(li.get("item_id")),
                        # The item as written on the bill — same reasoning as
                        # the invoice projection: for an item the master lacks,
                        # the line is the only record of what was bought, and
                        # the skip report and placeholder hint both read it.
                        "name": li.get("name"),
                        "description": li.get("description"),
                        "sku": li.get("sku"),
                        "quantity": li.get("quantity"),
                        "rate": li.get("rate"),
                        # A line-item discount, and Zoho's own resolved values for
                        # it — passed through raw; normalize.py decides which is
                        # most authoritative. Never computed or interpreted here.
                        "discount": li.get("discount"),
                        "discount_amount": li.get("discount_amount"),
                        "item_total": li.get("item_total"),
                    }
                    for li in (bill.get("line_items") or [])
                    if li.get("item_id")
                ],
            }

    def list_vendor_credits(self,
                            skip: Optional[SkipPredicate] = None,
                            ) -> Iterable[dict[str, Any]]:
        """Vendor credits, with the bills each was set against.

        Read through ``_documents`` for the same reason ``list_credit_notes``
        is: ``bills_credited`` lives on the detail payload, the list response
        carries only ``applied_bills`` as a comma-joined string of bill
        *numbers* with no amounts, and the detail call is one this helper is
        already making.

        **Line items are deliberately not passed through**, exactly as on the
        sell side and for the mirrored reason. A vendor credit's lines would be
        negative cost against a product, and cost already has one owner in
        ``CostRecord`` built from bill lines; a second signed source for the
        same quantity is how two screens start disagreeing about what stock
        cost. There is a second reason here that the sell side does not have:
        the lines in these books carry ``bill_item_id: ""``, so they name the
        item without naming the bill line they correct, and any per-line
        attribution built on them would be an inference presented as a fact.
        See ``11-procurement.md`` §3.

        What this pull is for is the *money*, at header and bill grain.
        """
        for vc in self._documents("vendorcredits", "vendor_credits",
                                  "vendor_credit", "vendor_credit_id",
                                  _EXCLUDED_VENDOR_CREDIT_STATUS, skip=skip):
            yield {
                "vendor_credit_id": str(vc.get("vendor_credit_id")),
                # When the book itself recorded it. See "the source's own clock".
                "created_time": vc.get("created_time"),
                "vendor_credit_number": vc.get("vendor_credit_number"),
                "vendor_id": (str(vc["vendor_id"]) if vc.get("vendor_id") else None),
                "date": vc.get("date"),
                "last_modified_time": vc.get("last_modified_time"),
                "status": vc.get("status"),
                "currency_code": vc.get("currency_code"),
                "exchange_rate": vc.get("exchange_rate"),
                "total": vc.get("total"),
                # What is still unapplied. Zoho's own figure — never derived
                # from total minus the applications below, because a refund
                # against the credit would make that subtraction overstate what
                # the supplier still owes back.
                "balance": vc.get("balance"),
                "bills_credited": [
                    {
                        "vendor_credit_bill_id": bc.get("vendor_credit_bill_id"),
                        "bill_id": str(bc.get("bill_id")),
                        "bill_number": bc.get("bill_number"),
                        "amount": bc.get("amount"),
                        # Zoho's own ``date`` on this row is deliberately not
                        # carried. It is unlabelled and its values track the
                        # bills rather than the days the document's system
                        # comments record the credit being applied — see
                        # ``VendorCreditApplicationIn``. Passing it through
                        # would invite the next reader to store it as an
                        # application date.
                    }
                    for bc in (vc.get("bills_credited") or [])
                    if bc.get("bill_id")
                ],
            }

    def list_vendors(self) -> Iterable[dict[str, Any]]:
        """Suppliers. The same ``contacts`` endpoint, the other contact_type."""
        for v in self._paginate("contacts", "contacts", contact_type="vendor",
                                filter_by="Status.All"):
            yield {
                "contact_id": str(v.get("contact_id")),
                # When the book itself recorded it. See "the source's own clock".
                "created_time": v.get("created_time"),
                "contact_name": (v.get("vendor_name") or v.get("contact_name")
                                 or v.get("company_name") or ""),
                "gst_no": v.get("gst_no") or v.get("gst_treatment_gstin"),
                "pan_no": v.get("pan_no"),
                # 0 is "due on receipt" — a real term, not a missing value, so
                # it is passed through and only ``None`` means unknown.
                "payment_terms": v.get("payment_terms"),
                "status": (v.get("status") or "active"),
                "source_attributes": source_attributes(v),
            }

    def list_customer_payments(
            self, skip: Optional[SkipPredicate] = None) -> Iterable[dict[str, Any]]:
        """Money in, with the invoices each payment settled.

        The list call alone cannot answer "how long did they take to pay": it
        carries invoice *numbers* but neither the invoice date nor the amount
        applied. The detail call carries both, so it is fetched per payment —
        and ``skip`` makes a resumed pull cost one list call instead of
        hundreds of detail calls.
        """
        for row in self._window_rows("customerpayments", "customerpayments",
                                     "customerpayment", "payment_id"):
            payment_id = str(row.get("payment_id"))
            if skip is not None and skip(payment_id,
                                         str(row.get("last_modified_time") or "")):
                self.documents_resumed += 1
                continue
            detail = self._get(f"customerpayments/{payment_id}").get("payment") or {}
            if not detail:
                continue
            self.documents_fetched += 1
            yield {
                "payment_id": payment_id,
                # When the book itself recorded it. See "the source's own clock".
                "created_time": detail.get("created_time"),
                "customer_id": str(detail.get("customer_id") or ""),
                "date": detail.get("date"),
                # The list's stamp, because that is what `skip` compares. See
                # `_documents`.
                "last_modified_time": (row.get("last_modified_time")
                                       or detail.get("last_modified_time")),
                "currency_code": detail.get("currency_code"),
                "exchange_rate": detail.get("exchange_rate"),
                "amount": detail.get("amount"),
                "payment_mode": detail.get("payment_mode"),
                "is_advance_payment": bool(detail.get("is_advance_payment")),
                "unused_amount": detail.get("unused_amount"),
                "invoices": [
                    {
                        "invoice_payment_id": str(a.get("invoice_payment_id") or ""),
                        "invoice_id": str(a.get("invoice_id") or ""),
                        "invoice_number": a.get("invoice_number"),
                        # The invoice's own dates, carried on the application:
                        # an invoice older than the sync window still has to
                        # produce a days-to-pay, and those are the slow ones.
                        "date": a.get("date"),
                        "due_date": a.get("due_date"),
                        "amount_applied": a.get("amount_applied"),
                    }
                    for a in (detail.get("invoices") or [])
                    if a.get("invoice_id")
                ],
            }

    def list_purchase_orders(self) -> Iterable[dict[str, Any]]:
        """Orders on suppliers. Header grain — the list call carries it all.

        No detail call: the questions this feeds are "what is outstanding, with
        whom, for how long", and ordered/pending quantity and status are all on
        the list row. Fetching every PO's lines to answer none of them would be
        a per-document call bought for nothing.
        """
        for po in self._window_rows("purchaseorders", "purchaseorders",
                                    "purchaseorder", "purchaseorder_id"):
            yield {
                "purchaseorder_id": str(po.get("purchaseorder_id")),
                # When the book itself recorded it. See "the source's own clock".
                "created_time": po.get("created_time"),
                "purchaseorder_number": po.get("purchaseorder_number"),
                "vendor_id": (str(po["vendor_id"]) if po.get("vendor_id") else None),
                "date": po.get("date"),
                # Blank on most of this book's orders. Passed through as-is so
                # normalisation can report "no promised date" rather than
                # inventing one from an assumed lead time.
                "expected_delivery_date": (po.get("expected_delivery_date")
                                           or po.get("delivery_date")),
                "status": po.get("status") or po.get("order_status") or "",
                "received_status": po.get("received_status"),
                "total_ordered_quantity": po.get("total_ordered_quantity"),
                "quantity_yet_to_receive": po.get("quantity_yet_to_receive"),
                "currency_code": po.get("currency_code"),
                "exchange_rate": po.get("exchange_rate"),
                "total": po.get("total"),
                "receives": po.get("receives") or [],
                "source_attributes": source_attributes(po),
            }

    def list_sales_orders(self) -> Iterable[dict[str, Any]]:
        """Orders from customers — demand that has been promised, not yet billed.

        The other half of the commitment picture. Purchase orders say what we
        have promised a supplier; these say what a customer has promised us and
        what we have promised to ship. Neither is an accounting entry, and both
        change what the business is exposed to before any invoice exists.

        Header grain, no detail call, for the same reason as purchase orders:
        "what is open, for whom, for how much, how late" is entirely on the list
        row. The line-level breakdown would cost one call per order to answer
        questions this does not ask.
        """
        # Drafts are not commitments. A draft order promises nobody anything, and
        # counting one as demand would show a commitment that can be deleted
        # without trace.
        for so in self._window_rows("salesorders", "salesorders", "salesorder",
                                    "salesorder_id", _EXCLUDED_INVOICE_STATUS):
            yield {
                "salesorder_id": str(so.get("salesorder_id")),
                # When the book itself recorded it. See "the source's own clock".
                "created_time": so.get("created_time"),
                "salesorder_number": so.get("salesorder_number"),
                "customer_id": (str(so["customer_id"]) if so.get("customer_id") else None),
                "date": so.get("date"),
                "shipment_date": so.get("shipment_date") or so.get("expected_shipment_date"),
                "status": so.get("status") or "",
                # Zoho tracks these separately: an order can be fully invoiced
                # and not shipped, or shipped and not invoiced. Both matter and
                # they are not the same fact.
                "invoiced_status": so.get("invoiced_status"),
                "shipped_status": so.get("shipped_status"),
                "currency_code": so.get("currency_code"),
                "exchange_rate": so.get("exchange_rate"),
                "total": so.get("total"),
                "salesperson_id": so.get("salesperson_id"),
                "source_attributes": source_attributes(so),
            }

    def list_quotes(
            self, skip: Optional[SkipPredicate] = None) -> Iterable[dict[str, Any]]:
        """Quotes — what was offered, including everything nobody ordered.

        Zoho calls these estimates and the endpoint is named for it; the
        platform calls them quotes, because NetSuite, Business Central,
        Acumatica, P21 and Sage do. This is the only place in the pull where
        that translation happens.

        The demand picture so far starts at the sales order, which is the
        subset a customer said yes to. That makes a win rate a number with no
        denominator: an invoiced book cannot show what was quoted and lost, and
        a loss leaves no trace anywhere. ~290 estimates on this book against
        the orders that came out of them is the first time the platform can see
        both halves.

        **The detail call is bought now, and this docstring used to argue
        against it.** The argument was right about the questions the table was
        built for — "what was offered, to whom, for how much, and how did it
        end" is entirely on the list row — and wrong about the only question a
        person actually opens a quote to ask, which is what was on it. No amount
        of header answers that.

        So this is the shape the old text pointed at: ``skip`` makes a resumed
        pull cost one list call instead of hundreds of detail calls, exactly as
        for vendor payments. The first pull after this lands is expensive once —
        one call per quote in the window — and every pull after it is not.

        A detail call that comes back empty costs the lines, not the quote: the
        list row is a complete quote on its own, so it is still yielded. A book
        whose breakdown could not be read is worth more than no book.

        **No status exclusion**, which is the one deliberate divergence from
        ``list_sales_orders``. A draft sales order is skipped there because it
        promises nobody anything; a draft *estimate* is quoting activity that
        really happened, and the classification downstream already keeps every
        undecided quote — draft, sent, viewed, expired alike — out of every won
        and lost count by calling it unrecorded. Excluding drafts here would
        instead destroy the status-and-viewed split that makes the unrecorded
        pile actionable, invisibly, in a place no reader can audit the
        judgement.

        Statuses are yielded verbatim. Nothing in this module decides what
        ``expired`` means.
        """
        for est in self._window_rows("estimates", "estimates", "quote",
                                     "estimate_id"):
            estimate_id = str(est.get("estimate_id"))
            detail: dict[str, Any] = {}
            if skip is not None and skip(estimate_id,
                                         str(est.get("last_modified_time") or "")):
                self.documents_resumed += 1
            else:
                detail = self._get(f"estimates/{estimate_id}").get("estimate") or {}
                if detail:
                    self.documents_fetched += 1
            yield {
                "estimate_id": estimate_id,
                # When the book itself recorded it. See "the source's own clock".
                "created_time": est.get("created_time"),
                "last_modified_time": est.get("last_modified_time"),
                # Only the detail call carries these. Absent on a resumed row,
                # which the normaliser reads as "not held" rather than "none".
                "line_items": detail.get("line_items") or [],
                "estimate_number": est.get("estimate_number"),
                # Usually the customer's own enquiry or RFQ number, typed in by
                # whoever raised the quote. The only string on the row that
                # points back at inbound demand.
                "reference_number": est.get("reference_number"),
                "customer_id": (str(est["customer_id"]) if est.get("customer_id") else None),
                "customer_name": est.get("customer_name"),
                "date": est.get("date"),
                # When the offer lapses. Blank on quotes raised without a
                # validity, and passed through as-is: an assumed validity would
                # put a quote on a chase list as overdue on a date nobody set.
                "expiry_date": est.get("expiry_date"),
                "status": est.get("status") or "",
                # The two dates that make a decision usable. Zoho populates
                # accepted_date on an accepted or invoiced estimate and
                # declined_date on a declined one; both are blank on everything
                # else, which is most of the book.
                "accepted_date": est.get("accepted_date"),
                "declined_date": est.get("declined_date"),
                "total": est.get("total"),
                "currency_code": est.get("currency_code"),
                "salesperson_id": est.get("salesperson_id"),
                # When the customer opened it. Distinct from when we sent it,
                # which this row does not carry at all — reading one as the
                # other is the benign default this pull keeps refusing.
                "client_viewed_time": est.get("client_viewed_time"),
                "branch_id": est.get("branch_id") or est.get("location_id"),
                # The same branch, as a person says it. Carried beside the id
                # rather than instead of it: the id is what another system
                # joins on, and the name is the only half a reader can use.
                # A screen showed "2263307000000033035" under the heading
                # "Branch" for as long as this projection passed only the id.
                "branch_name": (est.get("branch_name")
                                or est.get("location_name")),
                # This business's own taxonomy on the quote, verbatim. It was
                # built by the people quoting; re-deriving any of it from the
                # lines would be a second answer to a question already
                # answered on the document.
                #
                # Three keys were named here — quote type, pricing type,
                # procurement type — and a fourth configured on the book would
                # have been dropped with nothing recording that it existed.
                # They travel in the bag now, under the same names, along with
                # whatever else is on the record. Read off the *list* row: it
                # carries the flattened spelling and is present even on a
                # resumed quote whose detail call was skipped.
                "source_attributes": source_attributes(est),
            }

    def list_vendor_payments(
            self, skip: Optional[SkipPredicate] = None) -> Iterable[dict[str, Any]]:
        """Money out, with the bills each payment settled.

        Customer payments have been read since the cash screen was built;
        without this, "cash" is receipts with nothing subtracted, which is not
        cash — it is revenue collected. Liquidity and working capital are not
        computable from one side of the ledger.

        The detail call is here for the same reason it is on the receivable
        side: the list row carries the amount and the date but not which bills
        went out with it, and "how long do we take to pay" is per bill settled,
        not per transfer sent. ``skip`` makes a resumed pull cost one list call
        instead of hundreds of detail calls, exactly as for customer payments.
        """
        for p in self._window_rows("vendorpayments", "vendorpayments",
                                   "vendorpayment", "payment_id"):
            payment_id = str(p.get("payment_id"))
            if skip is not None and skip(payment_id,
                                         str(p.get("last_modified_time") or "")):
                self.documents_resumed += 1
                continue
            detail = self._get(f"vendorpayments/{payment_id}").get("vendorpayment") or {}
            # The list row is a complete payment on its own — amount, date and
            # supplier are all on it. A detail call that comes back empty costs
            # the bill breakdown, not the payment, so the row is still yielded
            # rather than dropped: money out with no measurable lag beats no
            # money out at all.
            if detail:
                self.documents_fetched += 1
            source = detail or p
            yield {
                "payment_id": payment_id,
                # When the book itself recorded it. See "the source's own clock".
                "created_time": source.get("created_time"),
                "vendor_id": (str(source["vendor_id"]) if source.get("vendor_id")
                              else None),
                "date": source.get("date"),
                "last_modified_time": (p.get("last_modified_time")
                                       or source.get("last_modified_time")),
                "currency_code": source.get("currency_code"),
                "exchange_rate": source.get("exchange_rate"),
                "amount": source.get("amount"),
                "payment_mode": source.get("payment_mode"),
                "reference_number": source.get("reference_number"),
                "bills": [
                    {
                        "bill_payment_id": str(a.get("bill_payment_id") or ""),
                        "bill_id": str(a.get("bill_id") or ""),
                        "bill_number": a.get("bill_number"),
                        # The bill's own dates, carried on the application: a
                        # bill older than the sync window still has to produce
                        # a days-to-pay, and those are the slow ones.
                        "date": a.get("date"),
                        "due_date": a.get("due_date"),
                        "amount_applied": a.get("amount_applied"),
                    }
                    for a in (detail.get("bills") or [])
                    if a.get("bill_id")
                ],
            }

    def list_users(self) -> Iterable[dict[str, Any]]:
        """Zoho's user list — the only thing that turns an invoice's
        ``salesperson_id`` into a person the platform knows."""
        for u in self._paginate("users", "users"):
            yield {
                "user_id": str(u.get("user_id")),
                "email": str(u.get("email") or "").strip().lower(),
                "name": u.get("name") or "",
                "status": str(u.get("status") or "active"),
            }


def configured_since() -> Optional[date]:
    """``ZOHO_SYNC_FROM`` as a date, or None for the rolling window.

    A malformed value is ignored rather than guessed at — the rolling window is
    the documented default, and silently pulling from the wrong date would be
    worse than pulling from the default one.
    """
    raw = (settings.ZOHO_SYNC_FROM or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        log.warning("ZOHO_SYNC_FROM=%r is not an ISO date (YYYY-MM-DD); "
                    "falling back to the rolling %d-day window.",
                    raw, settings.ZOHO_HISTORY_DAYS)
        return None
