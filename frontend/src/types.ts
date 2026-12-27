import type { EntityOrigin } from "./platform/types";

/* There is no `Session` type here any more, and no `"sales" | "mgmt"` role
 * beside it. Both belonged to the Quote Builder's own login, which was a second
 * identity with a second role vocabulary — so "is this person management?" had
 * two answers in one browser, and the one the quote screen used came from a
 * demo account. The session is `platform/types.PlatformSession`, and the role
 * question is answered by `platform/ability.ts`. */

export interface Candidate {
  code: string;
  desc: string;
  rel: string;
  grade: string | null;
  brand: string | null;
  score: number | null;
  reason: string;
  attributes: Record<string, unknown>;
  /** The comparison did not cover everything the request specified — either
   *  nothing was comparable, or the request named a dimension this record does
   *  not carry — so `score` is a ceiling nothing pushed down rather than a
   *  measure of fit. Such a candidate is never `TECH` or `COMPAT` and is never
   *  auto-selected; the flag is here so a screen can say *why* it is only a
   *  possibility. */
  unverified?: boolean;
  /** Found by nearest-neighbour retrieval over the catalogue's descriptions,
   *  not by the engine's ranked pass. The engine still compared it — a record
   *  its gates reject is never offered — but nothing ranked it, so it has no
   *  `score`, is always `POSSIBLE`, and is never the selected supply. */
  retrieved?: boolean;
  /** The confirmed customer code this retrieved record was found through: the
   *  line is a near miss of a code this customer already confirmed means this
   *  product. Still retrieved, still `POSSIBLE`, still never selected — the
   *  confirmation answered an exact question once, and this line is not it. */
  alias?: string | null;
  /** What `alias` is. `"code"`: a mapping a person confirmed, which the
   *  engine resolves exactly when the line *is* the code. `"phrase"`: words a
   *  person had quoted as this record for this customer — a past choice the
   *  engine never reads, which asserts nothing about this line. */
  alias_kind?: "code" | "phrase" | null;
  /** Which of the company's catalogues — which manufacturer's — this record
   *  came from, by the catalogue's key. A company resolves against every
   *  catalogue it has built at once, so "which manufacturer's product is this"
   *  is part of a provenanced answer. Null where the record could not be read
   *  back, never a guess. */
  catalogue?: string | null;
}

export interface Economics {
  cost: number | null;
  list_price: number | null;
  recommended: number | null;
  quoted: number | null;
  margin: number | null;
  below_floor: boolean;
}

export interface LineStatus {
  kind: "ready" | "technical" | "operational" | "commercial";
  label: string;
}

export interface LineFlags {
  attention: boolean;
  procurement: boolean;
  missingBooks: boolean;
  manualReview: boolean;
  unresolved: boolean;
  substituted: boolean;
}

