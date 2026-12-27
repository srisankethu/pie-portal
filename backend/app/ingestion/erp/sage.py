"""Sage X3 and Sage 100, read through each product's SData service.

Two clients in one module because the two Sages share an auth story (HTTP
Basic as a dedicated integration user against an SData URL) and a market —
but not a wire format, so nothing else is shared:

* **Sage X3** serves JSON (``$resources`` arrays) from its Syracuse server.
  Listings are cheap; a document's lines need one ``$details`` call per
  record, so the sync's ``skip`` predicate is honoured exactly the way the
  Zoho client honours it — an unchanged document costs no detail call.
* **Sage 100** serves Atom XML from its Sage 100 SData provider
  (``MasApp/MasContract``). Records are parsed with the standard library —
  no new dependency — by local name, so the provider's namespace revisions
  do not break the read.

**What Sage 100 does not give this platform, said in the open:** its AP
invoice history records GL distributions, not item lines, so purchase costs
are not read and margin stays UNKNOWN for a Sage 100 book — the screens
already say so rather than estimate. Sales, customers, items and orders all
flow. X3 has purchase invoices with item lines, so an X3 book gets costs.

X3 line collections are *found*, not assumed: the ``$details`` payload nests
its grid under a block whose name varies by representation, so the translator
takes the first list-valued property whose rows name an item (``ITMREF``).
A representation with no such block yields a document with no lines, which
the sync reports per document instead of averaging around.
"""
from __future__ import annotations

import base64
from datetime import date, timedelta
from typing import Any, Iterable, Iterator, Optional
import xml.etree.ElementTree as ET

from ...clock import today
from ..errors import SourceAuthError
from ..source import SkipPredicate
from .base import (ConnectorSpec, CredentialMaterial, DocumentTally, Field,
                   Permission, first, group_lines, in_window, iso_date,
                   register)
from .transport import RestTransport

X3_SYSTEM = "sagex3"
SAGE100_SYSTEM = "sage100"

_PAGE = 200


