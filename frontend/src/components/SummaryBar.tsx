import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Paper from "@mui/material/Paper";
import Typography from "@mui/material/Typography";
import type { Quote } from "../types";
import type { Blocker } from "./lineProblems";
import { Tip } from "../Tip";
import { Stat, TOUCH } from "../platform/kit";

/** What the quote comes to, and the one action that sends it.
 *
 * Sticky at the foot of the content column rather than fixed to the viewport.
 * Fixed was right when the Quote Builder owned the whole window; inside the
 * platform shell it slid underneath the navigation drawer and covered whatever
 * was at the bottom of every other screen's scroll.
 *
 * **And not sticky at all on a phone.** Sticky is cheap while this is one row:
 * at a desk it is about 80px and the grid keeps the rest. At 390px the same
 * content wraps into five stacked blocks — two figures, what the total covers,
 * the alert naming what is unsettled, and the send — measured at 254px of an
 * 844px screen, and it sat on top of the line cards for the whole of the work
 * it was summarising. A running total is worth a third of a desk; it is not
 * worth a third of a phone, where the thing underneath it is the rate field
 * somebody is there to fill in. Below `sm` it is the last block on the page,
 * which is where you scroll to when you are ready to send.
 */
export function SummaryBar({
  quote,
  onMarkSent,
  selectedCount,
  onDiscount,
  onCreateEstimate,
  busy,
  readOnly = false,
  gateBlockedReason,
  blockers,
  covers }: {
  quote: Quote;
  /** The reader may not change this quote: the discount and the send are
   *  disabled, and the send says whose quote it is. */
  readOnly?: boolean;
  selectedCount: number;
  onDiscount: (pct: number) => void;
  onCreateEstimate: () => void;
  busy: boolean;
  /** Why the quote cannot be sent, from the approval gate. Shown here so the
   *  reason sits next to the button rather than arriving as a failure. */
  gateBlockedReason: string | null;
  /** Everything still standing between this quote and the customer, counted
   *  the way the grid shows it — see `lineProblems.blockersFor`.
   *
   *  The send used to be a button that looked ready until it was pressed, and
   *  then a sentence about work done fourteen lines ago. It says how many
   *  things remain before anybody presses it, and every one of them is marked
   *  on the row it belongs to. */
  blockers: Blocker[];
  /** What the total covers, and what it leaves out. */
  covers: string | null;
  /** A person says it went out another way. Optional only so a caller with
   *  no manual path need not wire it. */
  onMarkSent?: () => void;
}) {
  const hasLines = quote.lines.length > 0;
  const sent = quote.estimate !== null && quote.estimate !== undefined;
  // Whether Send can write into the books at all — decided by the server on
  // the draft (`canSendToErp`), never guessed here. Where it cannot, the
  // primary action is to mark the quote as sent, and the reason is the
  // server's own sentence.
  const canSend = quote.canSendToErp !== false;
  const current = sent && quote.estimate!.current;
  // A document the books hold for exactly this content: nothing to send. A
  // manual mark of the same content is not that — the books hold nothing,
  // and Send may still write it, as the next revision.
  const alreadySent = current && quote.estimate!.channel === "ERP";
  const alreadyMarked = current && quote.estimate!.channel === "MANUAL";
  // What the send actually creates, in the words of the system it creates it
  // in — "Zoho Books estimate", "Dynamics 365 Business Central sales quote".
  // This button said "Create Zoho estimate" to every customer, which names a
  // record type most of them do not have. See `Quote.systemLabel`.
  //
  // The bare document term where no system is connected: `systemLabel` is
  // "your books" there, and "Create your books quote" is not a sentence.
  const document = quote.system
    ? `${quote.systemLabel} ${quote.documentTerm}`
    : quote.documentTerm;

  return (
    <Paper
      variant="outlined"
      sx={{
        position: { xs: "static", sm: "sticky" }, bottom: 0, zIndex: 2,
        mt: 3, p: 1.5,
        display: "flex", alignItems: "center", flexWrap: "wrap",
        gap: 3, rowGap: 1.5,
        boxShadow: "var(--shadow-md)",
        bgcolor: "var(--color-neutral-100)",
      }}
    >
      <Stat
        label="Subtotal"
        value={quote.summary.subtotal}
        exact
        /* What the figure leaves out, next to the figure. A four-line quote
           with two unresolved lines printed a Quotation total in the same
           weight as a finished one, with nothing saying it was the total of
           half a quote — and every priced line was still at the catalogue rate
           nobody had looked at. */
        note={caveat(quote)}
      />
      {quote.summary.tax > 0 && (
        /* Label and rate both come from the server. They used to be a literal
           "GST 18%" here beside a number computed from a literal 0.18 in
           store.py — the same fact stated twice, in two languages.

           Shown on the *amount*, not on the rate. The rate is null whenever the
           priced lines do not share one, and keying the whole Stat off the rate
           meant a mixed-rate quote dropped the tax line off the screen while
           still carrying it in the Quotation total below — money in the total
           with nothing on screen accounting for it. */
        <Stat
          label={taxLabel(quote.summary)}
          value={quote.summary.tax}
          exact
          note={taxNote(quote.summary)}
        />
      )}
      <Stat label="Quotation total" value={quote.summary.grand} strong exact
            note={untaxed(quote.summary)} />

      <Box sx={{ flex: 1 }} />

      {!hasLines && (
        <Typography variant="body2" color="text.secondary">
          Paste an RFQ to start building the quote.
        </Typography>
      )}

      {/* What the total is the total of. Beside the figures rather than under
          the subtotal, because it is a sentence about the quote and not about
          one of the three numbers. */}
      {hasLines && covers && (
        <Typography variant="body2" color="text.secondary" sx={{ maxWidth: "44ch" }}>
          {covers}
        </Typography>
      )}

      {hasLines && blockers.length > 0 && (
        /* Every one of these is marked on its own row. The list here is the
           count and the map, not the explanation — the explanation is next to
           the line it is about, which is the whole of this screen's argument
           with the version that reported them all at Send. */
        <Alert severity="warning" sx={{ py: 0, maxWidth: 460 }}>
          <b>{blockers.length === 1 ? "One thing" : `${blockers.length} things`} to settle first</b>
          {" — "}
          {blockers.map((b) => b.text).join(" · ")}
          {gateBlockedReason && (
            <Tip text="The block is enforced when the estimate is created, not merely advised — the request goes nowhere until the approval is answered. An approval covers the item, quantity and price it was granted at, so changing one of them reopens it." />
          )}
        </Alert>
      )}

      {selectedCount > 0 && (
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
          <Typography variant="body2" color="text.secondary">
            {selectedCount} selected
          </Typography>
          <Button
            variant="outlined"
            size="small"
            sx={TOUCH}
            title="Apply a 10% discount to the selected lines"
            onClick={() => onDiscount(10)}
            disabled={readOnly}
          >
            Apply 10% discount
          </Button>
        </Box>
      )}

      {/* What this quote has already sent. The estimate number used to exist
          only inside a three-second snackbar, so the single most important
          outcome of the whole screen was gone before it could be written down —
          and the button beside it still said "Create Zoho estimate" in primary,
          which is how the same quote reached Zoho three times. */}
      {sent && (
        <Chip
          size="small"
          color={quote.estimate!.current ? "success" : "default"}
          variant="outlined"
          label={[
            // "r2" only from the second revision on: a first send is not a
            // revision to the person who made it, and the suffix is what
            // tells two documents for one quote apart in the books.
            quote.estimate!.channel === "MANUAL"
              ? (quote.estimate!.revision > 1
                  ? `Marked as sent r${quote.estimate!.revision}` : "Marked as sent")
              : (quote.estimate!.revision > 1 ? `Sent r${quote.estimate!.revision}` : "Sent"),
            // A manual send has no number and no system holding one.
            ...(quote.estimate!.channel === "MANUAL"
              ? [] : [quote.estimate!.systemLabel, quote.estimate!.number]),
            ...(quote.estimate!.current ? [] : ["amended since"]),
          ].join(" · ")}
        />
      )}
      {/* A send the books never confirmed. The reply was lost and the re-read
          failed too, so nobody — not this platform, not the person who pressed
          it — knows whether a document exists. The reference is the whole of
          what the next person needs: look for it there first. Pressing Send
          again retries under the same reference, and the books' own check
          reports the document if it is there rather than creating a second. */}
      {quote.unverifiedSend && (
        <Alert severity="warning" sx={{ py: 0, maxWidth: 460 }}>
          <b>Unverified send</b>
          {" — "}
          {`${quote.unverifiedSend.systemLabel} did not confirm the `
            + `${quote.unverifiedSend.documentTerm} sent`}
          {quote.unverifiedSend.writtenAt
            ? ` on ${new Date(quote.unverifiedSend.writtenAt).toLocaleString()}`
            : ""}
          {`. Look for reference ${quote.unverifiedSend.reference} there before `
            + "sending again; Send retries under that reference and reports the "
            + `${quote.unverifiedSend.documentTerm} if it is already there.`}
        </Alert>
      )}
      {/* What the ERP itself says about that document, once a sync has read it
          back. "Sent" above is this platform's claim — a document was written
          into the books; the word here is the ERP's own, verbatim, and it is
          the one that says whether anybody has put it in front of the customer.
          Absent until the sync has seen the document, not a guess. */}
      {sent && quote.estimate!.erp && (
        <Chip
          size="small"
          variant="outlined"
          label={`${quote.systemShort}: ${quote.estimate!.erp.sourceStatus.replace(/_/g, " ") || "—"}`}
          title={`What ${quote.systemLabel} itself says about this document, as of the last sync.`}
        />
      )}

      {/* The manual way out. Primary where Send cannot write into the books
          at all; otherwise beside it, for the quote that went out as a PDF.
          Hidden once the current content is already sent either way. */}
      {onMarkSent && !current && !quote.unverifiedSend && (
        <Button
          variant={canSend ? "outlined" : "contained"}
          sx={TOUCH}
          title={
            readOnly
              ? `Only ${quote.owner?.name || "the owner"} can mark this quote as sent.`
              : blockers.length
                ? `${blockers.map((b) => b.text).join(" · ")} — each is marked on its own line above.`
                : quote.sendBlock
                  ? `${quote.sendBlock} Marking it as sent records the quote as it stands, with no document number.`
                  : "The quote went out another way — a PDF, a phone call. Records it as sent, as it stands, with no document number."
          }
          onClick={onMarkSent}
          disabled={busy || readOnly || !hasLines || blockers.length > 0}
        >
          Mark as sent
        </Button>
      )}
      {canSend && <Button
        variant={alreadySent ? "outlined" : "contained"}
        sx={TOUCH}
        title={
          readOnly
            ? `Only ${quote.owner?.name || "the owner"} can send this quote.`
            : blockers.length
              ? `${blockers.map((b) => b.text).join(" · ")} — each is marked on its own line above.`
              : (!hasLines
            ? "Add lines before creating the estimate"
            : quote.unverifiedSend
              ? `Retries the send under reference ${quote.unverifiedSend.reference}. `
                + `${quote.systemLabel} reports the ${quote.documentTerm} if it is `
                + "already there and creates it only if it is not."
            : alreadySent
              ? `This quote is already ${document} ${quote.estimate!.number}. `
                + "Nothing has changed since, so sending again returns the same one."
              : alreadyMarked
                ? `Marked as sent by hand; ${quote.systemLabel} holds nothing for it. `
                  + `This writes it there as the next revision.`
              : sent
                ? `The quote has changed since it was sent — this creates a new ${quote.documentTerm}`
                : `Send this quote into ${quote.systemLabel}`)
        }
        onClick={onCreateEstimate}
        disabled={busy || readOnly || !hasLines || blockers.length > 0
                  || (alreadySent && !quote.unverifiedSend)}
      >
        {/* "Send", not "Create".
          *
          * This button said `Create ${document}` — "Create Zoho Books estimate"
          * — about 700px below a "New quote" button that genuinely creates a
          * quote. Two near-homographs on one screen for opposite actions, and
          * the destructive one wore the gentler verb: this writes a document
          * into the customer's books and cannot be taken back from here. The
          * tooltip beside it has said "Send this quote into Zoho Books" the
          * whole time, so the label was the half that was wrong.
          *
          * One verb through the whole flow, including the amended case, and
          * the disabled states keep the same name rather than renaming the
          * control after its own precondition — "Add lines to enable" told a
          * reader what was missing at the cost of the button's identity, and
          * the reason is on the tooltip either way. */}
        {busy
          ? "Sending…"
          : blockers.length
            ? `${blockers.length} to settle first`
            : quote.unverifiedSend
              ? `Retry send to ${quote.systemLabel}`
              : alreadySent
                ? "Already sent"
                : sent && !alreadyMarked
                  ? `Send amendment to ${quote.systemLabel}`
                  : `Send to ${quote.systemLabel}`}
      </Button>}
      {/* Where nothing can be sent from here, the server's sentence says why,
          on the draft — not after fourteen lines of work at the button. Not
          once the quote is marked: the sentence's advice has been taken. */}
      {!canSend && quote.sendBlock && !current && (
        <Typography variant="body2" color="text.secondary" sx={{ maxWidth: "44ch" }}>
          {quote.sendBlock}
        </Typography>
      )}
    </Paper>
  );
}