export interface Line {
  id: string;
  raw: string;
  reqCode: string;
  reqDesc: string;
  reqQty: number;
  rel: string;
  relLabel: string;
  /** A model read this line out of the customer's prose; a person has not yet
   *  checked it. Blocks the estimate until confirmed, one line at a time. */
  proposed: boolean;
  /** What the reader had to interpret, where it did. Empty for a line taken
   *  straight off the text. */
  reading: string;
  supplyCode: string | null;
  supplyDesc: string;
  sel: "AUTO" | "USER" | "MANUAL";
  avail: number | null;
  availUnknown: boolean;
  inBooks: boolean | null;
  shortage: number | null;
  quoted: number | null;
  /** Whose number `quoted` is: `LIST` is the catalogue rate the line opened at,
   *  `USER` is one a person put there. Null when there is no price.
   *
   *  A resolved line arrives priced at list so a long tender is not a column of
   *  typing. Without this the default was indistinguishable from a considered
   *  price, so a quote nobody had looked at showed a Quotation total in the same
   *  weight as a finished one. */
  priceSource: "LIST" | "USER" | null;
  recommended: number | null;
  /** Which cost the line's economics rest on, and from where. `CUSTOM` is a
   *  cost a person entered on this line; `BOOKS` is the connected ledger's own
   *  landed cost; `DEMO` is the offline stand-in adapter's hashed figure, which
   *  is not a purchase price and must not be read as one. `null` when no cost
   *  is on record at all.
   *
   *  Safe for both roles — it names a source, never a value, the same line
   *  `priceSource` sits on. */
  costBasis: "CUSTOM" | "BOOKS" | "DEMO" | null;
  /** Whether a hand-entered cost is on this line. Always sent; the number
   *  itself may not be — see `customCost`. */
  customCostSet: boolean;
  /** The hand-entered cost, when this reader may see it: management sees every
   *  one, the desk sees the ones the desk recorded. Absent — not null — where
   *  it is withheld, which is why the control reads `customCostSet` to know
   *  whether one exists. */
  customCost?: number | null;
  customCostNote?: string;
  customCostBy?: string | null;
  customCostAt?: string | null;
  lineTotal: number | null;
  createPhase: string | null;
  service: string | null;
  incompatReason: string | null;
  /** When the books facts on this line were last true — an ISO date for a
   *  line answered from a synced item master, `null` for one read live. A
   *  stock figure from Tuesday's pull is Tuesday's stock, and a line that
   *  cannot say so reads as though the books were consulted just now. */
  booksAsOf: string | null;
  /** Which adapter answered this line's books facts: the connected ledger
   *  read live (at `booksReadAt`), the last pull's synced master (true as of
   *  `booksAsOf`), or the offline stand-in, whose figures are hashed from the
   *  code. Null on a line no adapter has answered — and on a row persisted
   *  before the field existed, which must never be read as LIVE. */
  booksSource: "LIVE" | "SYNCED" | "DEMO" | null;
  /** Which quantity `avail` is: AVAILABLE is what can still be sold,
   *  ACTUAL_AVAILABLE nets off what is already promised, ON_HAND is everything
   *  on the shelf, committed included. Null with no figure. */
  stockKind: "AVAILABLE" | "ACTUAL_AVAILABLE" | "ON_HAND" | null;
  /** When a live read happened; null for a synced answer or the stand-in. */
  booksReadAt: string | null;
  status: LineStatus;
  flags: LineFlags;
  candidates: Candidate[];
  notes: string[];
  substituted: boolean;
  economics?: Economics;
}

export interface QuoteSummary {
  subtotal: number;
  /** Sales tax on the subtotal, in the organization's currency. */
  tax: number;
  /** What the jurisdiction calls it — "GST", "VAT", "Sales Tax". */
  taxLabel: string;
  /** The rate it was computed at, as a ratio (0.18), so the screen can state
   *  the rate it actually used rather than a rate it assumes.
   *
   *  `null` when the priced lines do not share one rate. The tax amount above
   *  is still exact — it is the sum of each line at its own rate — but there is
   *  no single rate to print, and printing one would state something false
   *  about a document the customer receives. */
  taxRate: number | null;
  /** How that tax was arrived at: how many priced lines carried a rate from the
   *  books, and how many fell back to the configured default.
   *
   *  `defaultRate` is `null` where this company has not said what it charges.
   *  The `assumed` lines are then in the total with no tax on them. */
  taxBasis: { known: number; assumed: number; defaultRate: number | null };
  grand: number;
  total: number;
  /** Lines with no rate at all — they contribute nothing to the total above. */
  unpriced: number;
  /** Lines priced, but still at the catalogue rate nobody has agreed to. */
  atListPrice: number;
}

/** What this quote has already sent to Zoho.
 *
 *  `current` is false once the quote's products, quantities or rates have moved
 *  since — the estimate exists but no longer describes what is on screen. */
/** What became of a send, named in the vocabulary of the system it went to.
 *
 *  `systemLabel` and `documentTerm` come from the server rather than being
 *  chosen here: telling a Business Central user their "estimate" was created
 *  names a record type their own system does not have, and the screen has no
 *  way of knowing which system a given quote's books are. */
export interface EstimateResult {
  ok: boolean;
  documentNumber: string | null;
  lineCount: number | null;
  blockers: string[];
  message: string;
  /** The connector key, and that system's own names for itself and for the
   *  document a quote becomes there. Carried on every answer this endpoint
   *  gives, refusals included: a screen saying what it failed to create still
   *  has to name it. With nothing connected they read "your books" / "quote". */
  system: string;
  systemLabel: string;
  systemShort: string;
  documentTerm: string;
  /** True where the document was already there under this quote's reference.
   *  "Sent" and "was already sent" are different facts. */
  alreadyExisted: boolean;
  /** The document was created but the quote's outcome could not follow it —
   *  a sentence to show beside the success, never a reason to call the send
   *  failed. Null when the bookkeeping went through. */
  warning: string | null;
  /** Which revision this send was, or would have been. Present on refusals
   *  too, so a screen can say which press went missing. */
  revision: number | null;
  /** On a revision, the number of the document it replaces. The source still
   *  holds it and a person voids it there; the platform never does (D2). */
  superseded: string | null;
}

