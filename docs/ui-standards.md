# UI standards

A clean, modern enterprise application. Information density, clarity and speed
over decoration. Every component should help somebody make a decision quickly,
and the whole application should behave the same way everywhere.

This is a standing standard: it applies whenever UI is written or changed, not
only when somebody remembers it. Where an existing screen departs from it,
improve that screen **incrementally** while it is being touched for another
reason — preserving what it does and avoiding a redesign nobody asked for.

---

## 1. Layout

Material UI is the design system.

| Use | For |
|---|---|
| `Box` | general layout |
| `Stack` | vertical and horizontal spacing |
| `Grid` | responsive page layouts |
| `Container` | only where a page-width constraint is genuinely required |

Avoid unnecessary nesting. A `Box` inside a `Box` inside a `Stack` that all
share one purpose is one element.

## 2. Surfaces — `Paper` almost always

`Paper` is the default surface for everything on a dashboard: KPI tiles,
charts, filters, widgets, tables, action panels, summary sections, risk panels,
insights.

`Card` is reserved for a **self-contained business entity** — a customer, a
product, a purchase order, a sales order, a recommendation. Something with an
identity you could open, act on, or send to somebody.

> A `Card` used as a generic container is the most common way an enterprise UI
> starts looking like a consumer one. If the thing inside has no identity of its
> own, it is a `Paper`.

## 3. Tables

AG Grid Community, for all tabular data — through `platform/DataGrid.tsx`, which
is the wrapper that carries this app's theme, its pagination defaults, its
responsive column hiding and its empty state. Keep column sizing, filtering,
sorting and virtualization at enterprise grade, and keep every grid responsive
and performant.

**Where the line is.** A `<table>` is right for a *fact panel* — a label and a
value, four rows, sized by the shape of the screen — and for the accessible
table under a chart (§13). It is wrong the moment the row count is set by the
size of the business: an RFQ, a customer list, a user directory. That is the
test to apply, and `platform/DataGrid.tsx` states it at the top of the file.

**Extend the wrapper; do not open `AgGridReact` beside it.** Selection, row
identity, row classes, editable cells and Enter-to-open all live on
`DataGridProps` because the quote grid needed them — the next grid that needs
one of them gets it for free, and a second wrapper is how two grids end up
disagreeing about what a selected row looks like.

Wide grids scroll inside their own box; the page never scrolls sideways.

**A column of chips is usually a strip.** Where a state is true of some rows and
not most — a line with no item, a price that needs signing off, a shortfall —
`renderRowDetail` draws it under the row it is about, with the fix as a button.
The quote grid went from eleven columns to five that way: four of them were
columns describing states, rendered on every row to be read on four. The
question to ask is whether every row has something to say in that column; if it
does not, the column is paying width for the rows that do not.

## 4. Typography

One hierarchy, used consistently:

```
Page title  →  Section header  →  Widget title  →  Label  →  Value  →  Secondary metadata
```

No excessive sizes, and no per-screen invention. If a screen needs a size the
ramp does not have, the ramp is probably wrong — change it once, in the theme.

## 5. Buttons

`Button`, `IconButton`, and `ToggleButton` where a control genuinely toggles.

Few primary buttons. A screen with six contained buttons has no primary action,
because the eye cannot pick one. The primary action should be obvious without
being read.

**`ToggleButton` is still button-shaped, so read the line above as being about
one of several, not about on and off.** It draws a rectangular bordered control
with a label whose only state cue is its fill, which is right for an exclusive
pick — the record kinds on the identity screen, the credential kinds on
connections — where the row of them is the thing that says a choice is being
made. On a lone on/off it is not: there is no row, so an on one and an off one
differ by a tint and it reads as an action whose last press happened to stick.

The Quote Builder's economics control is the case that settled this. It went
`Button` with a hand-written `aria-pressed`, then `ToggleButton` on the strength
of the sentence above, and was reported as "a button, not a toggle" both times
by the person using it. That report is correct and this paragraph exists so the
next person does not spend the same round on it. A standalone on/off is a
`Switch` — §8 — whatever row it sits in; the API being named `ToggleButton` is
not an argument about what a reader sees.