/** One figure in the bar. `CurrencyValue` rather than a bare `money()` so the
 *  three of them line up on the decimal, which is the whole reason it exists. */
/* `Stat` was defined here and is `kit.Stat` now: the ERP quote page needed the
   same label/figure/note block under its own line grid, and a second copy is
   how two summaries come to disagree about what an em dash means. */

/** What the subtotal is not counting, or has not been looked at.
 *
 *  Both facts or neither: a line with no rate is missing from the figure, and a
 *  line still at the catalogue rate is in it at a number nobody chose. Stated
 *  once, under the figure it qualifies, rather than as a fourth banner. */
function caveat(quote: Quote): string | null {
  const { unpriced, atListPrice } = quote.summary;
  const parts: string[] = [];
  if (unpriced > 0) parts.push(`${unpriced} line(s) not priced`);
  if (atListPrice > 0) parts.push(`${atListPrice} still at list`);
  return parts.length ? parts.join(" · ") : null;
}

/** The tax heading: the rate where the priced lines share one, and the tax's
 *  name alone where they do not.
 *
 *  "GST" over a quote holding an 18% line and a 12% one is the honest heading.
 *  "GST 18%" over the same quote is a statement about a document the customer
 *  will receive, and it is false. */
function taxLabel(s: Quote["summary"]): string {
  if (s.taxRate === null) return `${s.taxLabel} (mixed rates)`;
  return `${s.taxLabel} ${percent(s.taxRate)}%`;
}

/** Every digit the rate has: 8.25% printed as 8.3% is a different rate. */
function percent(ratio: number): string {
  return String(Number((ratio * 100).toFixed(4)));
}

/** What the tax figure rests on, in the same place `caveat` says what the
 *  subtotal leaves out — and for the same reason. A total assembled from rates
 *  the books stated and one assembled from a configured default read
 *  identically until somebody says which this is. */
function taxNote(s: Quote["summary"]): string | null {
  const { assumed, defaultRate } = s.taxBasis;
  if (assumed === 0 || defaultRate === null) return null;
  return `${percent(defaultRate)}% assumed on ${assumed} line(s) — no rate in the books`;
}

/** The lines that are in the total with no tax on them, because neither the
 *  books nor the company has said what to charge.
 *
 *  Under the total and not under the tax: with no rate at all there is no tax
 *  figure on the bar for a note to sit under. A rate of 0 is not this. It is a
 *  company that charges none, and the total is then complete. */
function untaxed(s: Quote["summary"]): string | null {
  const { assumed, defaultRate } = s.taxBasis;
  if (assumed === 0 || defaultRate !== null) return null;
  return `No tax on ${assumed} line(s): no rate in the books or in Settings`;
}