/** What the ERP itself says about a document this platform wrote, once a sync
 *  has read it back. The ERP's own status word, the sync's classification of
 *  it, and the two dates the ERP recorded — never this platform's guess, and
 *  null until the sync has seen the document. */
export interface ErpSide {
  number: string | null;
  /** The ERP's own word, verbatim — `draft`, `sent`, `accepted`. */
  sourceStatus: string;
  /** WON / LOST / UNRECORDED as the sync classified that word. */
  outcome: string;
  decidedOn: string | null;
  clientViewedAt: string | null;
}

/** The send the source could not confirm — see `Quote.unverifiedSend`. */
export interface UnverifiedSend {
  /** The reference the write went out under; what to search the source for. */
  reference: string;
  revision: number;
  writtenAt: string | null;
  system: string;
  systemLabel: string;
  systemShort: string;
  documentTerm: string;
}

export interface QuoteEstimate {
  number: string;
  lineCount: number | null;
  /** Which revision of the quote this document is. 1 for the first send; an
   *  amended quote sent again is a new document under a new reference, and
   *  the number after it. A counter, not a figure. */
  revision: number;
  /** `ERP`: this platform wrote the document and `number` is its number
   *  there. `MANUAL`: a person said the quote went out another way; there is
   *  no document and `number` is empty. */
  channel: "ERP" | "MANUAL";
  current: boolean;
  /** The system holding it, and its own names for itself and the document.
   *  "Sent · SQ-1001" does not say where, and two connected systems can both
   *  answer to that number. */
  system: string;
  systemLabel: string;
  documentTerm: string;
  /** The same document as the ERP holds it, joined on system, company and
   *  the ERP's own id. Null until a sync has read it. */
  erp: ErpSide | null;
}

/** How the lines in this response were produced. Sent only by `/intake`, so it
 *  is optional on `Quote` — the screen uses it to say "read from your message,
 *  check each line" rather than presenting a model's reading as though somebody
 *  had typed it. Declared because the server sends it: an undeclared field and
 *  a renamed one look identical from here, which is what
 *  `backend/tests/test_frontend_contract.py` exists to tell apart. */
export interface QuoteIntake {
  read_by: "ai" | "pattern";
  detail: string;
  /** Whether the customer's own words went into the enquiry corpus. False is
   *  the ordinary case today — the capture only happens when the desk said how
   *  the enquiry arrived, because `InboundChannel` has no honest value for
   *  "some other way". Declared and shown rather than dropped: a screen that
   *  cannot tell "kept" from "channel not stated" is a screen nobody can use to
   *  fix the second. */
  captured: boolean;
}

export interface MarginFloor {
  count: number;
  worst: number;
  floor: number;
}

/** What a draft is waiting on — the server's vocabulary, from
 *  `quote_workspace.READINESS`. Decided by the same functions the send runs,
 *  so a row reading READY is one the send would accept. */
export type QuoteReadiness =
  | "WON" | "LOST"
  | "EMPTY" | "NEEDS_ATTENTION" | "MISSING_DETAILS" | "NO_CUSTOMER"
  | "UNVERIFIED_SEND" | "SENT" | "AWAITING_APPROVAL" | "NEEDS_APPROVAL" | "READY";

/** Who decided a quote — the server's `QuoteOutcomeSource`. A person here,
 *  or the ERP's own record of the document where nobody here has said. */
export type QuoteOutcomeSource = "HUMAN" | "ERP";

/** What a quote-level field can hold — the server's `quote_fields.KINDS`. */
export type QuoteFieldKind = "TEXT" | "MULTILINE" | "NUMBER" | "DATE" | "CHOICE";

/** One quote-level field the organization asks for. `required` is what the
 *  send enforces; `builtin` rows keep their key and kind and can be hidden
 *  but not removed. */
export interface QuoteFieldDefinition {
  key: string;
  label: string;
  kind: QuoteFieldKind;
  required: boolean;
  choices: string[];
  builtin: boolean;
}

/** Who a quote belongs to. */
export interface QuoteOwner {
  id: string;
  name: string;
}

/** One row of the quote workspace: a draft, whose it is, and what it waits on.
 *  Nothing here is cost — `total` is the quote's own selling total. */