## 6. Status

Standardised on `Chip`, `Alert`, `Badge` and `Tooltip`.

**Never custom coloured text.** Colour alone fails for a substantial minority of
readers, in greyscale print, and under forced-colours mode. A chip carries a
shape and a word as well as a hue; coloured text carries only the hue.

## 7. Feedback

`Snackbar`, `Dialog`, `CircularProgress`, `LinearProgress`, `Skeleton`.

No custom loading implementations. A hand-rolled shimmer is a second thing to
keep in step with the theme, and it is the one that gets forgotten.

## 8. Forms

`TextField`, `Select`, `Autocomplete`, `Checkbox`, `Switch`, date pickers.
Consistent spacing, and consistent validation behaviour — a field that
validates on blur next to one that validates on submit teaches nothing.

**`Switch` is listed here but is not confined to a form.** It is the control for
any standalone on/off that holds a state rather than performing an action,
including one sitting in a header among buttons — the run log's "Problems only"
and the Quote Builder's "Economics" are both that, and both are right. Pair it
with `FormControlLabel` and spread `kit.TOUCH`: a bare switch is about 20px of
hit target, and these screens are used standing up next to a machine. Reach for
`Checkbox` instead when the thing is one of a list being ticked rather than a
mode being left on.

## 9. Navigation

`AppBar`, `Tabs`, `Breadcrumbs`, and a `Drawer` on a phone. Consistent
throughout.

**A `Tabs` strip below `sm` is a button and a menu, not a strip.** MUI's
scrollable variant renders two scroll arrows and then hides them below `sm`, so
the tabs past the fold are reachable only by swiping something that gives no
sign it can be swiped — the drawer's lesson below, one component over.
Measured on Setup at 390px: the strip overflowed its scroller by 98px with two
tabs clipped out of frame and `scrollButtons=2 hidden=2`. Turning the arrows on
made it worse, because they cost about 80px of a 390px row. So
`DestinationTabs` draws one full-width button naming the current tab and a menu
holding every destination; the items stay `RouterLink`s, because a `Select`
here would break ctrl-click and "open in a new tab" on every tab in the
product. `e2e/.shots/tabstrip.mjs` is the measurement, and it is the shape of
check this rule needs — the source read as correct in both states.

**The phone drawer opens on a rightward drag across the screen** — anywhere on
it, not from the edge. Closing is `SwipeableDrawer`'s own drag, which MUI ships
and this app already depended on; opening is `platform/swipe.ts`, forty lines,
and no library was added for it.

**It was an edge gesture first, and it did not work.** `SwipeableDrawer` opens
by pinning a 20px hit-testable strip to the left edge and requiring the drag to
start inside it. That passed a unit suite, passed a real browser with real touch
input, shipped, and did nothing in the hand — because on a phone the left edge
is not the page's to take:

- **Safari** navigates back on a left-edge drag, so MUI disables swipe-to-open
  on iOS by default. The gesture was not merely fighting anything there; it was
  absent, and the code said so on purpose.
- **Android 10+ gesture navigation** — the default on nearly every phone sold
  since 2019 — reserves the left inset for Back at the OS level. The system
  takes those touches before Chrome sees them, and no web page can opt out.
  `overscroll-behavior-x` suppresses Chrome's *own* overscroll navigation and
  has no bearing on the system one.

Between them that is nearly every phone. The lesson is not about drawers:
**verifying a gesture in a browser is not verifying it on a device, because the
recognisers that outrank you are not in the browser.** A device emulator gives
you the viewport and the user-agent string and none of the OS. If a gesture
lives where the platform already has one, the platform wins, and the only fix is
to stop living there.

So the edge is left to the browser, where it already belonged, and the three
rules that travel with any gesture here are:

- **A gesture is never the only way in.** Nothing on a screen announces that it
  can be dragged. The menu button is untouched and stays the discoverable door —
  which is also what keeps the nav reachable by keyboard and to a screen reader,
  neither of which has a screen to drag.