def _basic(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _unwrap(value: Any) -> Any:
    """SData JSON sometimes dresses a scalar as ``{"$value": …}``."""
    if isinstance(value, dict) and "$value" in value:
        return value["$value"]
    return value


def _plain(record: dict[str, Any]) -> dict[str, Any]:
    return {k: _unwrap(v) for k, v in record.items()
            if not k.startswith("$")}


def field_of(record: dict[str, Any], *names: str) -> Any:
    """An X3 property under any of its dresses: bare, ``_0``-suffixed, or
    ``$value``-wrapped — Syracuse emits all three across versions."""
    for name in names:
        for key in (name, f"{name}_0"):
            if key in record:
                v = _unwrap(record[key])
                if v not in (None, ""):
                    return v
    return None


# ═════════════════════════════════════ Sage X3 ═══════════════════════════════
class SageX3Client(RestTransport):
    """Basic-auth SData JSON against one X3 folder (endpoint)."""

    system = "Sage X3"
    requests_per_minute = 60

    def __init__(self, *, base_url: str, username: str, password: str,
                 endpoint: str, http: Any = None) -> None:
        super().__init__(http=http)
        self._base = base_url.rstrip("/")
        self._endpoint = endpoint.strip().strip("/")
        self._headers = _basic(username, password)

    def _auth_headers(self) -> dict[str, str]:
        return dict(self._headers)

    def _url(self, entity: str, key: str = "") -> str:
        suffix = f"('{key}')" if key else ""
        return (f"{self._base}/sdata/x3/erp/{self._endpoint}/"
                f"{entity}{suffix}")

    def query(self, entity: str) -> Iterator[dict[str, Any]]:
        """Every record of one entity's ``$query`` representation."""
        start = 1
        while True:
            body = self.request(
                "GET", self._url(entity),
                params={"representation": f"{entity}.$query",
                        "count": _PAGE, "startIndex": start})
            rows = self.rows(
                body.get("$resources") if isinstance(body, dict) else None, entity)
            yield from (_plain(r) for r in rows if isinstance(r, dict))
            if len(rows) < _PAGE:
                return
            start += _PAGE

    def details(self, entity: str, key: str) -> Optional[dict[str, Any]]:
        """One record in full — the call the skip predicate exists to spare."""
        body = self.request(
            "GET", self._url(entity, key),
            params={"representation": f"{entity}.$details"})
        return body if isinstance(body, dict) else None

    def ping(self) -> dict[str, Any]:
        next(self.query("BPCUSTOMER"), None)
        return {"authenticated": True, "organization_found": True,
                "organization_name": self._endpoint}


def x3_lines(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The item-line grid of one ``$details`` payload, found by shape."""
    for value in record.values():
        if not (isinstance(value, list) and value
                and isinstance(value[0], dict)):
            continue
        rows = [_plain(r) for r in value if isinstance(r, dict)]
        if any(field_of(r, "ITMREF") for r in rows):
            return rows
    return []


def _x3_modified(record: dict[str, Any]) -> str:
    """When X3 last changed this record: the day, and the time where stated."""
    day = iso_date(field_of(record, "UPDDAT")) or ""
    at = field_of(record, "UPDTIM")
    return f"{day} {at}" if day and at is not None else day


def x3_translate_document(record: dict[str, Any], *, kind: str) -> dict[str, Any]:
    """One X3 invoice (sales or purchase) → a canonical document."""
    doc = _plain(record)
    number = str(field_of(doc, "NUM") or "")
    out: dict[str, Any] = {
        f"{kind}_id": number,
        f"{kind}_number": number or None,
        ("customer_id" if kind == "invoice" else "vendor_id"):
            (str(field_of(doc, "BPR", "BPCINV", "BPCORD", "BPSINV"))
             if field_of(doc, "BPR", "BPCINV", "BPCORD", "BPSINV") else None),
        "date": iso_date(field_of(doc, "ACCDAT", "INVDAT", "BPRDAT")),
        "due_date": iso_date(field_of(doc, "DUDDAT")),
        "status": "open",
        "total": field_of(doc, "AMTNOT", "AMTNOTL"),
        "currency_code": (str(field_of(doc, "CUR")).upper()
                          if field_of(doc, "CUR") else None),
        "last_modified_time": _x3_modified(doc),
        # ``CREDAT`` is X3's creation-date technical column, the pair of the
        # ``UPDDAT`` above; both sit on every X3 table by construction. Carried
        # raw rather than through ``iso_date`` on purpose — a representation
        # that states a full timestamp keeps it, and truncating to a date here
        # would throw away the only part that can be placed on the UTC line.
        # Never defaulted from ``ACCDAT``: a document's own date is a different
        # fact and must not stand in for this one.
        "created_time": field_of(doc, "CREDAT") or None,
        "line_items": [],
    }
    for i, ln in enumerate(x3_lines(record)):
        item = field_of(ln, "ITMREF")
        if not item:
            continue
        out["line_items"].append({
            "line_item_id": str(field_of(ln, "SIDLIN", "PIDLIN", "LIN") or i),
            "item_id": str(item),
            "quantity": field_of(ln, "QTY", "SQTY", "QTYSTU"),
            "rate": field_of(ln, "NETPRI", "GROPRI", "PRI"),
            "item_total": field_of(ln, "AMTNOTLIN", "LINAMT"),
            "name": str(field_of(ln, "ITMDES", "ITMDES1") or "") or None,
            "sku": str(item),
        })
    return out


class SageX3Source:
    """The read source for one X3 folder."""

    #: Entity → the canonical kind its documents map to.
    _SALES_INVOICE = "SINVOICE"
    _PURCHASE_INVOICE = "PINVOICE"

    def __init__(self, client: SageX3Client, *,
                 since: Optional[date] = None,
                 until: Optional[date] = None) -> None:
        self._client = client
        self._since = since
        self._until = until
        self._tally = DocumentTally()

    @property
    def listed(self) -> dict[str, set[str]]:
        return self._tally.listed

    @property
    def listing_complete(self) -> set[str]:
        return self._tally.listing_complete

    @property
    def documents_fetched(self) -> int:
        return self._tally.documents_fetched

    @property
    def documents_resumed(self) -> int:
        return self._tally.documents_resumed

    def ping(self) -> dict[str, Any]:
        return self._client.ping()

    def _documents(self, entity: str, kind: str,
                   skip: Optional[SkipPredicate]) -> Iterator[dict[str, Any]]:
        for summary in self._client.query(entity):
            number = str(field_of(summary, "NUM") or "")
            if not number:
                continue
            when = iso_date(field_of(summary, "ACCDAT", "INVDAT", "BPRDAT"))
            if not in_window(when, self._since, self._until):
                continue
            self._tally.saw(kind, number)
            modified = _x3_modified(summary)
            if skip is not None and skip(number, modified):
                self._tally.documents_resumed += 1
                continue
            record = self._client.details(entity, number)
            if record is None:
                continue
            self._tally.documents_fetched += 1
            payload = x3_translate_document(record, kind=kind)
            # The list's stamp, because the next listing is compared with it. A
            # bare day cannot tell a second edit from the first, so it is not
            # recorded until that day is over in every time zone.
            still_open = (today() - timedelta(days=1)).isoformat()
            payload["last_modified_time"] = (
                "" if len(modified) == len(still_open) and modified >= still_open
                else modified)
            yield payload
        self._tally.complete(kind)

    # ── the source protocol ──────────────────────────────────────────────────
    def list_contacts(self) -> Iterable[dict[str, Any]]:
        for row in self._client.query("BPCUSTOMER"):
            yield {
                "contact_id": str(field_of(row, "BPCNUM") or ""),
                "contact_name": str(field_of(row, "BPCNAM") or ""),
                "status": ("inactive"
                           if str(field_of(row, "BPCSTA") or "") == "2"
                           else "active"),
            }

    def list_vendors(self) -> Iterable[dict[str, Any]]:
        for row in self._client.query("BPSUPPLIER"):
            yield {
                "contact_id": str(field_of(row, "BPSNUM") or ""),
                "contact_name": str(field_of(row, "BPSNAM") or ""),
                "status": "active",
            }

    def list_items(self) -> Iterable[dict[str, Any]]:
        for row in self._client.query("ITMMASTER"):
            ref = str(field_of(row, "ITMREF") or "")
            yield {
                "item_id": ref,
                "name": str(field_of(row, "ITMDES1", "ITMDES") or ref),
                "sku": ref or None,
                "unit": (str(field_of(row, "STU"))
                         if field_of(row, "STU") else None),
                "status": ("inactive"
                           if str(field_of(row, "ITMSTA") or "1") not in ("1", "2")
                           else "active"),
            }

    def list_invoices(self, skip: Optional[SkipPredicate] = None
                      ) -> Iterable[dict[str, Any]]:
        return self._documents(self._SALES_INVOICE, "invoice", skip)

    def list_bills(self, skip: Optional[SkipPredicate] = None
                   ) -> Iterable[dict[str, Any]]:
        return self._documents(self._PURCHASE_INVOICE, "bill", skip)

    def list_sales_orders(self) -> Iterable[dict[str, Any]]:
        for row in self._client.query("SORDER"):
            when = iso_date(field_of(row, "ORDDAT"))
            if not in_window(when, self._since, self._until):
                continue
            number = str(field_of(row, "NUM") or "")
            self._tally.saw("salesorder", number)
            yield {
                "salesorder_id": number,
                "salesorder_number": number or None,
                "customer_id": (str(field_of(row, "BPCORD"))
                                if field_of(row, "BPCORD") else None),
                "date": when,
                "shipment_date": iso_date(field_of(row, "SHIDAT", "DEMDLVDAT")),
                "status": str(field_of(row, "ORDSTA") or "open"),
                "total": field_of(row, "ORDNOT", "AMTNOT"),
                "currency_code": (str(field_of(row, "CUR")).upper()
                                  if field_of(row, "CUR") else None),
            }
        self._tally.complete("salesorder")

    def list_purchase_orders(self) -> Iterable[dict[str, Any]]:
        for row in self._client.query("PORDER"):
            when = iso_date(field_of(row, "ORDDAT"))
            if not in_window(when, self._since, self._until):
                continue
            number = str(field_of(row, "NUM") or "")
            self._tally.saw("purchaseorder", number)
            yield {
                "purchaseorder_id": number,
                "purchaseorder_number": number or None,
                "vendor_id": (str(field_of(row, "BPSORD", "BPSNUM"))
                              if field_of(row, "BPSORD", "BPSNUM") else None),
                "date": when,
                "expected_delivery_date":
                    iso_date(field_of(row, "RCPDAT", "EXTRCPDAT")) or "",
                "status": str(field_of(row, "ORDSTA") or "open"),
                "currency_code": (str(field_of(row, "CUR")).upper()
                                  if field_of(row, "CUR") else None),
                "receives": [],
            }
        self._tally.complete("purchaseorder")


def _x3_build_source(material: CredentialMaterial,
                     since: Optional[date] = None) -> SageX3Source:
    client = SageX3Client(
        base_url=material.value("base_url"),
        username=material.value("username"),
        password=material.value("password"),
        endpoint=material.external_org_id or material.value("endpoint"),
    )
    return SageX3Source(client, since=since)


register(ConnectorSpec(
    key=X3_SYSTEM,
    label="Sage X3",
    company_term="folder",
    credential_fields=(
        Field("base_url", "Syracuse URL",
              placeholder="https://x3.example.com:8124",
              help="The Sage X3 web (Syracuse) server address."),
        Field("username", "API username",
              help="A dedicated integration user with SData/web-service "
                   "rights."),
        Field("password", "Password", secret=True),
    ),
    connection_fields=(
        Field("endpoint", "Folder (endpoint)",
              placeholder="PROD",
              help="The X3 folder this company's books live in — the "
                   "endpoint name in Syracuse."),
    ),
    external_id_field="endpoint",
    setup_note=(
        "Reads Sage X3 through its SData REST service as a dedicated "
        "integration user: customers, suppliers, the item master, sales and "
        "purchase invoices with lines, and orders. Unchanged documents are "
        "skipped on re-sync using X3's own update stamps."),
    permission_note=(
        "Granted on the integration user's role in Syracuse: the SData web "
        "service itself, and read access to each X3 table below in the "
        "connected folder."),
    permissions=(
        Permission("SData web service access on the user",
                   "The service this reads through. Without it the sign-in "
                   "works and every entity answers 401."),
        Permission("BPCUSTOMER",
                   "Customers — who was sold to.", reads=("contacts",)),
        Permission("ITMMASTER",
                   "The item master.", reads=("items",)),
        Permission("SINVOICE",
                   "Sales invoices with their lines — what was sold, and for "
                   "how much.",
                   reads=("invoices",)),
        Permission("PINVOICE",
                   "Purchase invoices with their lines — what it cost. Without "
                   "this there is no margin anywhere in the platform, only "
                   "revenue.",
                   reads=("bills",)),
        Permission("BPSUPPLIER",
                   "Suppliers. Optional: purchase invoices still land without "
                   "it, with the supplier known only by its code.",
                   required=False, reads=("vendors",)),
        Permission("SORDER",
                   "Sales orders — demand promised but not yet invoiced. "
                   "Optional.",
                   required=False, reads=("sales_orders",)),
        Permission("PORDER",
                   "Purchase orders — what is on the way from suppliers. "
                   "Optional: feeds the Supply screen.",
                   required=False, reads=("purchase_orders",)),
    ),
    build_source=_x3_build_source,
    records_source_time=True,
    source_time_note=(
        "``CREDAT`` (with ``CRETIM`` beside it) — X3's creation-date technical "
        "column, present on every table it creates along with ``UPDDAT`` / "
        "``UPDTIM``, which this connector already reads. Carried raw from the "
        "``$details`` payload through the same ``field_of`` reader, so a "
        "representation that omits it yields ``None`` rather than a guess. Two "
        "caveats for whoever uses it: X3 splits the stamp into a date and a "
        "time column and only the date is read here, and neither carries a "
        "zone — so ``clock.utc_stamp`` refuses it and "
        "``normalize._recorded_at`` drops it. The ERP exposes the fact; "
        "placing it on the UTC line is a decision this spec cannot make."),
))


# ════════════════════════════════════ Sage 100 ═══════════════════════════════
class Sage100Client(RestTransport):
    """Basic-auth SData Atom feed against one Sage 100 company."""

    system = "Sage 100"
    requests_per_minute = 60

    def __init__(self, *, base_url: str, username: str, password: str,
                 company: str, http: Any = None) -> None:
        super().__init__(http=http)
        self._base = base_url.rstrip("/")
        self._company = company.strip()
        self._headers = _basic(username, password)

    def _auth_headers(self) -> dict[str, str]:
        return dict(self._headers)

    def resources(self, name: str) -> Iterator[dict[str, str]]:
        """Every record of one exposed resource, as flat localname→text."""
        start = 1
        while True:
            resp = self.request(
                "GET",
                f"{self._base}/sdata/MasApp/MasContract/{self._company}/{name}",
                params={"startIndex": start, "count": _PAGE},
                expect_json=False)
            entries = list(_atom_records(resp.text, resp.status_code, name))
            yield from entries
            if len(entries) < _PAGE:
                return
            start += _PAGE

    def ping(self) -> dict[str, Any]:
        next(self.resources("AR_Customer"), None)
        return {"authenticated": True, "organization_found": True,
                "organization_name": self._company}


def _has_doctype(text: str) -> bool:
    """Whether the XML prolog declares a DTD (``<!DOCTYPE`` / ``<!ENTITY``).

    Scans only the head of the document — a DTD is legal only before the root
    element — so a payload that merely mentions the token in element text is
    not mistaken for one.
    """
    head = (text or "").lstrip("﻿ \t\r\n")[:4096].upper()
    return "<!DOCTYPE" in head or "<!ENTITY" in head


def _atom_records(text: str, status: int, name: str) -> Iterator[dict[str, str]]:
    """Atom entries → flat records, namespace-blind.

    Each ``<entry>`` carries an ``<sdata:payload>`` whose first child element
    is the record; that element's children are the columns. Matching on local
    names keeps a provider's namespace revision from reading as an empty book.
    """
    # Refuse a document type definition before parsing. A genuine SData/Atom
    # feed never carries one; a hostile source that does is aiming an entity-
    # expansion bomb ("billion laughs") at this parser — stdlib ElementTree
    # expands nested internal entities, turning a 1 KB body into gigabytes of
    # resident text and taking the sync worker down with it. Cheap to spot
    # (the token has to be in the prolog) and cheaper than a new dependency.
    if _has_doctype(text):
        raise SourceAuthError(
            f"Sage 100 returned an XML document type declaration for {name}, "
            "which an SData feed never does — refusing to parse it.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise SourceAuthError(
            f"Sage 100 returned something other than an SData feed for "
            f"{name} (HTTP {status}) — usually a sign-in page, which means "
            "the URL, company code or credentials are wrong.")

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    for entry in root.iter():
        if local(entry.tag) != "entry":
            continue
        payload = next((el for el in entry.iter()
                        if local(el.tag) == "payload"), None)
        if payload is None or not len(payload):
            continue
        record = payload[0]
        yield {local(col.tag): (col.text or "").strip() for col in record}


def _sage100_party_id(row: dict[str, str], division_key: str,
                      number_key: str) -> str:
    """Sage 100 keys parties on (division, number); the pair is the identity."""
    division = row.get(division_key) or "00"
    return f"{division}-{row.get(number_key) or ''}".strip("-")


def sage100_translate_invoice(header: dict[str, str],
                              lines: list[dict[str, str]]) -> dict[str, Any]:
    number = header.get("InvoiceNo") or ""
    # History carries one row per (InvoiceNo, HeaderSeqNo); the pair is the id.
    doc_id = f"{number}:{header.get('HeaderSeqNo') or '0'}"
    return {
        "invoice_id": doc_id,
        "invoice_number": number or None,
        "customer_id": _sage100_party_id(header, "ARDivisionNo", "CustomerNo")
                       or None,
        "customer_name": header.get("BillToName") or "",
        "date": iso_date(header.get("InvoiceDate")),
        "due_date": iso_date(header.get("InvoiceDueDate")),
        "status": "open",
        # Present on some history builds and absent on others; absent stays
        # absent rather than being summed up from tax components.
        "total": header.get("InvoiceTotal") or None,
        "balance": header.get("Balance") or None,
        "last_modified_time": str(
            iso_date(first(header, "DateUpdated", "TransactionDate")) or ""),
        # ``DateCreated`` (with ``TimeCreated``) is the internal-control audit
        # pair Sage 100 carries on its history tables alongside ``DateUpdated``.
        # Raw, so a build that states a full timestamp keeps it, and never
        # defaulted from ``InvoiceDate``.
        "created_time": header.get("DateCreated") or None,
        "line_items": [
            {
                "line_item_id": ln.get("DetailSeqNo") or str(i),
                "item_id": ln.get("ItemCode") or "",
                "quantity": ln.get("QuantityShipped"),
                "rate": ln.get("UnitPrice"),
                "item_total": ln.get("ExtensionAmt"),
                "name": ln.get("ItemCodeDesc") or None,
                "sku": ln.get("ItemCode") or None,
            }
            for i, ln in enumerate(lines)
            if ln.get("ItemCode")
            and ln.get("QuantityShipped") not in (None, "")
        ],
    }


class Sage100Source:
    """The read source for one Sage 100 company.

    All window filtering is client-side: SData's ``where`` grammar exists but
    varies enough by provider build that a filter silently matching nothing
    would read as an empty book. Sage 100 histories are modest; the honest
    full listing costs minutes, not hours.
    """

    def __init__(self, client: Sage100Client, *,
                 since: Optional[date] = None,
                 until: Optional[date] = None) -> None:
        self._client = client
        self._since = since
        self._until = until
        self._tally = DocumentTally()

    @property
    def listed(self) -> dict[str, set[str]]:
        return self._tally.listed

    @property
    def listing_complete(self) -> set[str]:
        return self._tally.listing_complete

    @property
    def documents_fetched(self) -> int:
        return self._tally.documents_fetched

    def ping(self) -> dict[str, Any]:
        return self._client.ping()

    # ── the source protocol ──────────────────────────────────────────────────
    def list_contacts(self) -> Iterable[dict[str, Any]]:
        for row in self._client.resources("AR_Customer"):
            yield {
                "contact_id": _sage100_party_id(row, "ARDivisionNo",
                                                "CustomerNo"),
                "contact_name": row.get("CustomerName") or "",
                "status": ("inactive"
                           if (row.get("InactiveCustomer") or "N").upper() == "Y"
                           else "active"),
            }

    def list_vendors(self) -> Iterable[dict[str, Any]]:
        for row in self._client.resources("AP_Vendor"):
            yield {
                "contact_id": _sage100_party_id(row, "APDivisionNo", "VendorNo"),
                "contact_name": row.get("VendorName") or "",
                "status": "active",
            }

    def list_items(self) -> Iterable[dict[str, Any]]:
        for row in self._client.resources("CI_Item"):
            code = row.get("ItemCode") or ""
            product_type = (row.get("ProductType") or "").upper()
            yield {
                "item_id": code,
                "name": row.get("ItemCodeDesc") or code,
                "sku": code or None,
                "unit": row.get("StandardUnitOfMeasure") or None,
                "category_name": row.get("ProductLine") or None,
                "status": ("inactive"
                           if (row.get("InactiveItem") or "N").upper() == "Y"
                           else "active"),
                # ProductType: 1/F finished goods … 4/D discontinued; only a
                # miscellaneous/comment item has no shelf.
                "item_type": ("service" if product_type in ("M", "K", "5")
                              else "inventory"),
            }

    def list_invoices(self, skip: Optional[SkipPredicate] = None
                      ) -> Iterable[dict[str, Any]]:
        headers = list(self._client.resources("AR_InvoiceHistoryHeader"))
        lines = group_lines(
            self._client.resources("AR_InvoiceHistoryDetail"), "InvoiceNo")
        for header in headers:
            payload = sage100_translate_invoice(
                header, lines.get(header.get("InvoiceNo") or "", []))
            if not in_window(payload.get("date"), self._since, self._until):
                continue
            self._tally.saw("invoice", payload["invoice_id"])
            self._tally.documents_fetched += 1
            yield payload
        self._tally.complete("invoice")

    def list_sales_orders(self) -> Iterable[dict[str, Any]]:
        for row in self._client.resources("SO_SalesOrderHeader"):
            when = iso_date(row.get("OrderDate"))
            if not in_window(when, self._since, self._until):
                continue
            number = row.get("SalesOrderNo") or ""
            self._tally.saw("salesorder", number)
            yield {
                "salesorder_id": number,
                "salesorder_number": number or None,
                "customer_id": _sage100_party_id(row, "ARDivisionNo",
                                                 "CustomerNo") or None,
                "date": when,
                "shipment_date": iso_date(row.get("ShipExpireDate")),
                "status": row.get("OrderStatus") or "open",
            }
        self._tally.complete("salesorder")

    def list_purchase_orders(self) -> Iterable[dict[str, Any]]:
        for row in self._client.resources("PO_PurchaseOrderHeader"):
            when = iso_date(first(row, "PurchaseOrderDate", "OrderDate"))
            if not in_window(when, self._since, self._until):
                continue
            number = row.get("PurchaseOrderNo") or ""
            self._tally.saw("purchaseorder", number)
            yield {
                "purchaseorder_id": number,
                "purchaseorder_number": number or None,
                "vendor_id": _sage100_party_id(row, "APDivisionNo", "VendorNo")
                             or None,
                "date": when,
                "expected_delivery_date":
                    iso_date(row.get("RequiredExpireDate")) or "",
                "status": row.get("OrderStatus") or "open",
                "receives": [],
            }
        self._tally.complete("purchaseorder")


def _sage100_build_source(material: CredentialMaterial,
                          since: Optional[date] = None) -> Sage100Source:
    client = Sage100Client(
        base_url=material.value("base_url"),
        username=material.value("username"),
        password=material.value("password"),
        company=material.external_org_id or material.value("company"),
    )
    return Sage100Source(client, since=since)


register(ConnectorSpec(
    key=SAGE100_SYSTEM,
    label="Sage 100",
    company_term="company",
    credential_fields=(
        Field("base_url", "SData URL",
              placeholder="https://sage100.example.com:5493",
              help="The Sage 100 SData provider address (the server the "
                   "eBusiness/SData service runs on)."),
        Field("username", "Username",
              help="A Sage 100 user with SData access to the modules being "
                   "read."),
        Field("password", "Password", secret=True),
    ),
    connection_fields=(
        Field("company", "Company code", placeholder="ABC",
              help="The three-character Sage 100 company code."),
    ),
    external_id_field="company",
    setup_note=(
        "Reads Sage 100 through its SData feed: customers, vendors, the item "
        "master, invoice history with lines, and open orders. Sage 100's AP "
        "history carries GL distributions rather than item lines, so "
        "purchase costs are not read — margin stays unknown for this book "
        "and the screens say so rather than estimate."),
    permission_note=(
        "Granted on the Sage 100 user's role (Library Master → Main → Role "
        "Maintenance): SData access, plus inquiry rights on each module "
        "below."),
    permissions=(
        Permission("SData access on the user",
                   "The feed this reads through. Without it the credential is "
                   "accepted and no resource is served."),
        Permission("AR_Customer",
                   "Customers — who was sold to.", reads=("contacts",)),
        Permission("CI_Item",
                   "The item master.", reads=("items",)),
        Permission("AR_InvoiceHistoryHeader and AR_InvoiceHistoryDetail",
                   "Invoice history with its lines — what was sold, and for "
                   "how much. Both resources: headers alone import totals with "
                   "nothing under them.",
                   reads=("invoices",)),
        Permission("AP_Vendor",
                   "Suppliers. Optional: without it a purchase order names its "
                   "supplier only by code.",
                   required=False, reads=("vendors",)),
        Permission("SO_SalesOrderHeader",
                   "Sales orders — demand promised but not yet invoiced. "
                   "Optional.",
                   required=False, reads=("sales_orders",)),
        Permission("PO_PurchaseOrderHeader",
                   "Purchase orders — what is on the way from suppliers. "
                   "Optional: feeds the Supply screen.",
                   required=False, reads=("purchase_orders",)),
    ),
    build_source=_sage100_build_source,
    records_source_time=True,
    source_time_note=(
        "``DateCreated`` (with ``TimeCreated``) on "
        "``AR_InvoiceHistoryHeader`` — the internal-control audit columns Sage "
        "100 carries on its history tables beside the ``DateUpdated`` this "
        "connector already reads. The SData feed is parsed column by column "
        "with no field selection, so the value arrives whenever the provider "
        "serves it. Same two caveats as X3: the date and the time are separate "
        "columns and only the date is read, and neither carries a zone, so "
        "``normalize._recorded_at`` drops it until somebody decides which zone "
        "a Sage 100 book states its stamps in."),
))