export interface QuoteDraftSummary {
  id: string;
  number: string;
  /** Empty until somebody chooses — see `Quote.customer`. */
  customer: string;
  customerId: string | null;
  /** Which connected company's catalogue priced this quote, and its name.
   *  `company` is empty where nothing is connected. `origin` is the same fact
   *  in the shape every directory row carries, so the workspace filters by
   *  company the way the directory does; null where there is no company. */
  connectionId: string | null;
  company: string;
  origin?: EntityOrigin | null;
  lineCount: number;
  unpriced: number;
  total: number;
  readiness: QuoteReadiness;
  sent: {
    number: string; systemLabel: string; current: boolean;
    /** `ERP`: the books hold `number`. `MANUAL`: a person said it went out
     *  another way, and `number` is empty. Optional only so older fixtures
     *  need not build it; the server always sends it. */
    channel?: "ERP" | "MANUAL";
    /** Which send this is: 1 for the first, 2 and up for an amendment re-sent
     *  under a new reference. The server sends it on every sent row; it was
     *  undeclared here, and the contract check only ever saw a list with no
     *  sent draft in it. */
    revision: number;
    /** What the ERP says about the same document, once synced. */
    erp: ErpSide | null;
  } | null;
  /** Whose it is, and whether *this* reader may change it — the server's
   *  answer, in the same rule the mutations enforce. */
  ownerId: string | null;
  owner: string;
  canEdit: boolean;
  createdBy: string;
  updatedBy: string;
  createdAt: string | null;
  updatedAt: string | null;
}

/** One quote as the connected ERP raised it — read-only, and a different thing
 *  from `QuoteDraftSummary` above.
 *
 *  A draft is work in progress this platform owns and can change. This is an
 *  issued document in somebody else's system: the desk cannot edit it, and the
 *  readiness lifecycle (needs work / awaiting approval / ready to send) has no
 *  meaning for it. Two shapes rather than one with half its fields nulled,
 *  because a single type would invite a screen to offer Send on a quote that
 *  went out months ago.
 *
 *  Snake_case keys: served by the insight router, which lists this table beside
 *  `/unrecorded-quotes` and spells it that way. Not renamed on the way in —
 *  a rename here is a second spelling of the same row. */
export interface ErpQuote {
  quote_document_ref: string;
  number: string | null;
  customer_id: string | null;
  customer_label: string;
  /** The ERP's own status word, verbatim — `sent`, `expired`, `accepted`. */
  source_status: string;
  /** WON / LOST / UNRECORDED, as the sync classified that status. Silence is
   *  never read as a loss, so UNRECORDED is the common case and not a defect. */
  outcome: string;
  raised_on: string;
  expires_on: string | null;
  decided_on: string | null;
  /** The quote's own selling total. `null` where the ERP gave none — which is
   *  not zero, and must not be rendered as one. */
  value: number | null;
  opened_at: string | null;
  /** Which connected company's books raised it. `"Source not recorded"` where
   *  the connection is unknown — an absence named, not a blank. */
  company: string;
  /** The same fact as `company`, in the shape every directory row carries,
   *  so the ERP tab filters by company the way the directory does. Optional
   *  only so a test fixture need not build one. */
  origin?: EntityOrigin | null;
  /** The PIE quote this document was written from, where the platform wrote
   *  it — joined server-side on system, company and the ERP's own id. Null
   *  for a quote raised in the ERP by hand, which is most of them. */
  platform_quote?: { quote_id: string; number: string } | null;
  /** The PIE quote somebody started from this document ("Revise in PIE"),
   *  where one exists — the other direction from `platform_quote`. The page
   *  opens it rather than offering to pick the document up again. */
  platform_revision?: { quote_id: string; number: string } | null;
  /** What a person here recorded about this document, if a decision: the
   *  status, the reason and the winner where it was a loss, and when. Null
   *  where nobody has said. */
  recorded?: RecordedOutcome | null;
  /** The outcome of record — the person's decision first, the ERP's word
   *  where nobody here has said: WON / LOST / UNRECORDED. `outcome` above
   *  stays the ERP's own reading, so a screen can show both. */
  outcome_of_record?: string;
  outcome_source?: QuoteOutcomeSource | null;
  /** The organization's own fields on the quote, as the ERP holds them. Only
   *  the keys the source set: an absent custom field is not a category. */
  attributes: Record<string, string>;
}