- **A gesture costs the pixels it listens on.** MUI's strip was hit-testable, so
  it swallowed every click in the first 20px of every screen and had to be
  offset clear of the menu button it sat over. Dropping it gave those back.
  Prefer a recogniser that reads touches over one that occupies a surface.
- **Yield to whoever already owns the drag.** `ownsHorizontalDrag` walks up from
  the touch and stands down for a slider, and for anything scrolled away from
  its left end — a table mid-scroll keeps its scroll; the same table at its left
  end cannot scroll that way, so the drag is free. That is the difference
  between "the menu never opens over a table" and "the menu never steals a
  scroll", and the second is the one worth having.

**Five destinations, and one table behind them.** The shell is a top bar of
Today / Quotes / Accounts / Money / Setup; a destination holding several
screens shows them as `Tabs` with an overflow, and everything else is reached
from the Evidence library or from a decision that links to it.
`platform/destinations.ts` is the single table the shell, the tab strips, the
Evidence index and the ⌘K palette all read, so a screen that moves is one edit
and cannot fall out of one surface. Role scoping sits on the tab and the
evidence card — beside the endpoint gate it mirrors — never on the five.

**Anything that goes somewhere is a link, and its destination comes from
`route.ts`.** A `<button onClick={() => navigate(…)}>` looks identical on screen
and works on a left click, so this is only visible in what the browser can no
longer do: no ctrl-click, no middle-click, no "open in a new tab", no
destination on hover, and announced to a screen reader as a button. Two screens
side by side is the ordinary way this desk is used, and a button cannot open
one.

So: `component={RouterLink}` with `to`, or `InlineLink to=` for a name inside a
sentence or a chart. `onClick` stays for the presses that do not leave the
screen — Close, reset, "Show everything". The path is `vizPath()`, `pathFor()`
or `PATH` from `route.ts`, never a string written out at the call site.

Grid rows are the exception, and only the rows: AG Grid draws them, so
`onRowClick` stays a handler. Where a row has one identifying column, make that
cell the link and leave the row click as the shortcut.

`route.ts` opens by describing what this cost — "**nothing was a link**" — and
that migration only reached the nav bar. `kit.contract.test.ts` now holds the
rule for `InlineLink`; the rest is being converted as screens are touched.

## 10. Reusable components

A pattern that appears more than once becomes a component. Composition over
duplication — the same rule as `CLAUDE.md` §2, applied to the interface.

These live in `frontend/src/platform/kit.tsx`:

| Component | What it is | What it replaced |
|---|---|---|
| `SectionHeader` | page and section headings, with an optional tip and actions | `.dp-head`, `.section-h`, hand-written `<h1>`/`<h3>` pairs |
| `MetricCard` | one figure with its label and optional movement | `.dp-count`, the stock KPI row |
| `FilterPanel` | the controls above a list | `.acct-controls`, `.stock-filters`, `.seg-controls` |
| `EmptyState` | nothing to show, and **why** | `.dp-empty`, `Panel`'s empty branch |
| `LoadingState` | shaped skeletons that reserve the height | `.skeleton`, `.viz-skeleton` divs |
| `ErrorState` | it did not load, what went wrong, how to retry | `LoadFailed`, `.state-panel` |
| `StatusChip` | any state word — sync, approval, evidence, health | `.conf`, `.cx-badge`, `.st-*` spans |
| `PriorityChip` | a decision's band | `.pri` span |
| `CurrencyValue` | money, tabular, with an optional sign | bare `money()` in JSX |
| `PercentageValue` | a ratio as a percentage | bare `pct()` in JSX |
| `VarianceIndicator` | a movement, as an arrow **and** a word | `.wf-row-value.pos/.neg`, `.story-hero-value.up/.down` |
| `HumanLog` | the trail of what a person did to a decision, and who | the inline `human_action` block in `PlatformApp` |
| `Section` | an outlined surface with its own heading | `<Paper variant="outlined" sx={{p:3}}>` + `SectionHeader`, written out 12+ times |
| `TileGrid` | a row of metric tiles that wraps at real breakpoints | six hand-written `Grid container` rows, and flex `Box`es with no minimum basis |
| `FactTable` | a label and a value, a handful of fixed rows | `<Box component="table" className="facttable">` boilerplate in five screens |
| `Meta` | the muted second line — a code, a source, a timestamp | `className="fsrc"`, and three local `Meta` copies |
| `FieldLabel` | a field's label with the optional why beside it | the `overline` + `Tip` pair, written out twice |
| `PanelMark` | a panel's own micro-heading, below the ramp's smallest rung | `variant="overline"` built by hand four times, `.facts-mark` |
| `FormDialog` | a dialog somebody fills in — full screen on a phone | `Dialog` + a `fullScreen={useMediaQuery(down("sm"))}` that only `ConnectionsPanel` had |
| `FilterChip` | one choice in a row of them, with how many rows it leaves | the quote's line-state and margin-floor chips, the decision queue's type chips |
| `FilterSelect` | the same filter where a row of chips will not fit | `CompanyFilter`'s private `CompanySelect`, and the `TextField select` it was built from twice |
| `OptionMeta` | the count, and where relevant the connector, beside an option's name | three copies of an inline `Meta` inside `CompanyFilter` |
| `IdentityStrip` | which record a document screen is about, in labelled fields, with an optional aside | the Quote Builder's header `Paper`, copied onto the ERP quote page |
| `Stat` | one figure in a summary strip, with what it leaves out | `SummaryBar`'s private copy, once a second summary needed it |

Two rows of this table used to name components that were never written —
`ChartContainer` and `AuditTimeline`. A standard that lists a component nobody
can import is worse than one that lists nothing: the next person looks for the
pattern, is told it already exists, cannot import it, and writes it by hand
anyway. A standard that cannot be trusted on its easy claims does not get read on
the hard ones. `kit.contract.test.ts` now parses this table and asserts every row
against `kit.tsx`, so adding a row before the export fails the gate.

**`FilterChip` or `FilterSelect` is a question of room, not of taste.** Chips
show every option and what each one leaves without being opened, and they cost a
line of the screen per three or four of them — right above a full-width list,
wrong in a 320px rail with a dozen options in it, which is where Today's queue
filter sits. Both carry the 44px floor, and `FilterSelect` carries the three
things a `TextField select` needs before it behaves as a filter (`displayEmpty`,
a shrunk label, and the touch floor the theme's `MuiSelect` override does not
reach). Its doc says why each one, because each was a defect first.

`PanelMark` is deliberately not a fourth `SectionHeader` level. The ramp's
levels emit real headings and belong to the document outline; a panel's mark is
a label on a surface, and promoting every one of them to an `<h4>` would put a
dozen entries into the outline that answer nothing. The gap it fills is real
though — the ramp's smallest heading is 21px, so a screen wanting an 11px
uppercase label had nowhere to go and four of them invented one.

The chart surface stays `viz/Panel.tsx`'s `Panel` + `Figure`, which is where it
belongs — a titled surface with an accessible fallback is a visualization
concern, and moving it into `kit.tsx` for symmetry would put chart code in the
file every screen imports. `ChartTip` is in `kit.tsx` because the tooltip *is*
shared. `HumanLog` is the trail component, written when the decision card needed
it.

Where a surface wraps a business entity with an identity of its own, it is a
`Card`, per §2. This used to name `RiskCard`, `InsightCard`, `ActionCard` and
`TrendCard` in the present tense; none of the four has ever existed, which read
as a set of components a newcomer should go and find. The app's one `Card` today
is the Quote Builder's narrow-screen line card (`components/LineGrid.tsx`) —
correct, because a quote line is an entity — and everything else that looks like
a card is a `Paper` surface, also correct. Name a component here once it exists.

Existing shared pieces stay and are used rather than duplicated:
`EntityName`/`EntitySource` (an imported record and its company),
`CompanyFilter` (narrowing a list to one book), `GroupFilter` (narrowing a
screen to a group somebody drew), `Tip`/`Labelled` (an explained term),
`DataGrid` (the AG Grid wrapper).

**The last two of those look alike and behave oppositely, which is the one pair
in this file worth reading twice.** `CompanyFilter` narrows rows already in the
browser and deliberately never touches a figure the server computed — the
platform pools every connected company on purpose, so a control that quietly
re-scoped an aggregate would make a different claim than the one behind it.
`GroupFilter` holds a slug, hands it to the server, and the screen refetches,
because "what does the aerospace book do" is a question whose denominator has to
move with its numerator. Both are correct; neither is a parameter on the other.
The vendors screen renders them side by side, which is the clearest place to see
the difference.

## 11. Styling

Use the theme. **Do not hardcode** colours, spacing, typography, border radius
or shadows. Reach for theme tokens and the `sx` prop.

`theme.ts` owns the palette and emits the `:root` custom properties that older
CSS reads, so a value changed there changes both. A literal in a component is a
value that will not follow.

## 12. Responsiveness

Every screen works on desktop, laptop and tablet. Avoid fixed widths unless the
content genuinely requires one (a chart measuring its own container does).

**And on a phone**, which is where this desk quotes from — a machine shop, a
customer's plant, a stockroom. Four rules, each of which was a defect first:

- **A dialog somebody fills in is `kit.FormDialog`, not `Dialog`.** It is full
  screen below `sm`; a centred sheet at 390px is a letterbox with its own
  scrollbar inside the page's. A confirmation you answer yes or no to stays a
  centred `Dialog` — a two-line "Remove QB-0005?" blown up to a whole screen
  reads as a page somebody has to find their way back from.
- **Anything sticky costs what it covers.** The quote's summary bar is one row
  at a desk and five stacked blocks at 390px — 254px of an 844px screen, sat on
  top of the rate fields it was summarising. It is `position: { xs: "static",
  sm: "sticky" }` now. Measure a sticky element at phone width before keeping
  it there.
- **Nothing lands on the primary action.** The snackbar is bottom-left at a desk
  and top on a phone, because at 390px it is the full width of the screen and
  the bottom is where every form dialog keeps its actions.
- **A tap target is not a hover target.** WCAG 2.2 §2.5.8 asks 24x24 at AA;
  `kit.TOUCH` is the AAA 44 and is what a control owning its own row gets. The
  explanation `?` was 17x13 — sized for a mouse, and on a phone the only way to
  read the text at all.

`kit.FormDialog` reads `down("sm")`, the theme raises input text to 16px below
600px (iOS Safari zooms a field under 16px and does not zoom back), and the
grid draws cards below `DataGrid.NARROW_BREAKPOINT`. Three breakpoints, each
stated once; a fourth invented at a call site is a fourth place a phone starts.

The check is a browser, not a read: drive the app at 390px and look for a page
that scrolls sideways, a box whose content is cut off, and a control under
24px. `e2e/.shots/capture.mjs --device phone` photographs the screens and
`e2e/.shots/a11y.mjs` reports the first of those three.

## 13. Accessibility

Keyboard navigation, visible focus, ARIA labels where the markup does not
already carry the meaning, sufficient contrast, and descriptive tooltips.

**A shortcut yields to whatever has focus.** `Enter` on a button is that button
being pressed. Today's shortcut listened on the window, took the key first and
ran the item's first action, so tabbing to *Refuse* and pressing Enter approved
the price. A window-level key handler ignores anything typed into, chosen from or
pressed by the key itself, and ignores `repeat` where the key answers something.

A chart carries a text summary and a table fallback. **`viz/Panel.tsx`'s
`Panel` + `Figure` is what does that**, not `ChartContainer` — this sentence
named `ChartContainer` in the present tense while §10, in this same file,
recorded it as one of two components "that were never written" and explained
at length why naming a component nobody can import is worse than naming none.
A standard that contradicts itself on an easy claim does not get read on the
hard ones, so the two halves now agree.