/** A person's decision about an ERP quote, as the ERP tab shows it. */
export interface RecordedOutcome {
  status: QuoteOutcomeStatus;
  loss_reason: QuoteLossReason | null;
  lost_to: string | null;
  note: string | null;
  decided_at: string | null;
}

export interface ErpQuoteLine {
  line_number: number;
  item_code: string;
  /** The item master's name, empty where the code resolved to no product.
   *  Read from the catalogue server-side rather than copied onto the line, so
   *  a renamed item reads the same here as everywhere else. */
  item_name: string;
  description: string;
  /** The platform's item where the code matched one, `null` where it did not —
   *  which is a real state, not a failure. A quote line naming something that
   *  never became a catalogue item is real quoting activity. */
  product_id: string | null;
  qty: number | null;
  unit: string;
  /** `null` where the ERP gave none. A line nobody priced, not a free line. */
  rate: number | null;
  amount: number | null;
}

export interface ErpQuoteLines {
  quote_document_ref: string;
  lines: ErpQuoteLine[];
  /** Whether the breakdown has been pulled at all. `lines: []` cannot say this
   *  on its own — a quote with no lines and a quote whose lines were never read
   *  look identical — and a resumed sync leaves the second state behind. */
  lines_held: boolean;
  empty_reason: string | null;
}

export interface ErpQuoteBook {
  count: number;
  by_outcome: { WON: number; LOST: number; UNRECORDED: number };
  value_total: number | null;
  quotes_without_a_value: number;
  quotes_listed: ErpQuote[];
  listed: number;
  /** How many connected companies this organization has. The screen needs it
   *  to decide whether naming the book is information or noise: with one
   *  company every row says the same thing. */
  companies: number;
  currency: string;
  empty_reason: string | null;
}