### A mark's value comes from `kit.ChartTip`, never from a `title`

The SVG `<title>` element and the HTML `title` attribute are both technically
tooltips and neither is a usable one: the browser owns the delay (around a
second), the styling and the placement, they never appear on focus, and **on a
phone they do not exist at all**. A reader who hovers a mark and gets nothing
concludes the chart has no detail rather than that they waited too briefly.

`ChartTip`'s own doc said this and seven charts still carried the native form,
which is the ordinary way a rule stated in one file stays true in one file.
They are converted. The ones worth naming, because they say what the cost was:

- The **waterfall** on Today and the morning read — the most-looked-at chart in
  the product, and the only way to see which customers were behind a bucket.
- The **price-against-cost** chart on a customer-item, whose dots are `r=2.5`:
  a five-pixel target carrying the only dates and figures on the chart.
- The **landscape** scatter, where a dot carries no printed value at all.
- The **book-flow** ribbons, under a caption telling the reader to hover a band
  and click to hold it, when the band had neither a value nor a click.

**The hit area is the column, not the mark.** A waterfall bucket that barely
moved draws at three pixels and a one-transaction dot at four; the mark is an
encoding and stays that size, and a transparent rect or circle over its whole
column is what a pointer and a finger actually find. `viz/CashCycle.tsx`'s
`cash-hit` is the pattern.

One mark keeps the native form on purpose: `viz/Mix.tsx`'s whitespace heatmap,
where a cell is two pixels tall on the book it is built for. A tooltip on a
two-pixel target is not an answer whatever draws it, and the grid under it is
what answers per customer. The comment at that line says so, because an
exception nobody wrote down reads as the rule being ignored.

**And a numeral printed inside a mark takes its ink from that mark.** The
journey chart's bands are one hue at six lightnesses, and white sat on all six:
on the four pale ones it measured between 2.6 and 3.0 against a 4.5 floor, so
the count the chart exists to state was the least legible thing on the page.
`tokens.ts` says which band takes which ink, next to the shades it was measured
against. The shade is a `color-mix`, not an `opacity`: opacity on the band fades
the numeral inside it too, and a translucent fill also leaves `background-color`
reading as the hue at full strength — which is the property `e2e/.shots/a11y.mjs`
measures, and the reason it could not see this until it was changed.

## 14. Code quality

Small, focused components. Presentation separated from business logic. Extract
a hook when logic is reused. Refactor a repeated pattern into a shared
component rather than copying it.

---

## Where this codebase stands

Honest, so the next person knows what they are walking into rather than
discovering it. Written after an audit, not from memory.

**Aligned:** the app shell (`AppBar` + `Drawer`), dialogs, snackbars, the grid
wrapper, the settings and connections forms, the theme itself. Every button is
MUI's — the `.btn` variant system is gone from the stylesheet, so there is
nothing left to fall back into. `Bp` is a `Paper` (the corner marks survive
behind a `marks` prop). The uncertainty panel is `ErrorState` or `Alert`
depending on which kind of not-knowing it is. Loading is `LoadingState`
everywhere; both hand-rolled shimmers are gone. Inline names inside charts are
`InlineLink`. Every figure whose colour came from a `viz.css` literal now takes
it from the theme, through `VarianceIndicator`.

**Where colour still carries meaning, and why that is correct.** These were
audited one by one rather than swept:

| Kept | Because |
|---|---|
| `.wf-fill`, `.viz-swatch`, `.journey-seg`, `.quad-*` | Chart marks. Colour is an *encoding* with a legend, which is the deliberate exception. |
| `.multiple-dir.up/.down` | The ▲/▼ glyph carries the direction; hue only reinforces it. |
| `.cadence-flag`, `.cadence-row.late` | "Overdue" is written out, and the flag has a border. |
| `.neg-figure-value` tone | A *level*, not a movement — an arrow would read as "rising". The minus sign in the value carries the sign; the tint is a second cue, and now a theme one. |

The distinction that decides it: **is the colour the only thing saying what this
means?** If a reader in greyscale loses the meaning, it is a defect. If they
lose only emphasis, it is fine.