export interface Quote {
  id: string;
  /** Who the quote is for. **Empty by default**: a quote starts with no
   *  customer and gains one when the desk chooses, so the screen must treat
   *  "" as a question still open rather than as a name. */
  customer: string;
  /** The platform's id for the customer, when one was picked rather than typed.
   *  Null until a customer is chosen, or on a quote started from a typed name. */
  customerId: string | null;
  /** Which connected company this quote is raised from, and therefore whose
   *  decoded catalogue every line on it resolved against. Null where the
   *  organization has no company connected — then nothing resolves, which the
   *  lines say for themselves. */
  connectionId: string | null;
  /** That company's name, for the identity strip — beside the customer, so a
   *  three-company desk can see the two agree. Empty where nothing is
   *  connected. */
  company: string;
  /** The ERP quote this one was started from ("Revise in PIE" on the ERP
   *  page), or null for a quote that revises nothing. Both halves of the
   *  pointer, because an ERP reference is unique only inside one book, and
   *  the book's name so the banner can say it. */
  revisionOf: {
    connection_id: string; ref: string; company: string;
    /** The ERP's own number for the document, where the sync holds it —
     *  what a person calls the quote; `ref` is the system's id. */
    number: string | null;
  } | null;
  number: string;
  /** Whether a quote exists for this yet.
   *
   *  False while somebody has the form open: pressing "New quote" no longer
   *  writes anything, so there is no number, nothing on the shared list, and
   *  nothing for a colleague to find. `number` is empty exactly while this is
   *  false — but the screens read *this*, because which table answered is
   *  something only the server knows and a reader inferring it from an empty
   *  string would be guessing. Save promotes the form and this becomes true. */
  saved: boolean;
  /** The key any Zoho estimate for this quote is written under. It is what
   *  makes sending twice return the first estimate rather than create a second,
   *  and what a person searches Zoho for when a send fails in a way the screen
   *  cannot resolve. */
  reference: string;
  /** When the server last wrote this quote's row. Every change is written
   *  through before it is answered, so this is also "when it was last
   *  changed" — there is no separate save. */
  savedAt: string | null;
  /** When its row last changed, saved quote or open form alike. What orders two
   *  answers about one quote that arrived the other way round. */
  changedAt?: string | null;
  /** Which system this quote is bound to, in that system's own words —
   *  `system` is the connector key, `systemLabel` its full name ("Zoho Books",
   *  "Dynamics 365 Business Central"), `systemShort` the same at the width a
   *  grid cell has for it, `documentTerm` what that system calls the document
   *  a quote becomes there ("estimate", "sales quote").
   *
   *  Every sentence on this screen that names the ledger reads them. They used
   *  to be absent, so the builder printed the word "Zoho" at every customer
   *  whatever they run. With nothing connected they read "your books" / "quote",
   *  which names no system rather than claiming one. */
  system: string;
  systemLabel: string;
  systemShort: string;
  documentTerm: string;
  /** Whether the item facts on these lines came from that system or from the
   *  offline stand-in. False is the default (`ZOHO_QUOTE_SERVICE=mock`), and
   *  it matters on screen: the stand-in derives in-books, stock and list
   *  price from a hash of the code, so "NOT IN BOOKS" beside the company's
   *  real system name is a sentence about nothing unless this is true. */
  booksLive: boolean;
  /** Set where this installation reads no books at all — production without live
   *  quoting — in the server's own sentence. The lines then carry no figures
   *  rather than invented ones, which is a different thing to tell somebody. */
  booksOff?: string | null;
  /** Whoever started the quote, until it is handed over. Only the owner
   *  changes a quote, plus managers where the policy allows. */
  ownerId: string | null;
  owner: QuoteOwner | null;
  /** Whether this reader may change the quote. The server refuses every
   *  mutation with a 403 naming the owner otherwise; the screen disables the
   *  same controls so the refusal is never the first thing somebody sees. */
  canEdit: boolean;
  /** Why nobody can change this quote any more, in the server's words, or null
   *  when somebody can. `canEdit` is false whenever this is filled. */
  closed: string | null;
  /** Quote-level details, keyed by the organization's field definitions. */
  fields: Record<string, string | number>;
  /** Labels of the mandatory details this quote has not answered. The send
   *  refuses while this is non-empty. */
  missingFields: string[];
  lines: Line[];
  summary: QuoteSummary;
  filterCounts: Record<string, number>;
  /** Manager and owner only, and *absent* rather than null for a salesperson —
   *  as is `filterCounts.MFLOOR`, for the reason `store._filter_counts` gives. */
  marginFloor?: MarginFloor | null;
  /** The document the source most recently *confirmed* for this quote, if
   *  any — never an unverified send, which is `unverifiedSend` below. */
  estimate: QuoteEstimate | null;
  /** A send whose reply was lost and whose settle read failed too. The source
   *  either holds a document under this reference or it does not, and the
   *  person opening the quote is told to look before pressing send again.
   *  Null when the last send was confirmed either way. */
  unverifiedSend: UnverifiedSend | null;
  /** Whether Send can write this quote into its book from here. False for a
   *  book this platform reads but cannot write to, and for a customer whose
   *  book cannot be placed — `sendBlock` then says why, in the server's own
   *  sentence, and the desk marks the quote as sent instead. */
  canSendToErp: boolean;
  sendBlock: string | null;
  /** Present when the last action taught the system something durable — today
   *  that is a confirmed "this customer's code means that product". Server-
   *  written prose, shown as-is; the client does not compose it. */
  note?: string;
  /** Present only when creating the item in the books failed, and carrying why.
   *  The line already reads CREATE FAILED; this is the reason, so the screen
   *  does not have to say "something went wrong". */
  createItemError?: string;
  /** Only on an intake response. */
  intake?: QuoteIntake;
}

/* ── Quote intelligence (deterministic; app/commercial) ──────────────────────
 * Cost, margin and every figure derived from them are absent for a sales role
 * — the server never sends them, so there is nothing here to hide in the UI.
 */
export type DataClass = "OPERATIONAL" | "RESTRICTED";
export type Severity = "CRITICAL" | "WARNING" | "INFO";

export interface PriceReference {
  code: string;
  label: string;
  value: number;
  basis: string;
  data_class: DataClass;
  as_of: string | null;
  txn_count: number;
  qty_band: string | null;
}

export interface QuoteException {
  code: string;
  severity: Severity;
  title: string;
  detail: string;
  manager_detail?: string | null;
  impact_amount: number | null;
  impact_data_class: DataClass;
  reference_code: string | null;
  requires_approval: boolean;
  policy: boolean;
  inputs?: Record<string, unknown>;
}

export interface QuoteLineEconomics {
  unit_cost: number | null;
  /** A cost a salesperson entered that is lower than the one on record, so was
   *  not used. Null when there is none; management only, like the rest here. */
  cost_set_aside?: number | null;
  /** The cost above is one a salesperson typed, with nothing on record behind it. */
  cost_desk_only?: boolean;
  quoted_unit_price: number | null;
  qty: number;
  line_revenue: number | null;
  cogs: number | null;
  gross_profit: number | null;
  margin: number | null;
}

export interface LineIntelligence {
  line_id: string;
  product_id: string | null;
  product_ref: string;
  resolved: boolean;
  qty: number;
  quantity_band: { index: number; low: number; high: number | null; label: string };
  as_of: string;
  references: PriceReference[];
  references_withheld: string[];
  exceptions: QuoteException[];
  worst_severity: Severity | null;
  requires_approval: boolean;
  blocking: boolean;
  data_quality: {
    data_sufficiency: "SUFFICIENT" | "PARTIAL" | "INSUFFICIENT";
    reasons: string[];
    transaction_count: number;
  };
  thresholds_version: string;
  engine_version: string;
  economics?: QuoteLineEconomics | null;
  position?: {
    current_margin: number | null;
    historical_margin: number | null;
    margin_change_pp: number | null;
    cost_change_pct: number | null;
    price_change_pct: number | null;
    erosion_kind: string;
    peer_count: number;
    transaction_count: number;
  } | null;
  drilldown?: { customer_id: string; product_id: string } | null;
}

export type QuoteOutcomeStatus = "DRAFT" | "SENT" | "WON" | "LOST";

/** Why a quote was lost — the customer's reason, as heard.
 *
 *  PRICE, DELIVERY and COMPETITOR all mean somebody else supplied it, so the
 *  spend is evidence about what this customer buys elsewhere.
 *  CUSTOMER_CANCELLED means nobody supplied it. NO_DECISION means it is still
 *  nobody's and may yet move.
 *
 *  NOT_RECORDED is only ever read, never sent: it marks a loss decided before
 *  the vocabulary existed, which is not the same as somebody answering
 *  "no decision". The server's `loss_reasons` list cannot contain it. */
export type QuoteLossReason =
  | "PRICE"
  | "DELIVERY"
  | "COMPETITOR"
  | "CUSTOMER_CANCELLED"
  | "NO_DECISION";

/** Which quote an outcome is about. Two id spaces, never one bare `string`.
 *
 *  `quoteId` names a quote this platform priced and holds lines for.
 *  `documentRef` names one the ERP raised itself, and carries that system's own
 *  id — the value in `quote_documents.external_ref`, never the surrogate a
 *  re-sync re-mints. The second is most of the book: roughly three quarters of
 *  the estimates on it were never seen by the platform at all, and until the
 *  server made both keys optional there was no request body that could name one.
 *
 *  A union rather than two optional fields, because `set_outcome` refuses an
 *  outcome that is about no document at all and this is that refusal moved to
 *  compile time. Both keys together stays legal, deliberately: it is the
 *  *normal* shape for a platform quote pushed to the ERP, and a stricter type
 *  would make the ordinary case the one needing a cast.
 *
 *  Two named fields rather than a positional `string` for the reason the server
 *  keeps the columns apart. Both are strings and neither means anything in the
 *  other's space, so a single parameter lets a Zoho estimate id be passed where
 *  a platform quote id belongs with no error at any layer — writing an outcome
 *  row keyed on a quote this platform never priced, which is a row no later
 *  lookup finds. */
export type QuoteOutcomeSubject =
  | { quoteId: string; documentRef?: string }
  | { quoteId?: string; documentRef: string };

export interface QuoteOutcome {
  /** Null on an outcome recorded against a quote the ERP raised: the platform
   *  never priced it and holds no id of its own for it. This was a plain
   *  `string`, which is the same defect a plain `number` over a nullable figure
   *  is — the type asserting a guarantee the server does not make, so the one
   *  shape that needs handling is the one that type-checks silently. */
  quote_id: string | null;
  /** The source ERP's own id for the quote this outcome is about. Null on a
   *  quote the platform priced and never pushed. Both non-null is normal and
   *  means one estimate, priced here and raised there. */
  quote_document_ref: string | null;
  /** Whose quote the row says it is — the name it was recorded against and
   *  the platform id where one was resolved. Sent by the server and read by
   *  nothing in the browser yet; declared because the contract check reads
   *  both directions, and a field the server sends that the browser does not
   *  name is indistinguishable from a rename. */
  customer_ref: string;
  customer_id: string | null;
  status: QuoteOutcomeStatus;
  note: string | null;
  /** Null is the NOT_RECORDED bucket: a loss decided before the vocabulary
   *  existed. Not the same as a recorded NO_DECISION, and a screen should
   *  render the two differently. */
  loss_reason: QuoteLossReason | null;
  lost_to: string | null;
  sent_at: string | null;
  decided_at: string | null;
  allowed_next: QuoteOutcomeStatus[];
  /** What a person may choose. Served rather than hardcoded here, so the form
   *  and the rule cannot drift — UNKNOWN is deliberately absent from it. */
  loss_reasons: QuoteLossReason[];
}