**Not yet aligned — nothing clear-cut, three worth arguing about.** The previous
two revisions of this section each said "nothing the current audit can name", and
each was wrong within a release, so this one does not say it either. Check the
current set in a minute:

```bash
rg -n '<table' frontend/src --glob '*.tsx'
```

The list below used to enumerate every one of them and mark each correct. It
drifted, exactly as the two revisions before it did: it said `facttable` appeared
three times when there were five, and it never mentioned `ci-table`
(`CommercialScreens`) or the two `class="grid"` accessible twins in
`viz/BookFlow` and `viz/Mix`. So this is now a **rule you can apply to a table
you are looking at**, plus the short list of cases still worth an argument. A
rule cannot go stale between releases; a census of eighteen tables always will.

**Correct by construction — do not convert these:**

- a **fact panel**: a label and a value, a fixed handful of rows (`facttable`)
- the **accessible twin under a chart**: same data, table form, for a screen
  reader (`viz-table`, and the `class="grid"` twins in `viz/BookFlow` and
  `viz/Mix`) — §13 requires it
- a **fixed matrix**: an n×n whose n is a property of the business's own
  structure, not of its size (`mig-grid`, the `viz/Mix` matrix)
- a **fixed shape belonging to the screen**: the OAuth scopes on one connection
  (`cx-scopes`), a few reference rows in a drawer (`qi-refs`)

**Convert these:** anything whose row count is set by the size of the business —
customers, items, invoices, quote lines, users, signals. That is §3, and it is
the only test that matters.

| Still arguable | What it holds | Why it is open |
|---|---|---|
| `dp-table` (`DataScreen`) | a capped *sample* of skipped records | Bounded by the sample, not by the book — so it never grows, but it is a list of records. |
| `id-table` (`IdentityScreen`) | the records behind one identity | A handful per identity today. Grows with connectors, not with the book. |
| `ci-table` (`CommercialScreens`) | volume against margin, a few periods | Fixed period count, so probably a fact panel in table clothing. |

Two tables have been converted since this table was written, and both were the
same defect at different sizes. The Quote Builder's line grid was the worse one:
its row count is the size of the RFQ, so a forty-line tender was forty rows with
no sort, no way to bring the thin-margin lines together, and a rate field that
saved on blur. `AdminScreens`' people-and-roles table followed — smaller, but
the row count is the size of the team, and "who can see cost?" and "who has
never signed in?" are both sort questions.

The observability screen's three followed, and they are the case the
"still arguable" rows above describe: a capped sample rather than an unbounded
list — ten failed runs, five sync issues, twenty organizations. The cap is what
decided it the other way. Each is a *server-side truncation* of a set whose size
is the business's, so the row count is the business's and the screen was
silently showing a tenth of it as though it were all of it. The panels now say
which of the two they are showing, which is the honesty a grid does not supply
on its own.

Both original conversions are `DataGrid` now, which is also how `DataGridProps`
grew the things a list of *records* needs rather than a list of numbers: `getRowId`, a row class,
controlled selection, and an editable cell. That growth is the point — the
second grid needing selection got it for free, and neither had to open
`AgGridReact` beside the wrapper.

The lesson is in how to check, not what was missed. Twice the miss has been in
the Quote Builder — first `.toast`, a fixed-position div on a 2.4s timer that
this document forbids in as many words (`notistack` now), then this table —
because it arrived before the standard and every audit swept for *known* legacy
class names, which by construction cannot find the one nobody wrote down. Grep
the standard's categories — feedback, loading, status, surfaces, **tables** —
against what the screens actually render, and write down what you found rather
than that you found nothing.

The digest in `CLAUDE.md` is the other half of this. It is what people read
before writing a screen, and the reason a hand-written quote table survived
three UI passes is that the digest listed six rules and tables was not among
them. When a rule earns a place in this document, put a clause in that
paragraph too.

The rule stands regardless: **new UI follows this document, and any screen being
changed for another reason moves toward it.**