export interface QuoteIntelligence {
  customer: { customer_id: string | null; label: string | null; resolved: boolean; ref: string };
  as_of: string;
  lines: LineIntelligence[];
  summary: {
    lines_assessed: number;
    lines_unresolved: number;
    exceptions_total: number;
    insufficient_data: number;
    // Absent for a salesperson, not zero: both counts are derived from cost, and
    // a count over lines the caller priced locates the floor faster than the
    // per-line flag does. Optional here because the server omits them — a
    // required field would be the client asserting a guarantee the server does
    // not make.
    critical?: number;
    requires_approval?: number;
  };
  outcome: QuoteOutcome | null;
  thresholds_version: string;
}

/** A document a customer sent, as `enquiry/documents.summary` publishes it.
 *
 *  **Never the bytes.** The content is served by its own endpoint, as an
 *  attachment, and the server's projection names its fields one by one so a
 *  new column cannot join a response by being added to the table. This
 *  interface is the browser's half of that promise. */
export interface RfqDocument {
  rfq_document_id: string;
  filename: string;
  /** What the bytes ARE, decided by the server from their leading bytes —
   *  never what the upload claimed they were. */
  content_type: string;
  content_type_declared: string;
  /** `null` when the upload declared nothing: unknown, not agreement. */
  type_matches_declaration: boolean | null;
  byte_size: number;
  content_sha256: string;
  licence_note: string;
  uploaded_by_user_id: string | null;
  created_at: string | null;
}

/** A hand search for an item — `GET /api/v1/quotes/{id}/item-search`.
 *
 *  Two sources, kept apart because they answer different questions. The
 *  catalogue says a product exists and what it decodes to; the books say this
 *  business already sells it, under this code. A record can be in one and not
 *  the other, and which one it came from changes what happens when it is
 *  selected — a catalogue record the books do not carry comes back NOT IN
 *  BOOKS with no price, and the screen offers to create it.
 *
 *  **No money, and no field for any.** Search answers *which item*. What it
 *  costs, what it lists at and what is on the shelf are the books' answer
 *  about a line that has one, read live at selection. */
export interface ItemSearch {
  query: string;
  catalogue: CatalogueSearch;
  books: { records: BookItem[]; searched: number };
}

/** The catalogue half.
 *
 *  `available` is the field that matters and the reason this is not just an
 *  array. A person is usually here *because* the engine did not answer, so an
 *  empty list must not stand for both "searched, and this catalogue does not
 *  carry it" and "there was nothing to search". The second carries `reason`,
 *  which the screen prints as the server worded it. */
export interface CatalogueSearch {
  records: CatalogueRecord[];
  available: boolean;
  reason: string | null;
  /** How many catalogue records the description pass ran against, so "nothing
   *  found" can be read beside the size of the thing that produced it. */
  searched: number;
}

/** One catalogue record, as a search result.
 *
 *  Deliberately **not** a `Candidate`: nothing here was compared against a
 *  requirement, so there is no `rel` and no `score`. A relationship word would
 *  be this organization's equivalence policy applied to a comparison that
 *  never ran. */
export interface CatalogueRecord {
  code: string;
  desc: string;
  grade: string | null;
  brand: string | null;
  /** Which of this company's manufacturer catalogues the record came from. */
  catalogue: string | null;
  /** How alike the descriptions read, or `null` when the record was found
   *  because it *is* the code — a distinction, not a missing number. */
  similarity: number | null;
  attributes: Record<string, unknown>;
}

/** One item out of this company's synced ERP master. */
export interface BookItem {
  /** What to select. The product's name — see `Repository.search_items` for
   *  why it is not the stored SKU, which is a normalised matching key. */
  code: string;
  name: string;
  externalId: string;
  manufacturer: string | null;
  uom: string | null;
  /** An inactive item exists in the ledger and cannot go on a document. */
  active: boolean;
}
