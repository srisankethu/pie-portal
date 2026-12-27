# User flow paths

Every path a person — or a machine — can walk through this application, traced
from the code: the frontend route table (`frontend/src/platform/route.ts`,
`PlatformApp.tsx`), the mounted backend routers (`backend/app/main.py`), and the
role guards (`backend/app/authz.py`). Each flow lists its **trigger**, the
**steps** actually taken (screen → action → API call), every **branch** the code
can take (role gates, empty states, refusals, errors), and every way the flow
can **end**.

Conventions used throughout:

- Routes are hash paths (`#/decisions`) — the SPA uses hash routing so the API
  and bundle can be served by one FastAPI app. The Quote Builder lives at
  `#/quotes`.
- Roles are the backend's names: **SALESPERSON**, **SALES_MANAGER**, **OWNER**
  (`authz.py`). The frontend mirror (`platform/ability.ts`) only decides what is
  *offered*; the server is always the authority, and cost/margin are **absent
  from a salesperson's responses**, never hidden client-side.
- `require_manager_or_owner` and `require_owner` name the two server dependency
  guards. "any signed-in" means `current_principal` alone.
- Terminal states include abandonment and refusal — an error message held on
  screen is an ending, not a footnote.

Related reading: `docs/architecture.md` (why the pipeline is shaped this way),
`docs/reviews/role-review-*.md` (what each role experienced end to end),
`docs/resolution-api.md` (the public API contract in depth).

---

## 1. Actors

| Actor | Who they are | What the app offers them |
|---|---|---|
| **Visitor** | Anyone signed out | Landing page, sign-in, self-serve sign-up (when enabled), read-only demo (when configured) |
| **SALESPERSON** | Runs the quoting desk | Quote Builder, decisions queue (own accounts), customers, the cost-free insight screens, own approvals, own settings. No cost, margin, supplier spend, policy, or trust surface — omitted server-side |
| **SALES_MANAGER** | Runs the desk and the team | Everything above plus economics: morning read, weather/opportunities/landscape/GMROI/suppliers, commercial drill-downs, sync controls, approval deciding (thin price), policy read, identity read, attribution ledger |
| **OWNER** | Owns the business relationship with the platform | Everything, plus: user/role management, policy editing, AI provider keys, identity decisions, connections management, trust surface (disclosure, access log, export, erasure), 30-day evaluation, below-cost approvals |
| **api-client** | An ERP/CPQ or script holding an API key or owner token | Public resolution API, enquiries API, outcomes API, trust audit chain, credential sharing |
| **operator** | Whoever runs the deployment | Bootstrap, `sync_all`, queue worker, entitlements CLI, master-health CLI, health states |
| **system** | The platform itself | Scheduled sync, analysis phases, attribution detection, queue broker |

Plan gating is separate from role gating: the decisions/insight surfaces sit
behind the `intelligence` feature (trial or paid), enforced server-side at
router inclusion. The Quote Builder stays free forever. Attribution is the
deliberate exception — a lapsed org reads its ledger frozen at trial end.

---

## 2. Screen map

Every route the SPA answers, with the roles it is offered to. "mgmt" =
SALES_MANAGER + OWNER.

| Route | Screen | Offered to | Question it answers |
|---|---|---|---|
| *(signed out)* | Landing → SignIn / SignUp cards | visitor | The front door |
| *(gate)* | ForcedPasswordChange | any with an issued password | Change it before anything else |
| `#/` | **Today**: SetupChecklist + the triage console — approvals, decisions and three outcome questions as one ranked queue, worked in place | all (items role-scoped) | What needs me, and what do I do about it |
| `#/morning-read` | Daily (mgmt) + Storyboard + Waterfall — what this used to sit above | all | What moved in the book, and why |
| `#/evidence` | Evidence library: every analysis view, indexed by its question | all (cards role-scoped) | Where do I look for the pattern behind a decision |
| `#/decisions` | Decision queue (list) | all (scoped) | Everything raised, open and closed |
| `#/decision/:id` | Decision detail + trace + action modal | all (visibility-checked) | One decision: act on it, trace it to the ERP record |
| `#/customers` | Account directory + journey + migration | all (scoped) | Pick an account |
| `#/account/:id` | One account: timeline, commercial (mgmt), open decisions | all | How this relationship is doing |
| `#/account/:id/item/:itemId` | Customer × item drill-down | mgmt (server 403s SALES) | One relationship's economics |
| `#/accounts` | redirect → `#/customers` | all | Saved-link redirect |
| `#/quotes` | **Quotes** (the workspace) | all | Every draft in the organization; start one, send a ready one |
| `#/quotes/:id` | **Quote Builder** | all | Build, price, and send one quote |
| `#/weather` | Commercial weather | mgmt | Which parts of the business need attention |
| `#/opportunities` | Opportunity radar | mgmt | Where money is on the table |
| `#/lost-revenue` | Lost revenue by cause | mgmt | What stopped, and why |
| `#/journey` | Customer journey + migration | all | Is the base growing or churning |
| `#/simulate` | Impact simulator | mgmt | What a price change would be worth |
| `#/landscape` | Margin/product quadrants | mgmt | What is large and below the floor |
| `#/composition` | Mix shift | all | Has the mix moved, towards whom |
| `#/cadence` | Buying rhythm | all | Who missed their own cycle |
| `#/payments` | Cash: projection, settlement, owner books, credit | all (inner panels gated) | How customers actually pay |
| `#/payables` | How we pay + vendor terms | mgmt | How long we take, what we agreed |
| `#/order-to-cash` | Cycle by stage | all (no money) | Where cycle time goes |
| `#/cash-cycle` | Cash conversion per entity | mgmt | How long a rupee is tied up |
| `#/statutory` | MSME watchlist, capture backlog, 194Q | mgmt | Deadlines the tax code sets |
| `#/stock` | The shelf (`?item=` focus) | all (cost columns mgmt) | What stock costs to keep |
| `#/gmroi` | Return on stock | mgmt | What each line returns |
| `#/supply` | Vendors + open POs | mgmt | Who the book depends on |
| `#/bonds` | Relationship bonds + playback | all (supplier half mgmt) | Who is close, who is drifting |
| `#/mix` | Product mix grid | all | Which lines each customer takes |
| `#/dependency` | Both-ends dependency | all (supplier side mgmt) | What the book leans on |
| `#/targets` | Supplier target wall | mgmt | Where each principal's number stands |
| `#/item-lines` | Item-line placement queue | mgmt | Place items into lines |
| `#/quote-outcomes` | Won & lost (+ pricing panel mgmt) | all (scoped) | Win/loss rates and reasons |
| `#/unanswered-quotes` | Unanswered quotes worklist | all (scoped) | Quotes with no recorded outcome |
| `#/what-pie-changed` | Attribution: value ledger (+ owner report) | mgmt (owner panels inside) | What the platform changed |
| `#/what-your-books-hold` | Retrospective look-back | mgmt | What the books already held |
| `#/data` | Data & connection | all (controls gated) | Real books or sample data; sync |
| `#/approvals` | Approval queue | all (role-projected) | Who signs off a thin price |
| `#/identity` | Cross-connector identities | mgmt (writes owner) | Which records are the same thing |
| `#/trust` | Your data | OWNER | Disclosure, access, export, erasure |
| `#/settings` | Settings | all (sections gate progressively) | Account, people, policy, AI |
| `#/states` | Reference: unknown-states | all | How the product behaves when it does not know |
| `*` | redirect → `#/` | all | Unknown paths land home |

Navigation is **five destinations — Today / Quotes / Accounts / Money / Setup**
— along the top, every item a real link (ctrl/middle-click work), with a count
badge only on Today. It was thirty-four items in four groups named after the
data (Decide / Understand / The book / Setup). No route was removed:
`platform/destinations.ts` is the map from each screen to the door it is now
behind — the analysis screens are the Evidence library, the book screens are
Money tabs, the setup screens are Setup tabs with an overflow, and
`#/decisions`, `#/approvals` and `#/unanswered-quotes` are still themselves for
anybody who wants the whole pile rather than this morning's head of it.

**Accounts is both sides of the book, in four tabs**: Customers (`#/customers`),
Vendors (`#/supply`, mgmt), Relationships (`#/bonds`) and Dependencies
(`#/dependency`). It held Customers alone while the vendor side and the two
views that read both sides at once were reachable only through the Evidence
library — a destination named after the counterparties that knew about the half
that buys. Those three cards are still in the library, because a tab is where
you go knowing you want the vendor side and a card is where you land holding
the question. `#/account/:id` and the item drill-down below it carry no tab
strip: the page is the account, and it has its own heading and its own way back
to the directory.

`vizPath()` in `route.ts` is the single table that turns server-named
destinations (storyboard beats, weather drills, daily tiles) into these routes;
unknown names land on home. ⌘K opens an intent palette over the same tables —
verbs first, then everywhere this reader may go.
---

## 3. Entry, session and account lifecycle

The session model behind every flow here: the credential is an httpOnly
`pie_session` cookie (an HMAC token naming user + org + a `UserSession` row);
localStorage holds only a profile cache with the token always blanked. Every
cookie-authenticated write must carry the `X-PIE-App` header (CSRF). Role is
re-resolved from the ACTIVE membership on **every** request, so a membership
ended mid-session kills the session. Sessions die at 12 h idle / 30 d absolute,
on revocation, and when minted before a password change. Sign-up, login and
demo all return one identical envelope, so the client has exactly one way to
become signed in.

### 3.1 Visitor on the landing page

**Trigger.** Any URL opened with no session (and no pending notice).
**Path.**
1. Landing page renders (hero, proof, plans). On mount the app asks whether
   the two optional doors exist — `GET /api/v1/signup`, `GET /api/v1/demo`;
   any failure reads as "not offered".
2. CTAs: *Sign in* → sign-in card. *Get started free* → sign-up card when
   offered, else falls back to sign-in. The free panel's trial button opens
   sign-up with that plan preselected; each paid panel jumps to the enquiry
   form at the end of the section with that plan chosen (`POST
   /api/v1/contact`, public, records an ask and grants nothing). *See it on
   sample data* → demo (only when configured).

**Branches.** Self-serve sign-up off (the default) → every "get started" CTA
opens sign-in and the sign-in card drops its "Create your organization" link ·
no demo configured → the demo CTA is absent · a deep link (e.g. a shared
`#/account/x`) is captured and restored after sign-in.
**Ends.** Sign-in card · sign-up card · demo session · leaves.

### 3.2 Sign-up → owner of a fresh trial org

**Trigger.** Sign-up card (only reachable when `GET /signup` said enabled).
**Path.**
1. Company, currency, time zone, name, work email, password (≥10 chars);
   optional plan radio built from the server's ladder — the copy states every
   choice creates the same free account with a full trial. The currency is
   permanent. The time zone is this machine's until changed, and an owner can
   move it later (§9.2).
2. `POST /api/v1/signup` → creates Organization + OWNER user + membership,
   starts the 30-day Commercial Intelligence trial, records `requested_plan`
   (granted by nothing — an operator decides via CLI), opens a session, sets
   the cookie, returns the login envelope (201).
3. Client signs in, lands on `#/` where the **setup checklist** waits
   (connect Zoho → pull history → set margin floors → add team).

**Branches.** Sign-up off → 404 ("not a door") · >5 sign-ups/hr per address →
429 · email exists anywhere on the platform → 400 "sign in instead" · weak
password / blank fields / unknown plan or time zone → 400 with the specific
sentence · a
plan above the landing tier is recorded, never charged.
**Ends.** Signed in as OWNER on `#/` with the checklist · refused on the form ·
backs out to landing.

### 3.3 Sign in

**Trigger.** Sign-in card (from landing, from sign-up's footer link, or forced
here by session expiry with a notice).
**Path.**
1. Email + password → `POST /api/v1/auth/login`.
2. Server spends exactly one PBKDF2 verification whatever the input
   (anti-enumeration timing), resolves the landing workspace (home org, else
   oldest membership), opens a session, audits `LOGIN_SUCCEEDED`, sets the
   cookie. The envelope carries role, currency, timezone,
   `must_change_password`, `is_demo`, and the full organizations list.
3. Client navigates to the captured deep link if one exists, else home, with
   `replace` — Back never returns to the card.

**Branches.** 5+ consecutive failures on a real account → 429 with exponential
backoff, never more than 15 minutes, which an owner's password reset ends
(checked before the password) · unknown email / wrong password /
inactive account / **no active membership anywhere** → one uniform 401
"Incorrect email or password" · home membership ended but another exists →
lands in the oldest remaining workspace · `must_change_password` →
ForcedPasswordChange replaces the shell (§3.8) · stale hash → silently
rehashed at the current work factor.
**Ends.** Signed-in shell · forced password change · 401/429 held on the card ·
backs out.

### 3.4 Demo entry (read-only)

**Trigger.** Landing "See it on sample data" (rendered only when configured).
**Path.** One click, no form — `POST /api/v1/demo` opens an ordinary session
with `is_demo: true`. Every screen carries a permanent banner ("Nothing you do
is saved — the server refuses writes on this session"), and `current_principal`
refuses **every** non-GET request by method (403), including read-only POSTs
like the simulator — an accepted cost.
**Branches.** Unconfigured → 404, the client swallows it (button silently does
nothing) · >5 entries/hr per address → 429 · any write inside → 403 naming the
demo.
**Ends.** Read-only session · silent no-op · signs out to landing.

### 3.5 Session restore on page load

**Trigger.** Page load with a stored profile.
**Path.** The cached profile is schema-validated and the shell draws
immediately; one `GET /api/v1/auth/me` then confirms it against the cookie, so
a role change or revocation is noticed on load rather than at the first
failing request.
**Branches.** Cache missing/invalid → landing · `/auth/me` 401 → auth-loss flow
(§3.6); other failures are swallowed so being offline does not eject a working
shell · `must_change_password` → the gate.
**Ends.** Live shell · sign-in with expiry notice · landing.

### 3.6 Auth loss mid-session (any 401, anywhere)

**Trigger.** Any API request answers 401 (idle/absolute expiry, revocation,
password changed, membership ended).
**Path.** One transport-level handler fires before the error reaches any
screen: the current path is captured, the local session forgotten (deliberately
*without* posting logout — its own 401 would loop), and the sign-in card
renders with "Your session expired." Signing back in returns to the captured
path. Other tabs learn via the `storage` event and show "You signed out in
another tab."
**Ends.** Back where they were, re-authenticated · abandons at the card.

### 3.7 Cross-tab session sync

**Trigger.** `storage` event on the session key in a tab that did not write it.
**Path.** Cleared → forget + "You signed out in another tab." notice on the
sign-in card. Different user → adopt the new session and drop everything the
screens had read (signing out drops it too); the tab re-renders as the new
account (a "Signed in as {name} in another tab." notice
is recorded but has no renderer inside the signed-in shell, so nothing is
shown). Same user → no-op.
**Ends.** Tab signed out · tab re-rendered as the new account · no change.

### 3.8 Forced password change (issued passwords)

**Trigger.** Session has `must_change_password` (owner-created account, owner
reset, or seeded).
**Path.** A full-screen gate replaces the app; the server enforces it too —
every path 403s except the password change itself, logout(s), and `/auth/me`.
Current + new password → `POST /api/v1/admin/me/password` → flag cleared, all
sessions revoked, a fresh session returned so the change does not sign its own
user out → home.
**Branches.** Wrong current password → 403 · weak new password → 400 · "Sign
out" is the only other exit.
**Ends.** Fresh session on home · signed out · stuck on the gate with an error.

### 3.9 Account menu: sign out

**Trigger.** Avatar → "Sign out" (menu also shows name, workspace · role).
**Path.** Fire-and-forget `POST /api/v1/auth/logout` (revokes the server
session, audits, clears the cookie), then the local session is dropped and the
landing page renders — the local half happens even offline.
**Ends.** Landing, session revoked · landing, local-only (server unreachable).

### 3.10 Workspace switch (multi-org membership)

**Trigger.** Account menu "Switch workspace" — rendered only when the session's
organizations list holds more than one.
**Path.** `POST /api/v1/organizations/{id}/switch` → server verifies an ACTIVE
membership *inside the target tenant* (grants nothing), opens a **new** session
(the old one survives — a second tab keeps working), returns token + org +
role. The client replaces the whole envelope, clears every cached query of the
workspace being left, and lands home.
**Branches.** No membership or nonexistent org → one indistinguishable 404
("Organization not found"); the client swallows the refusal and stays exactly
where it is — the failure message lands in state that only the signed-out
sign-in card renders, so nothing visible appears · membership ended after the
switch → the next request 401s into §3.6.
**Ends.** Shell rebuilt around the new workspace · refused, unchanged.

### 3.11 Own account: password and sessions (`#/settings`, every role)

**Path.**
1. "Your account": change password (`POST /api/v1/admin/me/password`) — on
   success the returned fresh token is adopted so the user stays signed in.
2. "Where you are signed in" (`GET /api/v1/auth/sessions`): device, last used,
   "this device" chip. Per-row "Sign out" revokes one remote session
   (`DELETE /api/v1/auth/sessions/{id}`); "Sign out everywhere"
   (`POST /api/v1/auth/logout-all`) ends every session including this one and
   drops to the landing page.

**Branches.** Wrong current / weak new password → inline 403/400 · foreign
session id → uniform 404 · only one device → a one-row list marked "this
device" (the current session never gets a per-row "Sign out").
**Ends.** Password changed, still signed in · one device out · out everywhere.

### 3.12 Trial lifecycle and plan requests

**Trigger.** `TrialNotice` mounts on every screen for SALES_MANAGER and OWNER —
deliberately never for a salesperson (a worry with no lever attached).
**Path.** Reads `GET /api/v1/entitlements`. Silent until ≤10 days remain; info
until ≤3; then warning. After expiry the notice stays: the locked features are
named from the server's lists, and "quoting, margin floors and approvals carry
on — nothing was deleted." The owner-only button records a
`PlanChangeRequest` (`POST /api/v1/entitlements`) which **grants nothing** — the
scheduled `python -m app.contact alert` tells an operator, who decides via `python -m app.entitlements`; the button is then replaced
by "You asked to move to {plan} on {date}." Expiry is enforced server-side:
the decisions/insight surfaces 403 with a plan-shaped message; the quote desk
keeps working.
**Branches.** Manager sees the notice without the button · already licensed or
a request already open → 409 inline · unknown plan → 400 listing tiers ·
entitlements fetch fails → the banner is silently absent · a second org
connecting already-trialled books ends the trial early with a stated reason
(books on a customer's own server are known by that server's address as well as
the company code, since every Sage X3 calls its folder PROD) · a paid
subscription → no notice, however long ago the trial ended.
**Ends.** Absent · counting down · locked with a pending ask · request recorded.

### 3.13 First-run setup checklist (`#/` home)

**Trigger.** Home mounts `SetupChecklist` for every role, any plan.
**Path.** `GET /api/v1/onboarding` derives four steps from real rows on every
request — nothing is persisted and there is no dismiss: **connect** (required;
detail carries connection health), **pull history** (required; done only when a
finished pull actually read rows — a 0-row "success" is not a pass; a running
pull shows phase and windows read), **margin floors** (recommended; defaults
never count), **team** (recommended). Owners get an "Open" button per step
(→ `#/data` or `#/settings`).
**Branches.** Non-owner sees the panel with an explanation and no buttons ·
both required steps done → the panel removes itself even while recommended
steps stay open · fetch failure → silently absent.
**Ends.** Gone (setup complete) · guiding the owner · read-only explanation.
---

## 4. Data: connections, sync, ingestion (`#/data`)

The multi-entity model, stated once: the legal entities (SLS / 4U / UPS) are
**connections on one organization** — their rows pool into one analysis, and
the screen says so ("to keep legal entities apart, give each its own
organization"). One Zoho credential usually reaches all three companies, so a
token rotation from any card rotates the shared grant and the response names
the other companies it changed.

### 4.1 Reading the Data screen (any role)

**Trigger.** `#/data` — the nav item is unconditional; the screen answers "is
this the company's real books, or sample data?" in words.
**Path.** `GET /api/v1/data/status` renders the connection headline
(SAMPLE_DATA / NOT_CONFIGURED / ERROR / UNREACHABLE / WRONG_ORG with the
visible orgs / CONNECTED), auto-sync cadence, the last run's stage-by-stage
counters (each zero carries a tooltip naming the Zoho scope it usually means),
per-company coverage, and the read-model totals the analysis runs on.
**Branches.** SALESPERSON: the connections list 403s into an inline error, sync
controls are replaced by "Syncing is a manager or owner action", and money
fields in skip data are omitted server-side (a skipped bill line's value is a
purchase total) · no connections + owner → "Add one below"; non-owner → "Ask an
owner" · status fetch fails → error state (managers can re-fetch via the
"Refresh status" button; the error itself carries no retry control, so a
salesperson has only a reload).
**Ends.** Informed reader · degraded read-only view · error state.

### 4.2 Connect Zoho via OAuth (owner)

**Path.**
1. Add a company → Zoho tab → "Sign in with Zoho" (offered only when the
   deployment has a Zoho app registered). Pick the data centre (in/com/eu/
   com.au/jp — "a grant is not portable between them").
2. `GET /api/v1/connections/zoho/authorize?dc=…` records a single-use hashed
   state (10-min TTL) and returns the authorization URL; full-page redirect
   (deliberately not a popup).
3. User consents at Zoho; Zoho redirects to the **public** callback
   (`GET /api/v1/connections/zoho/callback`), which consumes the state exactly
   once, exchanges the code, stores/rotates the encrypted credential, mints a
   one-time handoff, and 303-redirects to `/#/data?oauth=ok&handoff=…` —
   failures also redirect (`oauth=error&reason=…`), never a JSON page.
4. Back on `#/data` the query is stripped from the URL immediately (a reload
   must not re-spend the handoff) and claimed —
   `GET /api/v1/connections/zoho/pending/{handoff}` (owner of the state's org
   only) → the flow rejoins the reuse path: list the companies the grant
   reaches, pick one, `POST /api/v1/connections`.
5. The server checks the new connection immediately (ping + per-scope probe)
   and the card appears with its health chip.

**Branches.** Unknown DC → 400 · no app registered → 503 (API-only; the tab is
not shown) · any callback failure (error, replayed state, no refresh token) →
one indistinguishable error redirect · handoff invalid/expired/foreign → 403 ·
plan gate on a second company → 403 inline.
**Ends.** Connected and checked · error reason on the add panel · abandoned at
Zoho's consent screen.

### 4.3 Connect Zoho manually (Self Client)

**Path.** Data centre + client id + secret + the grant itself + Zoho org id +
human label; the Access panel lists every scope with what it buys and two
copyable scope strings (full and minimum). The grant is a **grant code** by
default — what the console's Generate Code tab hands you — and the server
exchanges it for a refresh token before anything is stored; a refresh token
somebody exchanged themselves is the other option on the same control. The two
are indistinguishable by sight, so the form asks rather than sniffing, which is
what stops a code entered as a token from failing its first check with
`invalid_code` on a credential a minute old. A stored refresh token is a
password field, "never shown again"; a grant code is not masked — it dies in
minutes, and hiding it only costs the glance that catches a short paste.
`POST /api/v1/connections` creates, reuses or rotates the credential, connects,
checks; the card appears. Three outcomes on the credential, keyed on the app
rather than the secret: identical secrets **attach** to the row on file; a
different secret for a client id and data centre this organization already owns
a grant for **rotates** that row (Zoho re-issues a refresh token every time a
Self Client grant is generated, so this is what reconnecting looks like);
anything else **creates** one. A grant shared *by another organization* is
never rotated from here — sharing grants use, not the right to change the key.
**Branches.** Missing client pair → 400 naming it · neither grant or both →
400 · refused grant code → 400 naming the code, with no credential written ·
unsafe base URL → 400 (SSRF
guard) · plan refuses a second company → 403 · once one credential exists the
form auto-switches to "use a sign-in already on file" · base-currency mismatch
warns but does not flip the check to failed (its documents are refused at sync
time instead).
**Ends.** Card ok · card added but check failed with the named cause · refused.

### 4.4 Connect a second company through an existing grant

**Path.** Pick the credential → "Show the companies this reaches"
(`GET /api/v1/data/credentials/{id}/organizations`, live from Zoho;
already-connected ones disabled) → pick → `POST /api/v1/connections` with no
secret re-entered.
The picker offers only the sign-ins for the system being added, and the
sign-ins this organization owns that reach no company are listed below it with
a **Remove** each (`DELETE /api/v1/data/credentials/{id}`, confirm dialog).
Removing a company deliberately leaves its sign-in on file — so reconnecting
does not mean re-entering a secret — and this is the way out of that retention
rather than a reversal of it. The rows it synced stay too, and the same company
connected again carries on with them rather than importing a second copy.
**Branches.** Zoho rejects the credential → 502 inline · grant sees no
companies → stated · remove a sign-in something still connects through → 409
naming the count · remove one another organization owns → 403 · cancel on
remove → nothing.
**Ends.** Second company connected sharing the grant · sign-in removed · refused
· abandoned.

### 4.5 Connect a US-market ERP (registry connector)

**Path.** The catalog (`GET /api/v1/connections/catalog`) offers the registered
connectors — NetSuite, Dynamics 365 Business Central, Acumatica, Epicor
Prophet 21, Sage X3, Sage 100 — and the form renders entirely from each spec's
field lists, nothing hardcoded per system. Dynamics 365 alone offers discovery
(`POST /api/v1/connections/erp/discover` lists the companies a candidate
credential can see before anything is stored). `POST /api/v1/connections/erp`
validates values against the spec, applies the same plan gate, and checks
(ping only — ERP permission gaps surface later as `SCOPE_NOT_GRANTED` skips at
sync time).
**Branches.** Discover on a non-discovering connector → 400 · unsafe URL → 400
· ERP errors → 502 · unknown connector → 404 · catalog fetch fails → the panel
degrades to a Zoho-only form.
**Ends.** Connected and reachable · added but check failed (fix via rotate) ·
refused.

### 4.6 Manage a connection card (owner)

**Path.** Per card: **Check** (`POST …/check` — live ping + scope probe; lists
only the scope gaps, each labelled required/optional/untested), **Rename**,
**Pause/Resume** (stops the company feeding analysis and being pulled; synced
rows and history stay), **Remove** (confirm dialog; credentials dropped,
already-synced rows deliberately stay and keep feeding totals).
**Branches.** Fixture deployment → check records "nothing was contacted" ·
ping ok but probe threw → reported as *untested grant*, not a failed connection
· authenticated but the org id is not visible to that login → named check
failure · cancel on remove → nothing.
**Ends.** Checked · renamed · paused/resumed · removed with data kept · 404 for
a foreign connection.

### 4.7 Credential rotation (expiry / revocation)

**Trigger.** A revoked refresh token surfaces as "Check failed" or a FAILED run
naming an auth error; the owner opens "Replace the token" (closed by default).
**Path.** Paste a fresh **grant code** — what the API console hands you — or a
refresh token, for the *same* client; the field asks which, because the two are
indistinguishable by sight and a code entered as a token fails with
`invalid_code` describing a revoked one. A grant code is exchanged server-side
against the stored client pair, and nothing is written if Zoho refuses it. An
escape hatch opens client id+secret too — Zoho reports a foreign-app credential
as `invalid_client_secret`, which misleads people toward the data centre — and
a code supplied with a new pair is exchanged against *that* pair. The
warning is stated before the click: rotation changes the sign-in for **every**
company on the grant. `POST /api/v1/connections/{id}/rotate` rotates, re-checks
immediately, and names every other company that changed underneath. Non-Zoho
connectors rotate via `…/rotate-erp` with the connector's full field list —
"a half-replaced credential is how a working connection gets broken."
**Branches.** Wrong endpoint for the connector type → 400 pointing at the right
one · no stored grant → 409 · neither credential, or both → 400 · half a client
pair → 400 (the missing half is never filled in from the stored row — a client
has a separate secret per data centre) · refused grant code → 400 naming the
code, with the stored token left working · foreign credential → 403 ·
half-filled client pair → the button stays disabled.
**Ends.** Rotated + re-check ok · rotated but re-check failed (named) · refused.

### 4.8 Run a sync and watch it (manager/owner)

**Path.**
1. Per-company ("Pull from this company", with a since-date whose coverage note
   says *before the click* whether it is a cheap incremental or a priced
   backfill, plus a "re-read documents already held" checkbox) or org-wide
   ("Sync every company"). `POST /api/v1/data/sync` → 202 with `(run, started)`
   — `started=false` means an overlapping job was handed back, never an error.
2. The screen renders from persisted state, polling `GET /api/v1/data/sync`
   every 2.5 s while active: phase, ticking elapsed, and a months-read progress
   bar with an explicit caveat that it measures calendar coverage, not time
   remaining.
3. Server phases (committed at every boundary so the poller sees movement):
   connect → per-company catalogue read (once per day per connection) →
   reference pass → per monthly window "Read {Mon YYYY}" → supply pass
   (payments, POs, stock) → org-wide analysis: signals → customer×item metrics
   → business state → decisions → attribution. The first four analysis phases
   are SAVEPOINT-isolated — a failure costs that phase only and lands on the
   unresolved list as `ANALYSIS_PHASE_FAILED`; attribution is best-effort too,
   but its failure is recorded in the run's notes rather than on the
   unresolved list.
4. Managers also get the **run log** ("What this sync did", live-followed via
   cursor, problems-only filter, downloadable `log.txt`).
5. On finish the card shows the outcome and the stage counters; if rows could
   not be resolved, a worklist grouped by *what is missing* (ranked by lines
   held up, with "what to do") renders above the skipped-rows panel.

**Branches.** Schema behind → 503 naming the columns and the alembic fix,
before any insert · double-start → the existing job handed back (in-process
lock + partial unique indexes; a second click is absorbed) · process dies →
the next status read reaps the run to FAILED after a 10-min cold heartbeat,
with "anything written was kept; running it again carries on" · one company of
several refused → the others are still read; the run ends PARTIAL naming it, and
its `notes.companies` says how each company's own pull ended · exception
after rows were written → **PARTIAL**, resumable, amber; FAILED only when
nothing was written; both offer "Try again", which re-lists back to the last run
that finished and so reads what this one did not · optional scope refused → not
fatal: a `SCOPE_NOT_GRANTED` skip naming scope, endpoint and fix · an unusable
row (missing item, foreign currency) → a `SyncSkip` with a reason code, never
silently dropped · fixture source → "Finished cleanly — sample source, not
your books."
**Ends.** OK · OK-against-sample · PARTIAL (resumable) · FAILED (retry offered)
· reaped-stale FAILED · absorbed into the running job.

### 4.9 Skipped rows: drill in and export

**Trigger.** Last run has `skipped_count > 0`.
**Path.** Managers fetch the full list (`GET /api/v1/data/sync-runs/{id}/skipped`
— document, party, item, reason code + detail, qty, line value) into a
filterable grid whose header states coverage plainly ("all 1,304" vs "20 of
1,304" must never look the same); "Export to CSV" downloads the server-built
file (whole list, BOM for Excel, incompleteness note written into the file).
**Branches.** Non-manager → only the 20-row sample, no export, money reads "—"
· full fetch fails → falls back to the sample *with a visible error* · a run
predating the skip table → "recorded a count but not the rows; re-sync" ·
foreign run id → uniform 404.
**Ends.** CSV downloaded · sample-only view · 404.

### 4.10 Automatic sync

**Configure (manager/owner).** The "Automatic sync" select on `#/data`: off /
every 1–24 h → `PUT /api/v1/data/auto-sync` (0–168 accepted); helper shows the
next run time and coverage. On a fixture deployment the control is replaced by
an explanation. Out-of-range → 400.

**Scheduled run (system).** A 60-second ticker in every API process; only the
holder of the `sync-scheduler` database lease acts. Due orgs are queued through
the **exact same path a click uses** — same double-start guard, same run row,
same screens watching it. An org is due when the company it pulled longest ago
is, so refreshing one company by hand does not put off the rest. `since` is always the earliest window the org ever
covered (Zoho filters by document date; a bill dated the 3rd but entered the
11th would fall outside a narrower window) — cheap because the resume cursor
skips unchanged documents. Dispatch is a daemon thread, or a durable queue
message when `SYNC_DISPATCH=queue`.
**Ends.** Sync queued (visible on `#/data` like any manual run) · nothing due ·
tick skipped (not the lease holder / fixture).

### 4.11 Nightly full-estate pull (operator): `python -m app.sync_all`

**Path.** Finds every org with an enabled connection; per org, fans out one
pull per connection in parallel (pulls are independent; Zoho meters per
company), joins them, then runs the org-wide analysis **once** on the union —
per-connection analysis would analyse an incomplete book. Flags:
`--organization` (repeatable), `--since`, `--reconcile` (lists the whole book
to notice deletions/voids — weekly), `--full` (re-fetch everything — hours),
`--json`.
**Ends.** Exit 0 all clean · exit 1 any failure/PARTIAL (a rate-limited night
must not look clean) · exit 2 nothing to sync.

### 4.12 Queue worker (operator): `python -m app.worker`

**Path.** A dedicated container drains the durable queue (`sync.run`,
`commercial.recompute` topics) so hour-long pulls do not run inside a process
answering requests. Claims are conditional updates (two workers cannot run one
message); heartbeats while running; exponential backoff to DEAD_LETTER; a
dead worker's claim is reaped back to PENDING. Visibility for a manager asking
"why has nothing synced": `GET /api/v1/internal/queue` (mode, lease holder,
worker liveness, depth, dead letters); an owner can requeue a dead letter
(`POST /api/v1/internal/queue/{id}/retry`; 409 while the message is still
PENDING or CLAIMED — only a terminal message can be requeued).
**Ends.** Draining · refuses to start loudly (exit 2) when config declines it ·
stops clean on SIGTERM.

### 4.13 Master-health CLI (operator/analyst)

`python -m app.master_health ITEMS.csv --profile zoho` — deliberately not a
screen, not an upload endpoint, not a connector: a pure function of (export
bytes, column profile, catalogue) so it can run on a prospect's item-master
export before any OAuth exists. Reports how much of the master the product
intelligence can reach, value-weighted at **selling** price (the profile has no
cost column, so a cost cannot appear even by accident). `--list-profiles`,
`--json`, `--out`, `--policy`.
**Ends.** Report emitted · usage error (exit 2) · profile/source error.
---

## 5. The daily decision loop

### 5.1 Home: morning read, queue head, storyboard (`#/`)

**Trigger.** Sign-in lands here; the shell loads the decision list on session
start (`GET /api/v1/decisions?include_detail=true`) and polls the pending
approvals count for the nav badge.
**Path.**
1. Role-specific title, demo banner, trial notice, and the setup checklist
   above everything until required setup is done.
2. **Daily** (manager/owner only — half of it is what we owe suppliers):
   freshness banner (stale sync → warning with a Sync link to `#/data`; as old
   as the company synced longest ago, naming any that is behind or whose last
   sync did not finish), then tile bands — *Needs you / At risk / Committed*
   (weeks control) / *What moved* (since each company's own previous sync, or
   date presets) — each tile with count, amount, per-company chips and
   a "Work through these →" link (`GET /api/v1/insight/daily`).
3. Decision head: "N open decisions · x high · y medium", top-5 cards, "See
   all →" to `#/decisions`.
4. **Storyboard** (`GET /api/v1/insight/storyboard`): month window, hero
   net-change figure, ordered beats (HIGH→GOOD) each with What changed / Why
   (including `UNEXPLAINED` = "No cause the data can name") / evidence chips /
   a Next button; then the revenue **Waterfall**
   (`GET /api/v1/insight/revenue-flow`) whose buckets drill to `#/account/:id`.
5. Every beat/tile/front names a destination the client resolves through
   `vizPath()` — unknown names land on home.

**Branches.** Decision list fails (non-auth) → the screens built on it (Today,
the list, a decision, the decisions on an account) say so with Retry ("a loading
failure, not an empty queue"); every other screen is unaffected · the plan
refuses it (403, an ended trial) → those screens say decisions are not part of
the plan, and Today still offers the approvals waiting · any 401 →
auth-loss (§3.6) · SALESPERSON → Daily omitted entirely (not rendered-and-403'd)
and margin-based beats are absent from the storyboard response, flagged
`restricted_withheld` · daily fetch error → in-place alert, rest of home still
renders · zero open decisions → "Nothing waiting" (a statement about evidence,
not "all clear") · a beat carrying a `simulate` action adds "Model it" →
`#/simulate?scenario=…`.
**Ends.** Navigates onward via a beat/tile/drill · reads and stays · load failure
· empty queue with storyboard.

### 5.2 Decision queue → detail → act / dismiss / escalate / undo

**Trigger.** `#/decisions` (nav, home "See all", or a daily tile). A
salesperson's queue is narrowed server-side to own-assigned decisions with
RESTRICTED types excluded.
**Path.**
1. Filter chips derived from the decision types actually present + company
   filter (only with ≥2 companies); grid sorted by priority: band, type,
   subject, Why (rationale or AI explanation), worth/confidence, status.
2. Row click → `#/decision/:id`; if the decision is OPEN a `VIEW` action fires
   once per open period (`POST /api/v1/decisions/{decision_id}/action`).
3. Detail: back button, type + priority + status; STATE decisions show
   impact / why / **trace** / actions / ranking panels and a "no model was
   involved" note; signal decisions show the facts table (or "No numeric facts
   are exposed at your permission level"), evidence, interpretation and the
   priority breakdown (base + bounded AI adjustment).
4. While OPEN/VIEWED the action panel offers: **Accept the recommendation**
   (only when the AI state is ok), **Do something different**, **Dismiss with
   reason**, **Escalate to management**, and "Open the account →".
5. The action modal requires a note for modify and dismiss; "Log decision" →
   `POST /api/v1/decisions/{decision_id}/action {ACT|OVERRIDE|DISMISS|ESCALATE}`.
6. A snackbar offers **Undo for 9 seconds** → `REOPEN` (itself audited). Undoing
   an escalation also withdraws the approval request it raised.

The same four answers are on every decision in Today's queue, which crosses an
item off only once the server has recorded one: cancelling the note, or a
refusal, leaves it where it was.
Approvals sit above them in that queue. An approver's card carries the rate,
landed cost, margin and line value, and says "Not known" where the server had
no figure; approving a price below cost asks for the reason there, because the
server refuses that signature without one.

**What a sync does to a card.** It refreshes a live one and leaves its status
alone, so VIEWED stays read and ESCALATED stays with its approver. A situation
that is over — the customer ordered, the balance was paid — closes its card as
RESOLVED, except an ESCALATED one, which waits for its answer. If it returns,
the RESOLVED card reopens. A card somebody answered is never reopened by a
sync: the return is a new card, and so is a balance or order at least twice the
size it was when they answered. A detector that could not judge a subject, or
did not run, closes nothing.

**Branches.** Filters match nothing → empty state with "clear a chip" · id not
in the loaded view → "may have been closed, or belong to somebody else's
queue" · server-side detail build failed → a distinct "detail could not be
loaded" state (the decision exists and is yours) · decision closed → the
action panel becomes the outcome card · **escalate** with
`escalation_creates_approval` on → an approval request of kind
DECISION_ESCALATION is raised, the decision parks ESCALATED, and the approvals
badge increments · POST fails → snackbar, modal stays.
**Ends.** ACTIONED · OVERRIDDEN (reason) · DISMISSED (reason) · ESCALATED into
the approvals queue · undone back to OPEN · cancelled · not-found states.

### 5.3 Trace a state decision to its ERP source

**Trigger.** "Trace it to the source →" on a STATE-origin decision's detail.
**Path.** `GET /api/v1/decisions/{decision_id}/trace` walks the chain: business state
(with its thresholds version) → newest-first state transitions with field
changes → the bottom-of-chain ERP record (type + id + line), "event no longer
held", or "counted from the item list" for stock readings. "Show N more"
appends pages of 40.
**Branches.** Signal-origin decision → "raised from a signal … no state to
drill into" · fetch failure → inline error · navigating to another decision
resets the panel.
**Ends.** Chain read to the ERP record · unavailable explanation · closed.

### 5.4 Customers → one account → customer × item drill-down

**Trigger.** `#/customers` (nav), "Open the account →" from a decision, or any
drill from the analysis screens; `#/accounts` (legacy) redirects here.
**Path.**
1. Directory: search, active/inactive/all, sort by name/last order/12-month
   value, company filter; grid rows show last order ("never ordered"), orders,
   value, open-decision count, "Covered by" owner. Below, the whole-book
   journey + migration matrix.
2. Row click → `#/account/:id` (a URL move — Back returns to the directory):
   health timeline (revenue/orders/margin/days-to-pay on one axis — margin and
   payment rows are *absent*, not blank, when the server omits them), then
   (mgmt) the commercial portfolio — KPI band, cost-coverage notes ("missing
   data, not a zero margin"), items grid with margins, peer medians, movement,
   reasons — then this account's open decisions.
3. Item row click → `#/account/:id/item/:itemId`
   (`GET /api/v1/commercial/customers/{id}/items/{productId}`,
   manager/owner): headline KPIs, deterministic diagnosis prose, per-transaction
   series, margin periods, peer table, volume-vs-margin, full transaction
   evidence — recomputed live and stamped with its thresholds version.
4. A peer row hops to the same item on another account.

**Branches.** Directory fetch fails → error state · zero rows → context-named
empty text (no search match / none inactive / "No accounts are assigned to you
yet") · SALESPERSON on an account → the commercial block is not rendered and
the endpoint would 403; the timeline still loads without the margin row · no
transactions for that item → 404 → error state with Back · no open decisions →
"Nothing is flagged on this account right now."
**Ends.** Diagnosis read · peer hop · back to directory · empty/error states.

---

## 6. The analysis screens (Understand / The book)

All of these share one skeleton, stated here once. Each screen loads through a
single `Panel` with exactly four states — loading skeleton, error ("This did
not load" + Retry), **empty with the server's own reason verbatim** (the
client never guesses why something is empty), and ready. Screens listing rows
from several companies get the client-side **CompanyFilter** (hides rows,
never restates a server total; renders only with ≥2 companies); the two
screens whose aggregate *is* the screen (Mix, Dependency) use server-side
**CompanyScope** and refetch. "Unavailable" lists name what the server cannot
show and why. Customer-shaped rows drill to `#/account/:id`; item-shaped dots
drill to `#/stock?item=…` because there is deliberately no product screen —
item rows elsewhere render non-clickable rather than dead. Cost-bearing
screens are manager/owner; on shared screens the salesperson's *payload* omits
the cost fields.

| Screen | Who | The path through it | Writes |
|---|---|---|---|
| **Weather** `#/weather` | mgmt | Month window → fronts (colour band + band word, never colour alone) → "Look into it" drills to home/opportunities/journey/data | — |
| **Opportunities** `#/opportunities` | mgmt | Well-evidenced money headlined (weak evidence excluded, stated); ranked bars (length = money, opacity = evidence) → row click opens the account | — |
| **Lost revenue** `#/lost-revenue` | mgmt | Total lost vs prior period → causes (STOPPED_BUYING / COST_INCREASE_NOT_PASSED / MARGIN_EROSION / UNEXPLAINED — hatched, "a gap, not guessed at") → up to 5 customer links per cause | — |
| **Journey** `#/journey` | all | Monthly NEW/RECOVERED/GROWN/STABLE/SHRUNK/LOST bands → band click opens the largest movers grid → customer links; "gone quiet" dormant list below | — |
| **Simulator** `#/simulate` | mgmt | Scenario radios (price change / lift to a margin floor / win back quiet customers, who are the ones the home page counts, valued at what they earned in the last twelve months; `?scenario=` validated against the server list, unknown falls back) → sliders → auto-runs `POST /insight/simulate` → break-even first ("not recoverable" when no volume compensates), Today vs At-your-assumption; blocked scenarios listed with reasons | nothing persisted |
| **Landscape** `#/landscape` | mgmt | Subject seg (customer×item / item) × vertical (margin / growth) → quadrant scatter with a fenced "no margin on record" rail → quadrant focus mode (axis rescales, warned; table becomes a worklist) → dot drills to account or `stock?item=` | — |
| **Mix shift** `#/composition` | all | By customer/item × revenue/orders × months → "Biggest shift" in points → small multiples (top six + folded other, footnoted) → customer names link; item names deliberately do not | — |
| **Rhythm** `#/cadence` | all | Day-of-month wheel + "past their own cycle" grid ("usually every Nd" / "only N orders — no rhythm yet"; Overdue chip only when true) → row opens account | — |
| **Cash** `#/payments` | all | Stacked panels, each independently gated and failing alone: CashJourney (mgmt; committed cash by ISO week) · SelfFunding (owner; verdict COVERED/UNDETERMINED/NOT_GROWING/UNKNOWN, blocked until each entity's figure is confirmed in Settings) · Settlement (all; median days, late share with denominator, slowest payers → account) · OwnerBooks (per-salesperson books; unknown sorts last, never as zero) · Credit grid (owed/overdue/limit/status; "no limit recorded" is never zero) | mgmt: set/clear credit limits, assign/unassign account owners (`PUT/DELETE /insight/credit-limits`, `/account-owners`) |
| **How we pay** `#/payables` | mgmt | Same settlement furniture from the payable side (supplier rows are facts, not doors) + vendor terms grid: "Zoho says" vs "Agreed term" with schedule shift; ERP value never overwritten | record/clear agreed terms (`PUT/DELETE /insight/vendor-terms`) |
| **Order to cash** `#/order-to-cash` | all (no money) | Stage tiles (ours vs theirs), medians and slow tenth, unmeasured counted by reason, "counted backwards" data-entry findings; measurement rule stated above the grid; deliberately no drills | — |
| **Cash cycle** `#/cash-cycle` | mgmt | One DIO/DSO/DPO decomposition per legal entity, never pooled (three balance sheets); unstated months are hatched gaps with reasons | — |
| **Statutory** `#/statutory` | mgmt | MSME watchlist (deadline + basis + urgency + amount at risk) · capture backlog (suppliers worth establishing, ranked) · 194Q crossings — **silent until the org's turnover gate is confirmed in Settings** (the refusal renders; an empty table would read as "nobody crossed") | none on-screen (`PUT /insight/msme-status` is API-only) |
| **Stock** `#/stock` | all (cost columns mgmt) | KPI cards double as filters + server-defined "narrow to" chips → grid ranked by monthly holding cost, or by longest unsold for a salesperson, who is not shown that cost unless an owner turns it on in Settings (age, cover, state, action, who buys it); `?item=` focus banner from Landscape ("Showing one item", stale ids explained); operational groups below with `empty_means` rendered | — |
| **Return on stock** `#/gmroi` | mgmt | Window sentence leads (stock history starts at first snapshot) → multiples (2.40×, never a percent) by item/brand; a missing figure carries one of four distinct reason chips — a measured zero is a finding, missing evidence is a job | — |
| **Suppliers** `#/supply` | mgmt | Spend concentration (tail never folded — every supplier has a phone number), evidence-gated footnotes (lead times, credit-note rates) → "Open orders, oldest first" chase list with ageing highlights | — |
| **Bonds** `#/bonds` | all (supplier half mgmt) | 0–100 bond strip (dot size = money, colour = movement, amber ring = unmeasurable) with month playback and per-frame story → dot/row opens the five-facet breakdown → "Open the account"; ledger grid below; unscored relationships counted, never positioned | — |
| **Product mix** `#/mix` | all | Company **scope** (server refetch) → BUYS/LAPSED/NEVER heatmap (lapsed strongest) → gap selector = call list of customers *not* buying a line, with affinity shown beside it (blanks never coloured as opportunity); coverage caveats when attribution is partial | — |
| **Dependency** `#/dependency` | all (supplier side mgmt) | Company scope → revenue-share vs receivables-share top-fives → principal rows draw spend and downstream revenue on one track with target pace → customer rows open accounts; "Targets" button opens the editor | targets via editor |
| **Supplier targets** `#/targets` | mgmt | Bullet chart per principal (done vs pace marker), scheme value secured + next rung, "still winnable" (sum of uplifts, never earned rebates); behind = amber + words → add/edit targets and rebate slabs (`PUT/DELETE /insight/targets`) | targets |
| **Item lines** `#/item-lines` | mgmt | "Needs placing" queue ordered by the revenue it carries → inline select places an item into a line (`PUT /insight/catalogue/{id}`; override survives re-sync; "reset" returns to automatic sources); source chips (OVERRIDE/ZOHO/HSN/VENDOR/NONE) | placements |

Every write in this table follows one idiom: commit on blur/Enter, failure as
an alert line with the value unchanged, refetch after success, and **clear is
distinct from zero** everywhere ("none recorded" ≠ ₹0).
---

## 7. The quoting loop (`#/quotes`)

The Quote Builder is where a quote is negotiated: paste an RFQ, resolve every line to
a quote-ready product, price it against the customer's own history, send the
estimate into their books, and record what happened. Every *saved* quote is a
row in `quote_drafts` (`app/quote_workspace.py`): the lines go back to the row
on every mutation before the response is answered, so the same draft is open on
whichever desk opens it, a server restart forgets nothing, and there is no Save
button on a saved quote and no copy in the browser.

**Until it is saved it is not a quote at all.** "New quote" opens a *form*
(`quote_form_drafts`, `POST /api/v1/quotes/form`) and creates nothing: no row in
`quote_drafts`, no number, nothing on anybody's list. Pressing it used to write
the row and mint `QB-0042` on the spot, so opening the builder and changing your
mind left an empty quote on the shared list for good and spent the number. The
form is on the server rather than in the browser because the builder's work is
server-side — an RFQ resolves against the decoded catalogue, lines are priced
from the connected book — and `store.Line.to_state` carries cost while the
projection withholds it from a salesperson, so a browser-held draft would either
hand over every line's cost or hold none at all. **Save quote**
(`POST /api/v1/quotes/form/{id}/save`) mints the number, writes the quote and
drops the form; it is idempotent under a unique constraint, so a double-click
returns the quote the first press made. **Cancel**
(`DELETE /api/v1/quotes/form/{id}`) throws it away, asking first where there is
anything to lose. A form cannot be sent, handed over, or have an approval raised
against it — each of those writes a row keyed on a quote id that outlives the
request, and a form's id does not.

Everything else durable — snapshots,
sent documents, outcomes, confirmed identity mappings, approval requests —
is its own row keyed on the quote id, and the sent state is re-joined from
those rows on every read (a sent quote never looks unsent).

Quotes are numbered `QB-0001`, `QB-0002`, … per organization, from a
sequence the row carries and a unique constraint guards; a removed draft
does not give its number back.

Quote lifecycle: `DRAFT → SENT → WON | LOST` — DRAFT may also go straight to
LOST; WON and LOST are terminal ("a margin analysis has already counted it").

### 7.1 The workspace, and starting a quote

**Path.**
1. `#/quotes` is the workspace: `GET /api/v1/quotes` lists every draft in
   the organization — number, customer (or "No customer yet"), the company
   whose catalogue priced it, line count,
   selling total, who started it and who last changed it — with a status
   chip computed on the server by the same functions the send runs
   (`quote_workspace.readiness`): Empty · Needs attention · Details missing ·
   Needs a customer ·
   Needs approval · Awaiting approval · Ready to send · Sent. Filters group
   those into "Needs work", "Awaiting approval", "Ready to send", "Sent"; a
   company filter and a Book column appear only where the drafts come from
   more than one connected company. A sent row carries the document's number
   and, once a sync has read that document back, the ERP's own status word as
   a chip (`sent.erp` — the read-side join `quote_service.erp_documents_for`
   makes on system, company and the ERP's id; null until synced).
   The **From your ERP** tab lists the book with the same company filter,
   outcome filters (No outcome · Won · Lost), and a "Built in PIE" chip on any
   ERP quote this platform wrote (`platform_quote`, the same join in reverse),
   which opens the draft. A PIE-written quote is still listed and counted as
   an ERP quote — it is one — and the ERP page for it links back to the draft.
2. "New quote" → `POST /api/v1/quotes/form` with **no customer** opens a blank
   form and **creates nothing** (the company is still decided here, once,
   because the first pasted RFQ line needs a catalogue to resolve against; an
   organization reading several books is asked which). It opens at
   `#/quotes/:id` like any quote, and the whole builder works on it — paste an
   RFQ, choose the customer, price the lines — with no row in `quote_drafts`
   behind any of it. The header reads **Not saved yet** in place of a number,
   carries **Save quote** and **Cancel** instead of "All quotes", and an alert
   says what the state means. Save mints `QB-0042` and the screen becomes an
   ordinary saved quote: the number appears, Save goes away, and every change
   writes through as before. `POST /api/v1/quotes` still creates a quote
   outright and is unchanged — it is simply no longer what the button calls.
   The header then shows the number, a **Choose customer** control while none
   is chosen, and a "Saved hh:mm" chip that says when the server last wrote the
   row.
   **Every quote has an owner** — whoever started it — shown in the header;
   only the owner changes or sends it, plus managers and owners where the
   policy flag *Managers and owners may change any quote* is on (default on).
   Anybody else opens it read-only, with a banner naming the owner, and every
   mutation answers 403 in the owner's name. A **won** quote is closed to
   everybody (409): it is what the customer accepted. The owner (or a permitted
   manager) hands it over from the header (`PUT /api/v1/quotes/{id}/owner`).
   **Quote details** sit under the header: the organization's fields
   (Settings → Quote fields; built-in customer reference, valid until,
   payment terms, delivery terms, notes, plus any custom text / paragraph /
   number / date / choice field), saved per field on commit
   (`PUT /api/v1/quotes/{id}/fields`). Required ones are marked, the missing
   ones named in an alert, and the send refuses by name until they are filled.
   The built-in ones are written on the document the send makes — the date as
   its expiry, the rest as its notes, under the organization's own labels — and
   the send says so where a book cannot take them. A custom field stays in the
   app.
3. The customer is chosen when the desk knows — before or after the RFQ is
   pasted — through the **customer picker** (server-side debounced search of
   the directory, `GET /api/v1/accounts?q=…&connection_id=…`, narrowed to the
   quote's own company) → `PUT /api/v1/quotes/{id}/customer`
   carrying both name and customer id (identically-named customers in
   different books stay apart). Lines already on the quote are resolved again
   under that customer's identity scope; a price the desk typed is kept where
   the same product came back, and the response's `note` says how many.
   The same control changes the customer later, in place.
   **A quote belongs to the company whose catalogue priced it, and that is the
   company that invoices** — so its customer must be that company's. A customer
   imported from another connected company is refused, at creation, at
   `PUT /customer` and at the send, with a sentence naming both companies
   (`quote_workspace.require_same_company`). Starting a quote from an account
   page in a multi-company organization infers the company from the customer
   rather than asking. A customer with no recorded company is placed by
   `book_for_customer`'s existing rule at the send.
   The header's identity strip names the **Book** beside the customer where a
   company is connected, the way the ERP quote page does.

**Branches.** A draft "Ready to send" can be sent from the list ("Send")
without opening it — the same endpoint as the builder's button · "Remove"
on an unsent draft asks first; a sent quote refuses removal (409, it is a
record) · empty directory in the picker → a second probe distinguishes
*nothing synced* (managers get a "Data & connection" button) from
*everything inactive*; a salesperson's empty reads "No accounts are assigned
to you yet" · accounts fetch fails → error state with retry · a quote with
lines and no customer shows an info alert beside the grid, and the send
refuses with "Choose a customer before sending" · a draft removed underneath
an open builder → "This quote could not be opened", back to the list · any
guarded action failing → the server's sentence as a snackbar.
**Ends.** Draft open with the empty grid · customer chosen · sent from the
list · removed.

### 7.2 Paste an RFQ: intake, resolution, enrichment

**Trigger.** "Paste RFQ" opens the intake modal.
**Path.**
1. Paste the text; optionally answer "How did this reach you?"
   (EMAIL/WHATSAPP/PDF/PORTAL/PHONE_NOTE — no "Other"; unset by default). With
   a channel the verbatim wording is kept for measuring the resolver; without
   it only resolved lines are stored.
2. `POST /api/v1/quotes/{id}/intake`: the org's AI provider reads the text
   into rows; **any** failure falls through to the regex splitter, so the
   worst case is the pre-AI behaviour. If a model was called at all, an
   `AI_CALL` audit row is appended either way. The splitter reads a pasted
   table by its columns (and its heading row, if it has one), takes a number
   against a unit word over any other on the line, and caps a bare trailing
   number at 4 digits so "DNMG 150608" is not read as qty 150608; a line whose
   quantity could not be read, or where another number could be it, is flagged
   **proposed** ("assumed 1") rather than silently defaulted.
3. Each line resolves through pie-parser with the org's equivalence bands,
   confirmed code mappings, and the customer's cross-connector identity scope:
   AUTHORITATIVE → EXACT auto-selected · an exact item number with more on the
   line → that item where the rest is its own description, grade or brand,
   otherwise abstain with it as the first choice (a different item is selected
   only for "same as X but Y", and only where it is X with Y) · the engine's own
   single-candidate
   NEEDS_REVIEW → AMBIGUOUS with a confirmable `identityCandidate` ·
   AMBIGUOUS/CONFLICT → abstain with options · ranked suggestions → top becomes
   the supply with rel from the org's score bands (TECH/COMPAT/POSSIBLE) ·
   non-discriminating scores → abstain ("pick the intended product") · nothing
   → UNRESOLVED · engine failure on one line → PIE_DOWN, never failing the
   quote.
4. Lines are enriched from the quote's bound books (description, stock, list
   price, cost, tax); in-books lines auto-price at list, marked "list" until a
   person types a number. When a channel was stated, the verbatim text is
   captured into the enquiry corpus (`source_ref=quote:{id}`); a capture
   refusal never fails the intake.

**Branches.** Empty text → 400 · live books but the customer matches nothing /
credential dead → a **refusing adapter**: every line reads BOOKS OFFLINE and a
later send is refused with that sentence — never a fallback to a different
book · a registry-ERP book (Business Central, Acumatica, NetSuite, Prophet
21, Sage) → the **synced catalogue**: in-books, the source's item id and the
stock the last pull saw, each line carrying a "synced 12 Sep" chip because a
figure from Tuesday's pull is Tuesday's figure; no list price, because the
master holds none, so every line reads NO PRICE until a person prices it —
never a guessed rate; `Create in …` refused by name; until that company's
master has been synced at all, the refusing adapter, naming the gap — the
quote can be marked as sent, and a send waits for the item ids a sync
brings, because the connector's writer (Business Central, Acumatica) puts the
master's id on every line.

Whichever adapter answers, the line says so. Every line a book has answered
carries `booksSource` — LIVE, SYNCED or DEMO, said by the adapter itself and
never inferred from a stamp, because the synced master can answer without one;
the stock figure carries `stockKind` — AVAILABLE (what can still be sold),
ACTUAL_AVAILABLE (net of what is already promised) or ON_HAND (everything on
the shelf, committed included), because the live adapter falls back through
three of Zoho's fields and used to forget which; and a live read carries `booksReadAt`, the moment the
ledger was asked, because a line is persisted whole and served again on every
open, and a figure read last week must not read as this morning's. Sources and
stamps, for both roles; never a value. A row persisted before these fields
existed carries `null` in all three and is never inferred to be live.
**Ends.** Lines land in the grid with per-line statuses (READY · READY-SUBST ·
NO PRICE · NOT IN BOOKS · BOOKS OFFLINE · UNRESOLVED · AMBIGUOUS · PIE OFFLINE
· CONFIRM READING) · 400 · modal cancelled.

### 7.3 Review lines: filters, confirm readings, create items

**Path.**
1. Filter chips with server counts: All · Needs attention · Potential
   procurement · **Not in _<system>_** · Manual review · Unresolved ·
   Substituted · Commercial exceptions. Every chip, control and message that
   names the ledger reads the quote's own `system` / `systemLabel` /
   `systemShort` / `documentTerm` — the server's words for whichever system
   this quote's company keeps its books in ("Not in Zoho", "Not in D365 BC",
   and "Not in books" where nothing is connected). It is never a literal:
   telling a Business Central user to look in Zoho names a system they do
   not have. Search (`/` focuses). Managers additionally get a
   **Below margin floor** chip and warning — the count is *omitted from a
   salesperson's response server-side*, not zeroed.
2. **Five columns, and the problems annotate their own row.** `#`, item, qty,
   rate, line total — plus cost and margin behind an **Economics** toggle for a
   role that has them (remembered per browser; absent for a salesperson, whose
   response carries no cost). Everything that is true of *some* lines is a strip
   under that line, carrying the fix as a button: a reading to check
   (**That is right**), an unresolved line (the two candidates the engine
   ranked, then **Search**), a commercial exception (**Use the recommended
   rate**, **Ask for approval**), a shortfall (**Supply options**), an item the
   ledger does not hold (**Create in _<system>_**). `components/lineProblems.ts`
   decides what a problem is and what would fix it; the grid and the phone cards
   both draw from it, so the two cannot disagree. A proposed line still confirms
   one at a time, deliberately without a confirm-all
   (`POST …/confirm-reading`; any role may confirm).
3. Row delete removes a line (no undo). The strips' fixes are the screen's
   existing actions — `select-supply`, `set-price`, `create-item`,
   `confirm-reading`, `approvals/quote-line` — reached from the row that needs
   them rather than from the drawer or the end of the journey. A failed
   create-item leaves the line CREATE FAILED with the server's reason.

**Branches.** No lines → "Paste an RFQ to start" · filter matches nothing →
reset button · viewport <700 px → cards replace the grid (always-open price
and quantity fields, tap opens the drawer) · create-item without a supply product → 400.
**Ends.** Line confirmed · deleted · item created (auto-priced at list) ·
CREATE FAILED held on the line.

### 7.4 Supply drawer: candidates, substitution, the identity gate

**Trigger.** Row click / Enter opens the drawer for one line.
**Path.**
1. Header: requested item + qty; if substituted, "requested product remains
   visible" plus a **Revert** button. Pricing card: managers see current /
   recommended / cost with deltas; a salesperson sees the current rate only.
2. Candidate list: code, rel chip, match %, grade · brand, engine reason.
   **Select** → `POST …/supply`: the server first runs the identity gate, then
   updates rel/sel (exact → EXACT/AUTO · picked candidate → its rel, USER ·
   manual code → MANUAL, flagged for review), re-enriches from the books, and
   a move to a *different* product resets the price to that product's list
   rate (a USER price survives re-reading the same product).
3. **The identity confirmation gate** (`confirm_proposed_identity` — one
   function shared with the public API): a durable `ConfirmedCodeMapping` is
   written **only** when the line has a linked customer identity scope, the
   engine itself proposed exactly one record via NEEDS_REVIEW, and the
   selected code *is* that proposal. All three refusals return silently —
   picking any other candidate is a substitution on one quote and stays one;
   scored equivalence suggestions are never confirmable (equivalence is
   policy, not identity, and must not compose).
4. A recorded confirmation flashes: "Recorded: this customer's ⟨code⟩ means
   ⟨record⟩. It will resolve on its own from now on."

**Branches.** No candidates → "the PIE engine could not resolve this line"
with the engine's notes · PIE_DOWN/AMBIGUOUS cells read "awaiting PIE" /
"select product" · Revert → back to the requested product, EXACT/AUTO.
**Ends.** Supply set (possibly substituted) · identity mapping recorded
(org-wide, durable) · reverted · drawer closed unchanged.

### 7.5 Price lines and discount

**Path.**
1. The rate and the quantity are the editable cells (F2/double-click; Enter
   commits, Tab moves down, Escape abandons; clearing the rate sets NO PRICE,
   clearing the quantity leaves it as it was). A quantity is a whole number of
   at least one; changing it keeps the product and the rate, and ends an
   approval given for the old one. A refused change goes back to the saved
   number. The "list" chip marks
   rates nobody has priced; typing sets `priceSource=USER`.
2. The sticky summary bar shows Subtotal with honesty caveats ("N not priced ·
   M still at list"), the tax line (a single rate only when every priced line
   shares one; assumed-default lines are counted, not hidden), and the total,
   which says how many lines have no tax on them where nobody has set a rate.
3. Selecting lines offers "Apply 10% discount" — off the **current** rate, so
   repeated presses compound downward and can never raise a price; lines with
   no rate fall back to list; lines with neither are skipped and not counted.
4. Managers see a Margin column (red below floor) with a tooltip saying
   whether it is measured (bill cost) or indicative (catalogue cost); a
   salesperson's payload has no economics at all.

**Ends.** All lines priced by a person · left partially priced with the caveat
stating exactly what the total omits.

### 7.6 Quote intelligence: deterministic assessment and role projection

**Trigger.** Automatic — any change to a line's product, qty or price re-asks;
opening a drawer does not.
**Path.** One `POST /api/v1/quote-intelligence/assess` for all lines. Exception
codes include NEGATIVE_MARGIN, BELOW_MIN_MARGIN, BELOW_MARGIN_FLOOR,
BELOW_LAST_PRICE, BELOW_BAND_PRICE, PEER_MEDIAN deviations,
COST_INCREASE_NOT_PASSED, MARGIN_EROSION, NO_COST_BASIS, NO_PRICE_SET,
NEW_RELATIONSHIP, THIN_HISTORY. For a salesperson, any rule whose boundary
names a withheld value is replaced by **one fixed CRITICAL
`APPROVAL_REQUIRED`** — the fact that a named rule fired is a predicate a
caller could walk, so the boundary is withheld with it; cost-based references
are absent and counted (`references_withheld`). The grid shows the worst
exception as a chip (approval / blocking / check price / context / clear); the
drawer shows the full panel — confidence, quantity band, exception cards,
"Compared against" references, economics (mgmt only; "not recorded" when no
bill covers the item), data-quality reasons, and the thresholds-version
provenance footer.
**Anti-walk guards** on the endpoint: customer scoped by visibility (an
out-of-scope name degrades to an empty reference, indistinguishable from a new
customer — never 403), `as_of` bounded to ±90 days, ≤200 lines, ≤4 distinct
prices per product per request ("Assess the quote you are sending"), and
server-held line costs are read only when the caller holds the quote.
**Branches.** Loading → skeleton · failed → the server's sentence · no history
for the product → "No sales history matches ⟨ref⟩" (resolved:false — empty is
the correct answer) · a resolved customer+product offers "Full analysis →" to
`#/account/:id/item/:itemId`.

### 7.7 Override, or request approval

**Trigger.** A non-INFO exception on a line.
**Path.** The capture form takes a reason code (VOLUME_COMMITMENT /
STRATEGIC_ACCOUNT / COMPETITIVE_PRESSURE / CLEARING_STOCK / CONTRACTED_PRICE /
OTHER) + optional note. Two shapes:
- **Record why this price is right** (no approval needed) →
  `POST /api/v1/quote-intelligence/snapshot` freezes a server-re-derived
  snapshot (nothing browser-computed is persisted) into the append-only
  `quote_decisions` trail and opens/refreshes the DRAFT outcome row.
- **Request approval** (`requires_approval`) → snapshot first, then
  `POST /api/v1/approvals/quote-line`. The request is about the line as it is
  saved, never what the body says: a price or quantity in the body that differs
  from the saved line is refused 409, an unknown quote or line 404. The server
  refuses 400 "within policy" when nothing on the line needs signing, and
  computes the authority: **below cost, or given away at ₹0 → OWNER**, otherwise
  manager per policy.

What needs signing is one rule (`commercial/approval_rule.py`), judged on one
cost: one entered on the line, else the latest bill, else the item card. A cost
the desk enters cannot lower the bar below the cost on record; management's can.
Where nothing is on record, a priced line needs approval at any price
(NO_COST_BASIS), whether or not the desk has typed a cost — a manager signs it,
or records the cost and the floors judge it.
A live banner tracks the request (PENDING / APPROVED / REJECTED /
CHANGES_REQUESTED + note) — re-fetched on every quote change, so an approval
granted in another tab appears without reload. Re-pricing back within policy
**auto-withdraws** a now-unneeded pending request; conversely an approval
covers the item, quantity and price it was granted at — a lower price, another
quantity, a different item or a higher cost un-covers it and the gate re-blocks.
**Branches.** No price yet → "Set a price first" · a salesperson snapshotting
a quote another desk holds → uniform 404 (first save attributes the quote;
strangers' quotes are refused indistinguishably).
**Ends.** Override recorded · approval PENDING (send now blocked) · refused
within-policy · cancelled.

### 7.8 Send the estimate

**Trigger.** "Send to _<system>_" — from the quote's own naming fields, never a
literal. Disabled while busy, lineless, read-only for this reader, already sent
unchanged, or **while anything is still to settle**: the bar counts the same
problems the grid draws on the rows (`lineProblems.blockersFor`) and the button
reads "3 to settle first", naming them beside it. The refusal below is the
server's, and it still runs — this only means the desk finds out at the rate
cell instead of after fourteen lines of work. The bar also says what the total
covers ("Covers 13 of 14 lines… missing from this total rather than counted as
zero"). **Every** answer this
endpoint gives carries the naming, refusals included: a screen saying what it
failed to create still has to name it.
**Path.** The server works through, in order:
1. **Technical blockers** — every CONFIRM READING / UNRESOLVED / AMBIGUOUS /
   INCOMPATIBLE / PIE OFFLINE line refuses the send, naming the lines; the
   client switches to the Needs-attention filter.
2. **Unpriced lines** refuse the same way — an unrated line would let the ERP
   price it from its own item card.
3. **Assess and record** — the quote's assessment snapshot is written first,
   so the gate judges every quote actually sent.
4. **Approval gate** — any line needing approval without a covering APPROVED
   request → 403 with the reason ("price changed since approval" after an
   uncovered re-price). Judged from the lines on the quote as they stand, by the
   same function the screen's window, the quote list and the request read, so a
   line taken off the quote takes its block with it.
5. **Idempotency and revisions** — a fingerprint of (supply : qty : rate) per
   line is compared against the newest persisted document row (survives
   restarts): unchanged content answers "already covers this quote", creating
   nothing and recording nothing. Changed content is a **new revision**: the
   first send goes out under the quote's own reference (minted once, so every
   document already written stays findable), every later one under
   `⟨reference⟩-r⟨n⟩` — a reference no source has seen, which is what makes a
   live book *create* the amended document instead of answering with the one
   it already holds. Every live adapter keys its idempotency on the reference,
   so before this an amendment came back as the old document and the new
   content was recorded against the old number.
6. **The write** — exactly three possible answers: created ·
   `SourceWriteRefused` (the named lines + the source's sentence) ·
   `SourceWriteUnknown` (a reference to search for). Never a claimed-created
   estimate that may not exist. A source that cannot be reached at all (a
   failed pre-flight read, a revoked grant, a throttle) answers `ok: false`
   with the system's name and its sentence, and records nothing — never a bare
   500. An *unknown* outcome is written down: a `quote_documents` row in
   `write_state = UNVERIFIED` with the reference and no number, so the quote
   itself tells the next person to look for that reference before sending
   again. Readiness reads **UNVERIFIED_SEND** (in the workspace's "Needs work"
   pile), the summary bar shows the reference, and the button reads "Retry
   send": the next press retries *that* revision under *its* reference, and
   the source's own pre-flight settles it — the document it already landed is
   recorded as written (with the content it was sent with, so the chip reads
   "amended since" if the lines have moved on), or nothing is there and the
   write runs now.
7. **Bookkeeping** — the document row is persisted (system, company, revision,
   reference, content fingerprint) and the outcome moves DRAFT→SENT with the
   ERP's own document id as the durable join. On a revision the outcome
   follows the newest document (`repoint_from` the previous one — allowed only
   for a document this quote itself wrote; a human record about another
   document is never moved). Bookkeeping failure never undoes a real send: a
   lifecycle refusal (a decided quote, an outcome already recorded about
   another document) arrives as `warning` on a successful answer, shown as a
   second snackbar. **The previous document is left in the source and named**
   (`superseded` in the response, "EST-1001 is still in Zoho Books; void it
   there") — the platform never voids a document it did not decide about
   (decision D2 in `docs/quote-lifecycle-plan.md`).
The summary bar then shows a durable "Sent · ⟨system⟩ · ⟨number⟩" chip —
"Sent r2 · …" from the second revision on — that turns "amended since" once
the priced content moves, and the button becomes "Send amendment to
⟨system⟩". **The customer cannot be changed once a document has been
written** (409, naming the document and the account it sits on): a different
customer is a new quote (decision D4).
**Branches.** Approval policy off → no approval gating (blockers and pricing
checks still apply) · client-side gate pre-check saves a certain refusal but
the server is the authority (an approval granted in another tab lets the send
proceed) · refusing adapter → the binding failure held in the alert ·
**Mark as sent** (`POST /api/v1/quotes/{id}/mark-sent`) — the quote went out
another way: a PDF, a phone call, a book this platform reads but cannot write
to. The same gates and the same assessment as the send, with no writer; what it
leaves is a `quote_documents` row in channel `MANUAL` (the content, the
revision, the policy in force, no number because there is no document) and the
outcome moved to SENT. Readiness, the duplicate check and the delete guard read
that row like any other. The button sits beside Send for an ordinary quote and
*replaces* it where the server says Send can do nothing (`canSendToErp` false,
`sendBlock` naming why — decided on the draft, not at the button); the chip
then reads "Marked as sent". Unchanged content answers that it is already
marked and records nothing — but a manual mark covers only a manual press:
the books hold nothing for it, so Send still writes the document, as the next
revision under a reference of its own. Refused while an ERP send is
unverified (§7.8 step 6): a confirmed row over that open question would erase
the reference to look for and the retry the next press performs with it.
**Ends.** Sent (chip + number, revision) · already-existed · unverified
(reference recorded; retry) · unreachable (nothing recorded) · refused:
unresolved / unpriced / 403 awaiting approval / source-refused · client-side
block.

### 7.9 Record the outcome (WON / LOST)

**Trigger.** The outcome bar renders once an outcome row exists (first
snapshot → DRAFT; send or mark-as-sent → SENT).
**Path.** "Mark won" records immediately; "Mark lost…" opens **the platform's
one outcome form** (`platform/RecordOutcomeDialog`, the same form the
Unanswered worklist and the ERP tab use) whose reason list is the **server's**
vocabulary (UNKNOWN excluded) plus optional "who won it" and a note — LOST
without a reason is the server's rule (422 naming every choice). Scoping: a
salesperson may only move a quote they hold (attribution via outcome row →
recorder → snapshot trail; everything else answers one uniform 404);
managers/owners are unnarrowed. WON/LOST are terminal — 409 on any later
transition; a loss recorded before the vocabulary existed renders "Not
recorded — decided before the reason was asked for."

**The books' own word.** Once a sync has read the sent document back, the bar
shows what the ERP recorded for it — "Zoho Books say: accepted · 14 Sep" — and
the buttons read "Record as won" / "Record as lost…". That word is already
**the outcome of record** everywhere else (§8.0): where nobody here has
decided, Won & lost, the workspace list and the ERP tab all count the ERP's
decision, source `ERP`, reason not recorded. Recording it here adds the one
thing the ERP cannot hold — why — and a person's decision always wins over the
ERP's word, whatever it says.
**Ends.** WON · LOST with reason (and who) · refusal shown, state unchanged ·
cancelled.

### 7.10 Per-line decision support (facts + AI reading)

**Trigger.** The drawer opens; re-fetched when the line's product or price
changes.
**Path.** `POST /api/v1/quote-support` returns deterministic FACTS (customer
and item facts; "restricted"-badged fields are mgmt-only and *absent* from a
salesperson's response) strictly separated from the AI block, which is
status-driven: OK (recommendation + explanation + caveat) · DEGRADED ("shown
from the deterministic facts — the model response was not used") · FAILED
("you can still decide") · SUPPRESSED/PENDING (withheld — evidence too thin,
judgement withheld rather than manufactured). "Accept recommendation" is
offered **only** on OK with a real recommendation (a card where accepting was
impossible must not count as declined); Accept → ACT, Modify → OVERRIDE with a
note, Set aside → DISMISS with a note (`POST /api/v1/decisions/{decision_id}/action`).
None of these change price or product.
**Ends.** Decision captured · facts read, nothing captured · error state.

### 7.11 Draft persistence

Every change to a **saved** quote is written to its row (`quote_drafts`) before
the response is answered; the "Saved HH:MM" chip in the header is the server's
`savedAt`, and there is no Save button on one and no copy in the browser (the
old `localStorage` key is removed on the next visit to the workspace). The same
draft opens on whichever desk follows its link, and a backend restart changes
nothing. "Remove" archives the row — the number is never minted again — and is
refused on a quote that has been sent, marked as sent, or decided (a loss
recorded straight from draft has no document and is still a fact an analysis
has counted); an unverified send is refused by name, with the reference to
look for.

An **unsaved form** is written the same way to `quote_form_drafts`, so a reload
does not lose the work and the lines keep the cost the browser could not hold.
It differs in three ways and they are the point: it has no number and no
`savedAt` (so the chip does not render and the header reads "Not saved yet"), it
is scoped to the person typing it rather than shared with the desk, and it is in
no listing because it is not a quote. "New quote" from inside the builder opens
another form; where the one already open is unsaved it is discarded first, with
the same question Cancel asks. A blank form left untouched for a day is swept up
the next time that person opens one — a form with anything in it never is.

**Two changes at once.** A save compares the quote as the request read it with
the quote as it stands (`quote_merge`), so changes to different lines — or to
different facts about one line — are both kept, however long either took. Where
both changed the same thing, or one moved a line to another product while the
other priced it, the second is refused with a 409 naming the line, nothing of it
is written, and the screen re-reads the quote.
---

## 8. The outcome and value loop

### 8.1 Won & lost analysis (`#/quote-outcomes`)

**Trigger.** Nav "Won & lost" (every role; a salesperson's data is scoped to
their accounts server-side).
**Path.** `GET /api/v1/insight/quote-outcomes`: win rate (a dash below the
minimum decided count — "a rate is not computed until ⟨floor⟩"), value
won/lost (quotes with no priced lines counted and named), loss-reason mix with
owners (PRICING / SUPPLY / POSITION / NOT_OURS / UNKNOWN), a "Waiting on the
customer" grid with per-row **Record outcome**, win-rate slices by customer /
principal / product line / month, and every decided quote. Managers
additionally get the **pricing panel** — "Are we losing on price?" (won vs
lost median price per item and quantity band) — a deliberately **separate
request** (`GET /insight/quote-pricing`) so margin never reaches a
salesperson's browser; for a salesperson the panel is absent, never
rendered-and-403'd.
**Branches.** Load fails / plan lacks intelligence → error state with retry ·
nothing decided yet → the server's own empty sentence · too few observations →
dash with the floor stated.
**Ends.** Read · hand-off into the outcome dialog · empty · error.

### 8.2 Record an outcome from the analysis screens

**Trigger.** "Record outcome" on Won & lost, or "Record…" on Unanswered.
**Path.** The one shared dialog: outcome restricted to the row's server-sent
`allowed_next` (a DRAFT may only be marked LOST; SENT may be WON or LOST); a
loss requires a reason from the server's catalogue (NOT_RECORDED is a reading
state, filtered from every choice list) plus a note, under the warning that a
decided quote cannot be reopened. `POST /api/v1/quote-intelligence/outcome` →
snackbar, reload.
**Branches.** 422 LOST-without-reason (names every choice) · 409 terminal
transition / outcome already recorded against a different quote / **ambiguous
ERP reference** (the quote number answers to two connected books — nothing the
body could carry fixes it) · uniform 404 for a quote this principal does not
hold · cancel keeps the typed state until the next successful record.
**Ends.** Recorded (terminal) · cancelled · refusal held in the open dialog.

### 7.12 A quote deleted in the ERP leaves this book too

The sync is a mirror, and until now it only ever added quotes: one voided or
deleted in the source stayed here for ever, counting in every win rate and
sitting on the Unanswered worklist as a question nobody could answer. The
deletion sweep covers quotes now, under the three guards it has always
applied — only a listing that ran to its end, only inside the window the pull
actually covered, and only this connected company's documents. The header goes
and its lines with it. Sales orders, purchase orders, payments both ways and
credits follow the same rule, with whatever they had settled.

**What a sync may never delete is the outcome a person recorded.** Why a quote
was lost and who took it is a fact somebody entered, not something derived
from the source, so the pointer is left dangling and the retirement counted
(`report.retired`). That is the same property `_sync_quote_documents` keeps by
never opening `quote_outcomes` at all.

### 8.0 An ERP reference is unique only inside one book

Every pointer to a quote an ERP raised carries **two** values: the reference
that ERP gave it and the connected company whose book issued it. The reference
is unique only inside the book that issued it: two connected Business Central
companies both print `SQ-1001` on a quote, and so do two Acumatica tenants and
two NetSuite subsidiaries.

**No connector shipped today actually collides, and the reason is one line of
each reader.** Every source keys `external_ref` on a system-wide surrogate
rather than the number printed on the document — Zoho's `estimate_id`,
Business Central's and Acumatica's row GUIDs, NetSuite's internal `t.id` —
because that is the id each writer returns, and a quote this platform sent has
to be recognisable as the same document when the sync reads it back. Disjoint
id spaces are a property that choice happens to carry, not its purpose. Key
any reader on the human number instead, which a capture screen is exactly the
kind of screen to ask for, and the collision is live the same day. The
qualifier below is what makes that a schema question rather than an incident.

So `quote_outcomes` is unique on `(organization, company, reference)`, the ERP
quote page is reached at `/quotes/erp/:connection/:ref`, and the lines, the
diagnosis and the outcome write all take the company. **An unqualified pointer
is not a guess** — it resolves while the reference names one quote in the
organization and is refused by name when it names two (`sole_erp_quote`), which
is what keeps a link somebody already has working. The same rule governs a row
recorded before the qualifier existed: it answers for its reference while that
reference is unambiguous, and where two books share it the row is contested
rather than adopted and neither quote leaves the Unanswered worklist. Being
asked about a quote somebody already answered is recoverable; never being asked
is not.

### 8.0.1 The outcome of record

One rule, `commercial/quote_service.decide`, answers "how did this quote end"
for every reader — Won & lost, the attribution evaluator, the diagnosis replay,
the wallet's lost asks, the ERP tab's headline and outcome column, and the
workspace list's WON/LOST readiness:

1. A human WON/LOST row wins, always, with its reason and winner.
2. Otherwise the ERP's classification of the same document (joined on system,
   company and the ERP's own id — the join §7.8 writes), when it is WON or
   LOST **with a date**; source `ERP`, reason `NOT_RECORDED`.
3. Otherwise the quote is open: SENT if a person, a document or the ERP's row
   says so, DRAFT if not.

Derived on every read, never written back: the sync still never opens
`quote_outcomes`, a re-sync cannot change a recorded reason, and nothing invents
a reason the ERP does not hold. Won & lost names the ERP-decided count beside
the unpriced one ("N decided in the books, reason not recorded"). It counts every
quote the ERP decided, including one raised there that nobody here ever touched
(`quote_book.decided_only_in_the_erp`), and says how many of the books' quotes
have no answer either way, because the books record a win far more readily than a
loss. The price comparison under it and the value ledger read the same outcome of
record; the ledger's rows move on the next sync, which re-runs detection. Before this
each reader computed its own answer from the human table alone, which is how a
quote the customer had accepted in Zoho stayed "awaiting an answer" on one
screen while the ERP tab counted it won.

### 8.3 Unanswered quotes worklist (`#/unanswered-quotes`)

**Trigger.** Nav "Unanswered" (every role; deliberately no count badge).
**Path.** `GET /api/v1/insight/unrecorded-quotes?limit=100` — the ranked pile
of ERP quotes with no recorded outcome. Headlines are counted over the whole
pile ("Showing the top 100. The other N are real and not on this page");
value at stake excludes quotes with no total *and says so*; groups are the
server's own (Lapsed / No expiry recorded / Still open). Grid rows carry the
ERP's verbatim status, "Lapsed for" (never rendered as 0), quoted value
("No total on the quote", never ₹0), and Record… into the shared dialog —
recorded rows leave the pile on reload. This flow records against the ERP's
`quote_document_ref` — the platform never priced these quotes, so there is no
platform quote id.
**Ends.** Outcome recorded, pile shrinks · pile read · empty ("no quotes
synced" distinguished from "every quote decided") · error with retry.

The ERP tab of the workspace and the ERP quote page record through the same
form and the same writer: "Record…" on a row (and "Record outcome" on the page)
where nobody here has said and the ERP has not already recorded a win — a
decline the ERP holds still wants a reason, which the ERP cannot. A person's
decision then shows beside the ERP's word ("Recorded here: lost · Price — … ·
to Sandvik"), the Outcome chip reads the outcome of record with a tip naming
who decided, and the tab's piles count that outcome rather than the ERP's word
alone.

**Revise in PIE** on the ERP quote page (`POST /api/v1/quotes/from-erp`
`{connection_id, ref}`) picks the document up here: a form — no number until
it is saved — with the ERP quote's customer and company set and each of its
lines read through the ordinary intake (a line naming no item — freight,
handling — arrives under its description and reads UNRESOLVED until the desk
says what it is here), so a code the ERP wrote that the
catalogue does not know arrives UNRESOLVED rather than trusted; each line is
priced at the ERP's net rate for it, marked as a person's price. The form and
the quote it becomes carry `revisionOf` — book, reference and the book's name
— and the builder says "Revises SQ-1001 from Contoso" above the lines. Offered
only where this platform holds no quote for the document already (that one is
opened instead) and where the book is known: an ERP reference is unique only
inside one, so the endpoint takes the company and 404s — as the lines do —
where the reader may not see the quote. A quote from a **disabled** company
is refused by name (409): the book still lists its documents, but a revision
resolves against that company's catalogue and a disabled company has none.
The page shows that sentence beside the quote, not in place of it — the
demo's one ERP quote is in exactly this state, because its company is
disabled on purpose.

### 8.4 Attribution: what PIE changed (`#/what-pie-changed`)

**Trigger.** Nav (manager/owner); a salesperson's bookmarked URL gets a
closed-door explanation and **no requests are made** — there is no salesperson
projection of a gross-profit ledger.
**Path.**
1. `GET /api/v1/attribution/summary` + `GET /api/v1/attribution/events`:
   window chips (trial days left; "Frozen at trial end" for a lapsed org),
   **evidence gaps printed above the figures**, headline tiles (a null renders
   "Not measured" in words, never a dash), the verdict (measured-zero
   distinguished from unmeasured), identified-vs-realized kept apart with the
   server's never-sum-these sentence, productivity counts (counted, never
   valued), and the ledger grid — each event drills to its computation basis
   and the records it was computed over, per-row thresholds version (an event
   with no evidence refs renders "a fault worth reporting").
2. **Owner-only panels**: the 30-day evaluation
   (`GET /api/v1/attribution/evaluation?pie_cost=…`) — the owner types what
   PIE costs (nothing stored), sees attributed value, net value (the one
   browser-side subtraction, both operands on screen), and value-per-rupee
   which renders UNKNOWN, never 0×, without a cost or a baseline; and the
   month-by-month rollup (`GET /api/v1/attribution/rollup`) — complete months
   only, ROI refused outright when any complete month has no detection on
   record, the in-progress month drawn under the table and never in the total.
3. A manager sees, in place of the two owner panels, a note that the 30-day
   report is owner-only and nothing in the ledger above is withheld from them.

**Plan behaviour (deliberate).** Attribution is *not* plan-gated at inclusion:
a lapsed org reads its ledger **frozen at trial end** forever; an org with no
plan and no trial gets 403.
**Ends.** Read; owner optionally computes ROI · closed door · plan refusal ·
frozen view · error with retry.

### 8.5 Retrospective: what your books already hold (`#/what-your-books-hold`)

**Trigger.** Nav (manager/owner; the server refuses a salesperson outright — a
finding count is a margin fact).
**Path.** `GET /api/v1/retrospective`: the **verdict comes first**
(UNEXAMINED / PARTIAL / EXAMINED — coverage before findings), then history
denominators (invoice lines beside purchase-cost lines — a zero there is why
margin checks cannot speak), then the four detector panels (customer decline,
dormancy, margin deterioration, cost pass-through) each with judged-share,
finding chip, and withheld reasons. Under an UNEXAMINED verdict the finding
counts are suppressed entirely — "0 found" beside "0 % judged" would invite
the wrong zero.
**Ends.** Read · empty (no history synced) · error/refusal.

### 8.6 Enquiry corpus

**Capture via the desk.** The Quote Builder's intake modal is the only UI door
(§7.2): a stated channel captures the raw text byte-intact into the corpus
with `source_ref=quote:{id}`; no channel, no row.

**API lifecycle** (`api-client` / adapters; no dedicated screen):
- `GET /api/v1/enquiries/channels` publishes the two closed sets (channels and
  dispositions) so no client hardcodes a copy.
- `POST /api/v1/enquiries` captures one line exactly as it arrived — raw text
  unnormalised, channel required with no default, always appends (two
  identical asks a week apart are two enquiries; redelivery is the adapter's
  problem on `source_ref`).
- `POST /api/v1/enquiries/{id}/disposition` decides or corrects a line —
  closed set QUOTED / ABSTAINED / NO_STOCK / NO_PRICE / LOST / NO_RESPONSE (no
  PENDING: an undecided line has no row). Three outcomes: append · idempotent
  no-op (`written:false`, the re-runnable-job guard) · supersede-and-append
  (both rows stay readable).
- `GET /api/v1/enquiries/{id}` returns the line, its live disposition (null =
  undecided, not "answered with nothing") and the superseded history.
- `GET /api/v1/enquiries` exports the whole corpus (manager/owner — every word
  the tenant's customers wrote); counted before loading and refused with 413
  past 50,000 lines rather than truncated ("a truncated corpus is a benchmark
  run against a prefix").

**Branches.** Empty text / unknown channel → 400 CaptureRefusal · missing or
cross-tenant line → one uniform 404 · unknown disposition → 400.

### 8.7 Decision outcome tracker (API-only)

`GET /api/v1/outcomes` — the decision cards' afterlife, with no frontend
consumer today. Every accepted decision's outcome snapshot is evaluated fresh
on read (never stored, so a late re-sync changes the answer): PENDING (horizon
not elapsed — asserts nothing) · REALISED (the delta is a measurement) ·
UNKNOWN (names exactly what evidence is missing, never a zero). A typo'd
status filter is a 400 naming the valid values — silently matching nothing
would read as "no outcomes". Salesperson rows are filtered to their own
decisions with restricted metrics recursively redacted. Plan-gated with the
queue it measures.

### 8.8 Attribution detection on sync (system)

Every completed sync run ends with attribution detection — ungated by plan
(detection keeps running for lapsed orgs; *reading* past the trial is what the
plan restores). Detectors run over rows the desk already wrote; events upsert
on a stable key so double-counting is structurally impossible; a missing
operand yields no event; a detection failure is logged and never fails the
sync.
---

## 9. Governance: settings, approvals, identity, trust

### 9.1 Owner manages members and roles (`#/settings`)

**Trigger.** "People and roles" — managers see it read-only (`can_manage`
comes from the server's users response, deliberately not the client mirror);
every mutation is owner-only; a salesperson gets only the account panels and
no org fetch is even attempted.
**Path.**
1. `GET /api/v1/admin/users` + `GET /api/v1/admin/policy` load in parallel.
2. Add a member (email / name / role) → `POST /api/v1/admin/users`; the
   temporary password is shown **once** ("stored only as a hash… asked to
   change it at first sign-in").
3. Grid actions per member: change role (inline select, writes on change),
   deactivate/reactivate (the login, everywhere), remove/reinstate (this
   workspace's membership only — the person's other workspaces are untouched),
   reset password (new temp shown once; every session that account had open is
   retired). The owner's own row is read-only with a "you" chip and no
   actions.

**Branches.** Email exists anywhere on the platform → 409 (no silent
cross-tenant attach) · changing own role → 400, even as owner · anything that
would leave the org without an active owner → 409 · self-deactivation /
self-removal → 400 · foreign or unknown user id → uniform 404 · a removed
member's next request stops resolving → their session dies (401), login and
other workspaces untouched.
**Ends.** Member added (temp password handed over out-of-band) · changed ·
refused with the specific sentence · removed.

### 9.2 Owner edits the approval policy

Five labelled toggles, each writing immediately (`PATCH /api/v1/admin/policy`):
require approval for quotes · below-cost requires owner · require approval
below the review floor · allow self-approval · escalation creates approval.
Managers see the toggles disabled ("a manager who could widen their own
authority would not have any"). The first-ever read creates the policy row
with enforcement **on** by default.

Under them, **ERP fields shown to sales** lists every custom field the ERP puts
on its own quotes, with how many quotes carry it and one value. Each is off
until an owner switches it on (`PUT /api/v1/admin/erp-fields`): one of them may
hold a cost, and its name does not say so. Managers and owners always see all of
them on the quote; a salesperson sees the branch and the ones switched on.

At the top of the same screen, **Company** holds the time zone, the country, and
the name and rate of the sales tax (`PUT /api/v1/admin/company`, all four at
once). Managers read them. The time zone decides which day, month and year an
order falls in; figures already computed move at the next sync. The country is
what the statutory screens gate on. The tax applies to a quote line the books
hold no rate for. A company that has set none falls back on `SALES_TAX_RATE`
where whoever runs the installation set it; otherwise an Indian one, by its
country or by keeping its books in rupees, gets 18% GST, and any other gets no
tax and a note saying so on every quote it is missing from. The currency is
shown and cannot be changed: every stored amount is in it. A check on a
connection fills in the time zone and country the ERP reports where nobody has
set them, and never replaces one.

### 9.3 Owner edits the margin policy (versioned)

**Path.**
1. The section shows the version in force (`ci_…` content hash) and
   last-edited time. Fields are typed by kind — ratio (typed 24, sent 0.24),
   money, days, flags as switches, band edges, per-family target rows,
   retained-PAT rows per entity — each showing default/overridden with a
   per-field reset.
2. Validation runs per keystroke; the floor ladder (approval ≤ review ≤
   target) flips to a red explanation when inverted; Save stays disabled while
   any problem exists.
3. **Backtest before saving**: "See what this would have done" replays every
   recorded quote line against the draft floors
   (`GET /api/v1/admin/margin-policy/backtest`) — newly-gated lines, revenue
   affected, no-longer-gated count, and the unjudgeable no-cost lines beside
   the findings, never below them. Nothing is saved. The endpoint is
   owner-only **by arithmetic**: shortfall plus a caller-supplied margin gives
   cost in closed form.
4. Save sends a sparse PATCH (`PATCH /api/v1/admin/margin-policy`); the server
   validates the *whole* combined policy, mints a new version, and answers
   with the honest consequence, shown verbatim: "Existing metrics keep the
   version they were computed with until the next recompute."

**Branches.** Combined policy invalid → 400 with the rule broken · nothing
changed → short-circuited · manager → all inputs disabled, no backtest ·
the fixed analysis internals are read-only for everyone, deliberately.
**Ends.** New version minted (old rows keep their stamp) · refused · discarded
· backtest read and abandoned.

### 9.4 Approvals — requester side (usually SALES)

**Trigger.** A quote line crossed a policy boundary; the ask is raised from
the Quote Builder (§7.7).
**Path.** On `#/approvals` the salesperson sees **only their own requests**,
projected: economics omitted entirely, authority collapsed to one fixed
"APPROVAL_REQUIRED", title and reason to fixed sentences — so no field flips
at `proposed_price == unit_cost` and cost cannot be bisected. Their one action
on an open request is **Withdraw**. The quote's send button pre-reads the same
gate the send enforces (`GET /api/v1/approvals/quotes/{id}/gate`). After
CHANGES_REQUESTED, re-pricing and asking again **reuses the same request**
(back to PENDING, thread appends RESUBMITTED) — no duplicate queue items.
A line that changes *after* it was asked about — price lowered, quantity or
item changed, a cost typed — stops reading "waiting" and offers to ask again:
the answer on its way is about the line as it was (`waiting_line_ids` on the
gate).
**Branches.** Within policy at raise time → 400, nothing created · re-priced
back within policy, or a manager records the cost nobody had → the open request
auto-withdraws ("no longer required") ·
approval granted then price lowered, quantity or item changed, or cost risen →
the gate re-blocks ("price changed since approval" — an approval is for a price
on a quantity of an item, not for a line) · the desk types a different cost →
re-blocks whatever the figure, because lapsing only above the cost on record
would say what that cost is · opening someone else's
request → 403; foreign org → 404 · withdrawing someone else's → 403.
**Ends.** APPROVED (gate opens at that price) · REJECTED with note ·
CHANGES_REQUESTED (resubmit) · WITHDRAWN (by hand or automatically) · refused
at raise.

### 9.5 Approvals — approver side (manager/owner)

**Trigger.** The error-coloured nav badge counts `pending_for_me` — computed
through the **same** refusal predicate as the card buttons, so it never counts
work the viewer cannot decide.
**Path.** The queue shows what this role can decide (a manager's list excludes
owner-authority requests except their own; the owner sees everything). Each
card renders the full subject for approvers — quoted price, effective cost,
margin (red when below cost), line value, the requester's reason, the
append-only thread. Three actions over one note box: **Approve** (a written
rationale is required when an owner signs below cost), **Ask for a different
price** (note required), **Reject** (note required) →
`POST /api/v1/approvals/{id}/decide`. Every decision appends to the tenant's
hash-chained audit log — who, when, rationale given, never the price. Deciding
a DECISION_ESCALATION writes back into the decisions queue: APPROVED →
ACTIONED (with outcome capture), REJECTED → DISMISSED, CHANGES_REQUESTED →
back to OPEN.
**Branches.** Below-cost as a manager, or own request with self-approval off →
no buttons; the server's sentence renders instead · empty note where required
→ 400 · already decided → 409 · authority too low → 403 · self-approval
allowed by policy → a manager may decide their own manager-authority request ·
empty queue → "Nothing waiting."
**Ends.** APPROVED · REJECTED · CHANGES_REQUESTED · refusal, card unchanged ·
queue left untouched.

### 9.6 AI settings: bring-your-own-key (owner)

**Trigger.** Settings "AI layer" (owner-only; every `/api/v1/ai/*` route is
`require_owner`).
**Path.** Readiness + 7-day telemetry cards ("configuration is a claim,
telemetry is the fact" — the Live chip turns "calls failing" on real
failures). Per provider (Anthropic, OpenAI, Google, OpenRouter): save/rotate a
key (`PUT /api/v1/ai/providers/{p}` — write-only; plaintext never returns,
only a last-4 hint), **Test** (`POST …/test` — one live fixed-word ping;
"the key is saved" and "the key works" are different facts; both outcomes are
audited), choose which provider runs the layer (`PUT /api/v1/ai/active`;
empty restores the deployment default), and **Remove** — a two-click arm that
warns removal is irreversible and, when the provider is active, that decisions
fall back to the deployment default.
**Branches.** Unknown provider → 404 · test with no key anywhere → 400 ·
choosing an unusable provider → 400 · non-owner → the section is not rendered
and the server would 403.
**Ends.** Key saved/rotated · tested ok/failed (audited either way) · provider
switched · key removed (irreversible) · refused.

### 9.7 Identity review: cross-connector linking (`#/identity`)

**Trigger.** Nav (manager/owner). Suggestions are produced by syncs when an
exact GSTIN (customers) or SKU (items) — or last-resort name — matches across
connectors and auto-link is off.
**Path.**
1. Two kind tabs (Customers / Items) × two views (To review / All).
2. **Auto-link policy** per kind (owner): on = exact matches link without
   asking — "unrecoverable when the match was a group trading under one
   registration"; NAME-strategy matches are **never** auto-linked regardless.
3. A suggestion card shows the just-imported record beside the existing
   identity with the evidence string (evidence, not a score; name matches
   carry a "weaker evidence" chip). Owner: **Link** (records linked — nothing
   merged or copied) or **Keep separate** (recorded; the pair is never
   re-proposed). A manager sees "An owner decides these."
4. All-identities view: search, "seen in more than one system" filter; each
   identity lists its connector records with provenance. Owner: rename,
   or **Unlink** a record onto its own fresh identity (hidden when it is the
   only record).

Separately — and deliberately one function — `confirm_proposed_identity` in
`identity/service.py` is the single gate for *confirmed code mappings*
(asserted identity), reached from the Quote Builder and the public resolution
API (§7.4, §10.3); this screen never touches it.
**Branches.** Empty review queue → three distinct empties (nothing imported /
everything keyed and distinct / N records unkeyable so name matching covers
them) · already decided / unknown suggestion → 400 · retired identity or bad
refs → 400 · a salesperson's typed URL → every fetch 403s (the server is the
gate) · manual link by id exists API-only (`POST /identity/{kind}/link`).
**Ends.** Linked (margins roll up across connectors) · kept separate (never
re-proposed) · unlinked / renamed · auto-link toggled · refused.

### 9.8 Trust surface (`#/trust`, owner only)

**Path.** Four parallel reads (skipped entirely for a non-owner — no four 403s
in the console):
- **Disclosure**: what reaches a model — served from the same constants the
  outbound payload checker enforces, so statement and behaviour cannot drift.
- **Payload check**: 0 payloads → "Nothing has been sent yet"; all clean →
  "N checked, none flagged"; any flagged → an error naming each ("a defect,
  not a statistic"). `?reveal=true` decrypts the actual sent text for its
  owner.
- **Access log**: every break-glass grant (with the stated reason), each use,
  each revocation — unfilterable and unsuppressable by design; the empty state
  is "the log itself saying so, not an absence of logging." (Break-glass has
  no tenant-facing write surface — granting is vendor-side; this read is the
  owner's window.)
- **Export**: `GET /api/v1/trust/export` builds `pie-portal-export.json` in
  the browser — including the cross-connector identity graph, deliberately:
  "an export without it would quietly be the export that keeps you."
- **Erasure** — the only irreversible action in the application. Stage 1 states
  exactly what dies (everything under the tenant data key, in every backup
  too) and what survives in plaintext; stage 2 requires typing the org id
  exactly plus a ≥10-char reason. `POST /api/v1/trust/erasure` destroys the
  key and returns a **signed receipt** (re-verified on every later read)
  attesting both halves. It also switches the connections to the books off: no
  sync starts again, by hand or on the schedule, and one already running stops
  at its next step, because a pull would read the names back in. Idempotent — a second call returns the existing
  status; an id mismatch → 400 with nothing changed. A receipt whose
  `key_destroyed` is false renders "that is a defect — report it."

**Ends.** Read and leave · export saved · erased (the panel permanently
becomes the receipt) · refused/abandoned · error with retry (never dressed as
"nothing to see").

### 9.9 Audit chain verification (API-only, owner)

`GET /api/v1/trust/audit` (entries + a verdict computed over the **whole**
chain, not the returned page), `…/audit/verify` (the pollable check — reports
the first break or a clean bill), `…/audit/export` (JSON or CSV carrying every
signed field so a third party can recompute the hashes without the vendor).
Owner-only is load-bearing: the chain carries margin-policy transitions, and a
per-role filtered chain would not verify. Besides sign-ins, approvals and API
keys it records every edit to the margin and approval policies
(`POLICY_CHANGED`, both sides of each field), who was given access and what
changed about it (`MEMBER_ADDED`, `MEMBER_CHANGED`), a password reset
(`PASSWORD_RESET`, never the password), a change to where the company is or what
tax it charges (`COMPANY_CHANGED`) and an erasure (`ORGANIZATION_ERASED`).
**Ends.** Clean verdict · a named first break (an incident) · export
downloaded · 403 for any non-owner.
---

## 10. Machine users and operations

### 10.1 Owner mints and revokes an API key

There is **no screen** for resolution API keys — the flow runs over HTTP with
an owner session token (`docs/resolution-api.md`, "Getting a key"); a key
cannot mint another key by design.
**Path.** `POST /api/v1/api-keys {name?, role?, rate_limit_per_minute?}` —
role defaults to SALESPERSON (the narrowest, never the creator's); the 201
response carries the full secret (`pie_<key_id>_<secret>`) **once** ("stored
as a hash and cannot be shown again"). `GET /api/v1/api-keys` lists hint,
role, rate limit, last-used — never a secret. `DELETE /api/v1/api-keys/{id}`
revokes, idempotently. All three audited.
**Branches.** Non-owner → 403 · unknown/foreign key on revoke → one 404 ·
rate limit outside 0–6000 → 422.

### 10.2 API client resolves a line (`POST /api/v1/resolve`)

**Trigger.** A machine holding a `pie_` key sends one line of enquiry text
(≤512 chars — a whole document is refused with advice to split). The contract
itself is public: `GET /api/v1/resolve/openapi.json` is served without
authentication ("a contract you need a credential to read is not published").
**Path.**
1. Credential as `Authorization: Bearer pie_…` or `X-API-Key` (one door, two
   handles). The key resolves to an **ordinary Principal** with the key's
   role, so cost withholding and the APPROVAL_REQUIRED substitution reach
   machine callers through the exact code path a browser session uses. Every
   response carries `X-RateLimit-*` headers.
2. The same engine path as the Quote Builder: org equivalence bands, confirmed
   mappings, customer identity scope — any setup load failure degrades to
   packaged defaults, never fails the request.
3. One document shape always. `RESOLVED`: the chosen record with per-attribute
   provenance and spans, ranked alternatives, relationship
   (EXACT/TECH/COMPAT/POSSIBLE under this org's bands), and an
   `identity_proposal` when confirmable. `ABSTAINED` with five named reasons:
   **NO_MATCH** (evidence — record the gap) · **AMBIGUOUS** (choose from the
   ranked alternatives) · **NEEDS_CONFIRMATION** (the only abstention with an
   action: go to `/resolve/confirm`) — all 200 with
   `is_evidence_about_the_input: true`; **CATALOGUE_UNAVAILABLE** and
   **ENGINE_ERROR** → 503, explicitly *not* evidence about the item, so a
   transport failure is never written into master data as "no such product".
4. With a `proposed_price`, a commercial block is assessed — one line, one
   price, today (no `as_of`, no batch, no multi-price: the walk-guard surface
   does not exist here) and projected by the key's role; `customer_ref` is
   visibility-scoped and degrades silently to unscoped; the item-master cost
   fallback is deliberately absent, so a costless product answers
   NO_COST_BASIS at every price.

**Branches.** No credential → 401 with `WWW-Authenticate` · malformed /
unknown / wrong-secret / revoked → **one uniform** 401 "Invalid or revoked API
key" · >10 failed attempts on a key id per minute → that id is refused for the
window *even with the right secret* (mint a new key rather than retry) ·
allowance spent → 429 with `Retry-After: 60` (in-process counters — a speed
bump against price-bisection sweeps, not a metered quota) · empty/oversized
text → 422.
**Ends.** 200 RESOLVED (± commercial ± proposal) · 200 ABSTAINED
NO_MATCH/AMBIGUOUS/NEEDS_CONFIRMATION · 503 (retry, record nothing) · 401 ·
429 · 422.

### 10.3 API client confirms a customer's code (`POST /api/v1/resolve/confirm`)

**Trigger.** A previous resolve answered NEEDS_CONFIRMATION with an
`identity_proposal`.
**Path.** Body: the same text, `customer_ref` (required — a mapping needs a
customer to scope to), `record_id`. The line is **re-resolved server-side** (a
caller cannot name its own proposal) and passed through the same
`confirm_proposed_identity` gate as the Quote Builder. Success:
`recorded: true` — that customer's code resolves authoritatively from now on.
**Branches.** Every refusal — no identity scope, no proposal, or a different
record (including one legitimately picked off `alternatives`: that is a
substitution on one quote, and filing it would make an approximate match exact
by storage) — answers **200 `recorded: false` with one uniform reason**: a
status distinguishing "not the proposal" from "no proposal" would confirm half
a guess. Auth/rate/validation errors as in §10.2.

### 10.4 Operator: health diagnosis (`GET /api/health`)

Public, checked live on every poll (with a 30-second cache per revision), so
migrating a running deployment goes green without a restart. The body carries
the migration state, pending revisions, and a one-sentence schema gap. The
states and their fixes:

| State | Meaning | The fix |
|---|---|---|
| `CURRENT` (200) | At head, no gap | Not a migration problem — look elsewhere |
| `EMPTY` (503) | No tables | `alembic upgrade head` |
| `UNSTAMPED` (503) | Built outside Alembic | Stamp only if genuinely current; else drop and migrate |
| `BEHIND` (503) | Older than head | `alembic upgrade head` — the one case it fixes |
| `UNKNOWN_REV` (503) | A revision this code does not have | Deploy the owning code. **Do not upgrade** |
| current-but-gapped (503) | Hand-edited schema under an unchanged stamp | Named tables/columns + the command |

Database unreachable → 503 with the exception type. Without a running app the
same diagnosis is `python3 -c "…inspect_database(engine).summary"`.
`GET /api/v1/internal/health` is the simpler liveness sibling (SELECT 1 +
source mode; no migration awareness).

### 10.5 Operator: bootstrap (`python -m app.bootstrap`)

**Path.** Ensure the data dir → inspect state → `alembic upgrade head` (the
only thing permitted to create this schema) → seed org/users → the
demo-dataset decision → threshold-registry backfill (idempotent) → print the
report. Also runs non-fatally inside app startup in dev (`AUTO_BOOTSTRAP=1`);
production never auto-migrates or auto-seeds, fails boot on default secrets,
and disables `/docs` and the app-wide OpenAPI (the resolution router's own
contract stays public).
**Branches.** UNSTAMPED but exactly matching the models → `stamp head` with a
warning · UNSTAMPED and mismatched → a refusal naming the incomplete tables
("back up, drop, migrate empty — a wrong stamp is worse") · production → demo
refused · live Zoho source → demo disabled · demo seeding failure → logged,
never fatal · startup bootstrap failure → the app still starts degraded and
`/api/health` reports honestly.

### 10.6 Monitoring: Prometheus scrape

`GET /api/v1/internal/observability/prometheus`, authorised by a static scrape
token compared as bytes (`hmac.compare_digest`; the empty-token guard runs
first) — unset and wrong tokens are indistinguishable 401s, and the token is
accepted on no other route. The response is one worker's in-memory counters
(worker-labelled; counters sum across workers, percentiles do not), touches no
database, and exposes no cost/price/customer/tenant series.

### 10.7 Operator/manager: observability and the queue

`GET /api/v1/internal/observability/*` (dashboard, health, capacity, metrics,
api-performance, database, jobs, syncs, tenants, caches — manager/owner):
jobs/syncs read persisted run rows (cold heartbeats reported as *stalled*;
uncomputable throughput is null with a basis, never a lying zero); the
in-process facets state their one-worker scope in the payload. The dashboard
React component exists but **no route mounts it** in the current build — the
surface is API-first. Queue work: `GET /api/v1/internal/queue` (dispatch mode,
scheduler lease holder, worker liveness, depth, dead letters),
`GET /queue/{id}` (one message with payload; foreign tenant → 404),
`POST /queue/{id}/retry` (owner; 409 unless DEAD_LETTER — retrying a live
message would mean two workers on one job). Owner-only analytics:
`ai-metrics`, `detector-outcomes`, `queue-adoption` (value-at-risk is cost
information), `ai-readiness`. The adjacent paid triggers
(`POST /internal/detectors/run`, `/internal/decisions/generate`) are
plan-gated per endpoint.

### 10.8 Endpoints with no frontend consumer (API-only today)

`/api/v1/outcomes` · `/api/v1/enquiries*` (beyond the intake side-capture) ·
`/api/v1/trust/audit*` · `/api/v1/api-keys` · `/insight/capital` ·
`/insight/pass-through` · `/insight/customer-financing` ·
`/insight/entity-routing` · `/insight/wallet/{id}` · `POST /insight/tenders` ·
`PUT /insight/msme-status` · `/internal/observability/*` (the dashboard
component is unmounted) · the legacy single-connection endpoints under
`/api/v1/data/connection` and credential sharing under
`/api/v1/data/credentials/{id}/share`. Legacy unversioned prefixes
(`/api/quotes`, `/api/attribution`) answer 307 redirects to `/api/v1/…` — a
deploy aid for stale tabs, not for integrators.

---

## 11. Cross-cutting behaviours

These hold on every flow above and are easy to miss reading any one of them:

- **One auth-loss path.** Every 401 anywhere funnels through one handler:
  forget the local session, capture the path, sign-in card with "Your session
  expired", return to the captured path after. Tabs agree via the `storage`
  event.
- **Role projection is server-side omission.** A salesperson's payloads *lack*
  cost/margin fields, below-floor counts, supplier halves, and any rule whose
  boundary is cost (replaced by one fixed APPROVAL_REQUIRED). The client
  ability mirror only decides what is *offered* — a nav item that would always
  403 is absent, never broken.
- **Anti-enumeration.** Foreign and absent ids answer identically (quotes,
  sessions, users, organizations, sync runs, queue messages, enquiry lines,
  API keys); login failures are one sentence; the resolve-confirm refusal is
  deliberately uninformative.
- **Empty is an answer.** Every insight panel renders the server's own empty
  reason verbatim; "no cost on record" is UNKNOWN or a named refusal, never a
  benign default; a measured zero is distinguished from unmeasured everywhere
  (attribution verdict, GMROI reason chips, retrospective's suppressed counts,
  win-rate floors); "none recorded" is never rendered as ₹0.
- **Undo semantics, in one place.** Decision actions: 9-second snackbar undo
  (REOPEN, audited). Quote outcomes: deliberately no undo. Credit limits /
  vendor terms / targets / item placements: undo by *clearing*, which is
  distinct from zero. Temporary passwords and API-key secrets: shown once,
  never recoverable. BYOK keys: removal irreversible. Identity links:
  reversible (unlink); rejections permanent-by-memory. Approvals: decided is
  decided (409) — re-raise instead. Erasure: irreversible by construction, in
  every backup.
- **Deterministic vs interpreted.** Every number on every screen was computed
  in `commercial/` or `signals/` and stamped with a thresholds version; the AI
  layer phrases and recommends but never computes one, and its four visible
  states (OK / DEGRADED / FAILED / SUPPRESSED) are documented on `#/states`.
- **Plan vs role.** Plan gates (the `intelligence` feature) decide *which
  surfaces exist*; role gates decide *what is in the payload*. They are never
  interchanged: cost non-disclosure is always a role rule.
---

## Appendix: endpoint inventory

Every HTTP endpoint reachable in the flows above, deduplicated. Guard column:
the effective server-side gate (plan gates noted as +plan; role projection on
shared endpoints is described in the flows). Scoped to the flows on purpose, so
it is smaller than the mounted route table: FastAPI's own `/docs`, `/redoc` and
`/openapi.json`, and the legacy `/api/quotes` and `/api/attribution` catch-all
shims, are mounted but are not flows and are not listed here.

| Method | Path | Guard | Purpose |
|---|---|---|---|
| GET | `/api/health` | public | Live migration state (EMPTY/UNSTAMPED/BEHIND/UNKNOWN_REV/CURRENT) + schema-gap check + db dialect/pool; 200 healthy, 503 otherwise with the named fix |
| GET | `/api/v1/accounts` | signed-in | Customer-account directory (identity, assignment, operational trade figures; no cost/margin) — note: business accounts, not user accounts |
| GET | `/api/v1/accounts/{customer_id}/items` | signed-in | Items this customer bought, for pickers (identity only) |
| PATCH | `/api/v1/admin/margin-policy` | owner | Sparse edit of EDITABLE margin-policy fields (+clear list to reset overrides); validated as a whole; mints a new threshold version and returns the… |
| GET | `/api/v1/admin/margin-policy/backtest` | owner | Read-only replay of every recorded quote line against a variant approval/review floor before saving it; reports newly-gated, no-longer-gated,… |
| POST | `/api/v1/admin/me/password` | signed-in | Change own password with current-password proof; revokes ALL sessions and returns a fresh token+cookie so the caller stays signed in |
| GET | `/api/v1/admin/policy` | manager/owner | Approval policy toggles + full margin policy description (fields, versions, defaults) + fixed analysis internals; can_manage flags owner |
| PATCH | `/api/v1/admin/policy` | owner | Toggle the six policy flags (require_approval_for_quotes, below_cost_requires_owner, require_approval_below_review_floor, managers_may_edit_any_quote,… |
| GET | `/api/v1/admin/quote-fields` | manager+ | The organization's quote-level field definitions, kinds, and whether the caller may edit them |
| PUT | `/api/v1/admin/quote-fields` | owner | Replace the field list in order; a field left out is hidden, never deleted; 400 names a definition that cannot be rendered |
| GET | `/api/v1/admin/company` | manager+ | The company's currency, time zone, country and sales tax, null where nobody has said, and the zone its days are measured in now |
| PUT | `/api/v1/admin/company` | owner | Replace time zone, country and sales tax together; 400 names the one that cannot be kept; audited COMPANY_CHANGED |
| GET | `/api/v1/admin/erp-fields` | manager+ | The custom fields the ERP puts on its own quotes, with how many quotes carry each, one value, and whether a salesperson is shown it |
| PUT | `/api/v1/admin/erp-fields` | owner | Say which of them a salesperson is shown; 400 names a field no quote carries; audited ERP_FIELDS_SHOWN |
| GET | `/api/v1/admin/users` | manager/owner | List all members of the org (ended memberships included, greyed in UI); returns roles list and can_manage (true only for OWNER) |
| POST | `/api/v1/admin/users` | owner | Add a member: create identity (409 if email exists anywhere) + membership; temporary password returned exactly once; must_change_password set |
| PATCH | `/api/v1/admin/users/{user_id}` | owner | Change name/role/active(login)/member(this-org membership); refuses self role-change, self-deactivation, self-removal, and orphaning the last active… |
| POST | `/api/v1/admin/users/{user_id}/reset-password` | owner | Issue a new temporary password (returned once), set must_change_password, end any wait for failed sign-ins, and retire the account's existing sessions via password_changed_at |
| PUT | `/api/v1/ai/active` | owner | Choose which provider runs the AI layer; empty string restores the deployment default; 400 if unusable |
| GET | `/api/v1/ai/providers` | owner | BYOK view: active choice, environment provider, per-provider key-on-file/last-4 hint/model/env-key-present; plaintext key never returned |
| PUT | `/api/v1/ai/providers/{provider}` | owner | Save/rotate an org API key (encrypted, write-only) and optional model; 404 unknown provider |
| DELETE | `/api/v1/ai/providers/{provider}` | owner | Remove the org key (irreversible — nothing to restore from); 404 if none on file |
| POST | `/api/v1/ai/providers/{provider}/test` | owner | One live fixed-word ping with the stored (or environment) key; ok/failed + provider detail; audited on both outcomes (AI_CALL/CONNECTION_TEST); 400… |
| GET | `/api/v1/api-keys` | owner | List this org's API keys - 4-char hint, role, rate limit, last_used_at; never a secret |
| POST | `/api/v1/api-keys` | owner | Mint a key (201); secret returned once; role defaults SALESPERSON, rate limit defaults 60/min (0=unlimited, max 6000); audited API_KEY_CREATED |
| DELETE | `/api/v1/api-keys/{key_id}` | owner | Revoke a key (idempotent); unknown and foreign ids are one 404; audited API_KEY_REVOKED |
| GET | `/api/v1/approvals` | signed-in | The approval queue: salesperson = own requests (subject/economics stripped, authority collapsed to APPROVAL_REQUIRED); manager = manager-authority +… |
| POST | `/api/v1/approvals/quote-line` | signed-in | Raise sign-off for one quote line at its current price; server re-derives economics; 400 if within policy; reuses/reopens an existing open request… |
| GET | `/api/v1/approvals/quotes/{quote_id}/gate` | signed-in | Read-only window onto the send gate: can_submit, blocked_reason, outcome status, this quote's approval requests, approval policy flag — same… |
| GET | `/api/v1/approvals/{request_id}` | signed-in | One request with role-projected fields |
| POST | `/api/v1/approvals/{request_id}/decide` | manager/owner per approvals.decide autho | APPROVED/REJECTED/CHANGES_REQUESTED/WITHDRAWN with note; approving below-cost requires a written rationale (400 RationaleRequired); appends to… |
| GET | `/api/v1/attribution/evaluation` | owner | 30-day report: trial vs pre-trial baseline; optional pie_cost query (ge=0) — omitted, roi is null and roi_is_unknown true (render UNKNOWN, never 0x) |
| GET | `/api/v1/attribution/events` | manager/owner | The value ledger, filterable by validated event_type/value_class (400 on unknown), paged (default 100, max 500); each row carries basis operands and… |
| GET | `/api/v1/attribution/rollup` | owner | Value month by month over months=1..36 (default 12) with optional monthly_cost rate; ROI refused (unknown) when any complete month is unmeasured;… |
| GET | `/api/v1/attribution/summary` | manager/owner | The What-PIE-Changed headline for the measured window: ATTRIBUTED alone, POTENTIAL/REALIZED apart, evidence gaps, empty_reason sentence |
| POST | `/api/v1/auth/login` | public | Password sign-in; uniform 401 message, constant-cost PBKDF2 (sentinel hash), exponential throttle after 5 failures (429), lands in a… |
| POST | `/api/v1/auth/logout` | signed-in | Revoke THIS server session, audit SESSION_ENDED, clear cookie |
| POST | `/api/v1/auth/logout-all` | signed-in | Revoke every session for the account including this one; returns count ended |
| GET | `/api/v1/auth/me` | signed-in | Who the cookie belongs to — rebuilds the client session on boot (token field deliberately empty) |
| GET | `/api/v1/auth/sessions` | signed-in | The account's live sessions (device, issued, last seen, current flag) for the Settings sessions list |
| DELETE | `/api/v1/auth/sessions/{session_id}` | signed-in | End one named session ('sign out that other laptop') |
| GET | `/api/v1/commercial/customers/{customer_id}/items/{product_id}` | manager/owner | Customer×Item drill-down: headline, deterministic diagnosis, series, peers, volume periods, transaction evidence; recomputed live under current… |
| GET | `/api/v1/commercial/customers/{customer_id}/portfolio` | manager/owner | Customer's items ranked by economic materiality; thresholds_version(s) the rows carry |
| POST | `/api/v1/commercial/recompute` | manager/owner | Rebuild derived metrics (optionally one customer; background=true refused 409 when no queue worker) |
| GET | `/api/v1/connections` | manager/owner | List connections (health, last sync, coverage, suggested since) + usable credentials + can_manage + pooling note |
| POST | `/api/v1/connections` | owner | Add a Zoho company — reuse a credential_id, or supply client id+secret with exactly one of `grant_code` (exchanged server-side before anything is stored) or `refresh_token`; checks the connection immediately |
| GET | `/api/v1/connections/catalog` | manager/owner | Connector catalog: Zoho entry + registry (netsuite, dynamics365, acumatica, prophet21, sagex3, sage100) with field specs, permissions, scope… |
| POST | `/api/v1/connections/erp` | owner | Connect one company of a registered ERP; validates values against the spec; checks immediately |
| POST | `/api/v1/connections/erp/discover` | owner | List companies a candidate ERP credential can see before anything is stored (dynamics365 only; SSRF-guarded) |
| GET | `/api/v1/connections/zoho/authorize` | owner | Start Zoho OAuth: record single-use hashed state (10-min TTL), return authorization_url; 503 when no app registered, 400 unknown data centre |
| GET | `/api/v1/connections/zoho/callback` | public | Zoho's redirect target: exchange code for tokens, store credential, redirect to /#/data?oauth=ok&handoff=… or oauth=error&reason=… |
| GET | `/api/v1/connections/zoho/pending/{handoff}` | owner | Claim a completed authorization → {credential_id, label}; flow then rejoins the manual reuse path |
| PATCH | `/api/v1/connections/{connection_id}` | owner | Rename or pause/resume (enabled) a connection |
| DELETE | `/api/v1/connections/{connection_id}` | owner | Remove a connection; already-synced rows deliberately stay |
| POST | `/api/v1/connections/{connection_id}/check` | owner | Live check: ping + per-scope probe (Zoho) or ping only (ERP); records result; fills org timezone/country and connection base_currency |
| POST | `/api/v1/connections/{connection_id}/rotate` | owner | Replace the Zoho grant: exactly one of `grant_code` (exchanged server-side) or `refresh_token`, optional client pair; re-checks immediately; names every other company on the same grant |
| POST | `/api/v1/connections/{connection_id}/rotate-erp` | owner | Replace a registered-connector credential (all fields); same shared-grant disclosure as /rotate |
| PUT | `/api/v1/data/auto-sync` | manager/owner | Set the automatic sync cadence (hours 0–168) on Organization.config |
| PUT | `/api/v1/data/connection` | owner | Legacy: connect/replace the org's Zoho credentials in one call; response pings, never echoes secrets |
| DELETE | `/api/v1/data/connection` | owner | Legacy: unlink the Zoho connection; read-model rows untouched |
| POST | `/api/v1/data/connection/use-credential` | owner | Legacy: point this org at a Zoho company using an existing grant |
| GET | `/api/v1/data/catalog/companies` | signed-in | Every connected company, each catalogue it keeps (one per manufacturer, with each price list's decoding config and state) and the union it resolves against, plus the rule sets a decoding config may name; readable by any signed-in user, because which catalogue answered a resolution is the same entitlement as knowing when the books last arrived |
| POST | `/api/v1/data/catalog/companies/{connection_id}/catalogues` | owner | Add a catalogue to a company — one per manufacturer it sells, named for it. Defines what the files and the build then belong to and decides nothing about decoding (each file brings its own config); refused with the reason when the name yields no key, the key is taken or the company is at its ceiling |
| PATCH | `/api/v1/data/catalog/companies/{connection_id}/catalogues/{catalogue_key}` | owner | Rename a catalogue; the key (its address on disk and in every corpus row) stays. A migrated catalogue arrives without a name and is shown under its key until it is given one |
| DELETE | `/api/v1/data/catalog/companies/{connection_id}/catalogues/{catalogue_key}` | owner | Stop a company resolving against one manufacturer's catalogue: its files are superseded (never deleted), its decoded output removed, and the union refreshed at once |
| POST | `/api/v1/data/catalog/companies/{connection_id}/catalogues/{catalogue_key}/corpus` | owner | Store one of the files this catalogue is built from — CSV or Excel, kept as a row rather than a file because the container filesystem is ephemeral; append-only, so an upload supersedes rather than overwrites and a catalogue already built keeps a real referent. Every upload starts as an unknown format: the file is analysed on its own (its columns, and every shipped rule set's parser counts over its first rows) and a decoding config is *proposed* beside it, never inherited from a default; nothing decodes it until the proposal is saved. `source_key` replaces that one file; without it, the catalogue's whole export is replaced |
| PUT | `/api/v1/data/catalog/companies/{connection_id}/catalogues/{catalogue_key}/sources/{source_key}/decoding` | owner | Save one file's decoding config — which of its columns hold the record id, description and grade, and what decodes it: either a shipped rule set or a decoder built for this file, never both. Re-reads the stored bytes and refuses columns the file lacks, a rule set the engine does not ship, or a decoder that does not survive a re-freeze, so a config that cannot build is never stored; a config naming neither is saved but the file waits, by name. A decoder arrives as the artifact a proposal returned plus the `bindings` and `decimal` a person chose — patterns are not editable through this |
| POST | `/api/v1/data/catalog/companies/{connection_id}/catalogues/{catalogue_key}/sources/{source_key}/propose-decoder` | owner | Read one stored file and propose a decoder built for it alone: its descriptions clustered into shapes, a pattern induced per shape and validated over every row, each captured group measured, and the groups the file's own text settles named. The rest come back with their evidence and the slots they could be. Proposes and returns; saves nothing |
| POST | `/api/v1/data/catalog/companies/{connection_id}/catalogues/{catalogue_key}/sources/{source_key}/analyze` | owner | Analyse one stored file again from its bytes: every shipped rule set over its first rows, the parser's own counts for each, and a fresh proposal beside the file. A saved config stays saved |
| DELETE | `/api/v1/data/catalog/companies/{connection_id}/catalogues/{catalogue_key}/sources/{source_key}` | owner | Stop building from one file. Superseded rather than deleted, and the built catalogue is left alone — it goes out of date, because rebuilding here would replace what a company resolves against as a side effect of tidying a file list |
| GET | `/api/v1/data/catalog/aliases` | manager, owner | What the system remembers for this organization's customers: every confirmed code (`kind: code`, resolves on its own) and every active phrase alias (`kind: phrase`, only offered) — the customer's words and the product a person quoted for them — newest first, with the customer named. Read by managers because it is the sales team's own vocabulary; retiring is an owner's act |
| DELETE | `/api/v1/data/catalog/aliases/{alias_id}` | owner | Forget one remembered phrase or confirmed code; a code is then asked about again. Deactivates and audits; never deletes, and answers 404 alike for another tenant's row and an already-retired one |
| GET | `/api/v1/data/catalog/retrieval-report` | manager, owner | How the suggestion layers are doing, counted from this organization's stored quotes: how many of a person's choices took a record found beneath the ranking, how many were typed in with nothing offered, and how much has been learned — with the thresholds the next investments wait on printed beside the numbers |
| POST | `/api/v1/data/catalog/companies/{connection_id}/catalogues/{catalogue_key}/build` | owner | Decode every file this catalogue holds, each through its own saved decoding config, merged after the parse and de-duplicated by part number (newest file wins, overlaps counted), then refresh the union the company resolves against (newest build wins a part number two catalogues both claim, counted). Refused by name when any file has no saved config — nothing decodes through a default. Synchronous — the response carries the finished result, so there is no job to poll |
| GET | `/api/v1/data/credentials` | owner | Every Zoho grant this org may connect through, with used_by and sharing info |
| GET | `/api/v1/data/credentials/{credential_id}/organizations` | owner | Live list of Zoho companies one grant reaches, marked already_connected (502 if Zoho rejects it) |
| POST | `/api/v1/data/credentials/{credential_id}/share` | owner | Full-replace which other organizations may connect through this grant |
| DELETE | `/api/v1/data/credentials/{credential_id}` | owner | Remove a sign-in nothing is connected through; 409 while any connection still uses it, 403 unless this org owns it |
| GET | `/api/v1/data/status` | signed-in | Connection state headline, auto_sync, last_sync run dict, per-company coverage, live sync state, read-model counts, can_sync/can_manage_connection. A salesperson's unresolved lines carry no quantity, value or supplier name |
| GET | `/api/v1/data/sync` | signed-in | Sync state for polling: active run(s), busy_connections, last, last_successful_at, can_start |
| POST | `/api/v1/data/sync` | manager/owner | Queue a pull (since/full/connection_id) → 202; returns the existing job instead of erroring on overlap; 503 if sync_runs schema is behind, 409 once the company has been erased |
| GET | `/api/v1/data/sync-runs/{sync_run_id}/log` | manager/owner | The run's own log page (after_seq cursor, problems_only filter, next_seq, note explaining an empty log) |
| GET | `/api/v1/data/sync-runs/{sync_run_id}/log.txt` | manager/owner | Whole log as a downloadable text file with header (status, error) |
| GET | `/api/v1/data/sync-runs/{sync_run_id}/skipped` | manager/owner | Every skipped row of one run (org-scoped; 404 across tenants) with completeness note |
| GET | `/api/v1/data/sync-runs/{sync_run_id}/skipped.csv` | manager/owner | Same rows as a server-built CSV (BOM'd; caveat row when incomplete) |
| GET | `/api/v1/decisions` | signed-in | Scoped decision queue; ?include_detail=true folds each card's role-projected detail in (detail failures marked detail_unavailable, never silently… |
| GET | `/api/v1/decisions/{decision_id}` | signed-in | One decision summary |
| POST | `/api/v1/decisions/{decision_id}/action` | signed-in | Record a human action: VIEW, ACT, OVERRIDE(+reason), DISMISS(+reason), ESCALATE (raises an approval request when policy says so), REOPEN (the undo) |
| GET | `/api/v1/decisions/{decision_id}/detail` | signed-in | Card detail: facts/impact/interpretation/actions/ranking |
| GET | `/api/v1/decisions/{decision_id}/trace` | signed-in | Decision → state → transitions → business event → ERP record chain; offset-paged newest-first; signal decisions return 'unavailable' text |
| GET | `/api/v1/demo` | public | Whether a demonstration workspace exists (yes/no only) |
| POST | `/api/v1/demo` | public | Sign a stranger into the read-only demo workspace (is_demo session; every unsafe method 403s) |
| GET | `/api/v1/enquiries` | manager/owner | Whole-tenant corpus export, raw text byte-intact with disposition histories; counted before load, 413 past the 50,000-line ceiling rather than… |
| POST | `/api/v1/enquiries` | signed-in | Capture one enquiry line verbatim (raw_text a bare str, no normalisation); 201, always appends; 400 CaptureRefusal for empty text or unknown channel |
| POST | `/api/v1/enquiries/documents` | signed-in | Store one document a customer sent (multipart) — received and retained, never read and never parsed; bytes are ciphertext under the tenant DEK; 201 |
| GET | `/api/v1/enquiries/documents` | signed-in | Every live document for the tenant, metadata only — never the bytes |
| GET | `/api/v1/enquiries/documents/{rfq_document_id}/content` | signed-in | The document itself, as an attachment download and never as a page; one uniform 404 for missing or cross-tenant |
| POST | `/api/v1/enquiries/documents/{rfq_document_id}/withdraw` | manager/owner | Withdraw a document — reads as absent afterwards but is not deleted; it changes what the record says, so not a salesperson's call |
| GET | `/api/v1/enquiries/channels` | signed-in | The two closed sets — InboundChannel and LineDisposition — published so no client hardcodes a copy |
| GET | `/api/v1/enquiries/{inbound_line_id}` | signed-in | One line, its live disposition (null = undecided) and the full superseded disposition history |
| POST | `/api/v1/enquiries/{inbound_line_id}/disposition` | signed-in | Decide or correct a line (supersede-not-mutate); returns written flag so re-runnable callers can tell a write from an idempotent no-op; 400 for… |
| GET | `/api/v1/entitlements` | signed-in | Plan, effective plan, trial view (incl. ended state with ended_reason), features map, loses_on_expiry, locked, pending_request |
| POST | `/api/v1/entitlements` | owner | Record a PlanChangeRequest (grants nothing; operator decides via CLI); 400 unknown plan, 409 same-plan or duplicate open request; returns whole… |
| GET | `/api/v1/groups` | signed-in | Every group of customers, vendors or items this reader may see, with member counts and the kinds; RESTRICTED groups absent for a salesperson |
| POST | `/api/v1/groups` | manager/owner | Draw a new, empty roster group; slug derived from the name when omitted; 422 on a taken slug or a name with no addressable form |
| GET | `/api/v1/groups/{entity_kind}/{slug}` | signed-in | One group with its roster resolved to names; 404 (never 403) for a group this reader may not see |
| PATCH | `/api/v1/groups/{entity_kind}/{slug}` | manager/owner | Rename, re-describe, restrict or archive; never a membership change, so it never moves the group's version |
| POST | `/api/v1/groups/{entity_kind}/{slug}/members` | manager/owner | Add entities and restamp; idempotent; 422 refuses the whole call on an id that is not this workspace's entity of that kind |
| DELETE | `/api/v1/groups/{entity_kind}/{slug}/members/{entity_id}` | manager/owner | Remove one entity and restamp; 404 when it was not a member |
| GET | `/api/v1/identity/settings/policy` | manager/owner | Auto-link flags per kind + can_manage + the explanatory note (declared before /{kind} so it is not swallowed as kind='settings') |
| PATCH | `/api/v1/identity/settings/policy` | owner | Toggle auto_link_customers / auto_link_items |
| GET | `/api/v1/identity/{kind}` | manager/owner | Active identities with their connector records, search q, linked_only filter, pending_suggestions count, can_manage |
| POST | `/api/v1/identity/{kind}/link` | owner | Manually attach a connector record to an identity with a reason; nothing merged or copied; 400 IdentityError on bad refs/retired identity |
| GET | `/api/v1/identity/{kind}/suggestions/pending` | manager/owner | Sync-found matches waiting for a person, each with its evidence string and strategy, plus review_coverage so an empty queue says which kind of empty… |
| POST | `/api/v1/identity/{kind}/suggestions/{suggestion_id}` | owner | Accept (link) or reject (keep separate, never re-proposed) a suggestion; 400 if already decided/unknown |
| POST | `/api/v1/identity/{kind}/unlink` | owner | Split a record onto its own fresh identity; record itself unchanged |
| GET | `/api/v1/identity/{kind}/{identity_id}` | manager/owner | One identity with records and full action history; foreign/unknown → 404 |
| PATCH | `/api/v1/identity/{kind}/{identity_id}` | owner | Rename (label) an identity; empty label reverts to the derived display name |
| PUT | `/api/v1/insight/account-owners` | manager/owner | Assign an account to a salesperson (overrides the Zoho-invoice fallback); its live alerts go with it |
| DELETE | `/api/v1/insight/account-owners/{customer_id}` | manager/owner | Withdraw an assignment (falls back to Zoho's salesperson) |
| GET | `/api/v1/insight/bonds` | signed-in | Bond scores, five facets, monthly frames for playback, unscored reasons |
| GET | `/api/v1/insight/cadence` | signed-in | Day-of-month order wheel + per-customer own-cycle overdue |
| GET | `/api/v1/insight/capital` | manager/owner | Capital employed (no frontend consumer found — API-only) |
| GET | `/api/v1/insight/cash-cycle` | manager/owner | CCC decomposition (DIO/DSO/DPO) per legal entity, gaps stated |
| GET | `/api/v1/insight/cashflow` | manager/owner | Committed cash by ISO week (CashJourney) |
| GET | `/api/v1/insight/catalogue` | manager/owner | Item-line placement queue (unplaced_only toggle), resolution sources, unplaced revenue share |
| PUT | `/api/v1/insight/catalogue/{product_id}` | manager/owner | Place an item in a line (override; survives re-sync) |
| DELETE | `/api/v1/insight/catalogue/{product_id}` | manager/owner | Reset an override back to automatic sources |
| GET | `/api/v1/insight/composition` | signed-in | Revenue mix / order flow small multiples with biggest-mover |
| GET | `/api/v1/insight/credit` | signed-in | Credit limits & exposure per account with owner assignment and status vocabulary |
| PUT | `/api/v1/insight/credit-limits` | manager/owner | Set a customer's credit limit |
| DELETE | `/api/v1/insight/credit-limits/{customer_id}` | manager/owner | Clear a credit limit (back to 'none recorded', not zero) |
| GET | `/api/v1/insight/customer-financing` | manager/owner | Customer financing view (no frontend consumer found — API-only) |
| GET | `/api/v1/insight/customers/{customer_id}/timeline` | signed-in | One account's monthly revenue/orders(/margin/days-to-pay — fields omitted per role/data) |
| GET | `/api/v1/insight/daily` | manager/owner | Morning read: freshness, Needs-you / At-risk / Committed(weeks) / Moved(date-range) tile bands with routes |
| GET | `/api/v1/insight/dependency` | signed-in | Both-ends dependency: principals (spend vs downstream revenue, targets) and customers (revenue vs receivables concentration) |
| GET | `/api/v1/insight/entity-routing` | manager/owner | Which-entity determinants per connected company, no recommendation (no frontend consumer found) |
| GET | `/api/v1/insight/gmroi` | manager/owner | GMROI per SKU and brand over the actually-covered window, with per-row refusal reasons |
| GET | `/api/v1/insight/journey` | signed-in | Monthly customer-state bands with per-band member lists and dormant customers |
| GET | `/api/v1/insight/landscape` | manager/owner | Quadrant scatter (customer×item or item; margin or momentum vertical) |
| GET | `/api/v1/insight/lost-revenue` | manager/owner | Lost revenue decomposed by cause incl. UNEXPLAINED bucket |
| GET | `/api/v1/insight/migration` | signed-in | Period-over-period size-band migration matrix with named movers |
| GET | `/api/v1/insight/mix` | signed-in | Customer × line/principal BUYS/LAPSED/NEVER grid with affinity; server-side company scope |
| GET | `/api/v1/insight/msme-capture-backlog` | manager/owner | Which suppliers are worth establishing status for, ranked |
| PUT | `/api/v1/insight/msme-status` | manager/owner | Record a supplier's established MSME position (no writer on the Statutory screen itself) |
| GET | `/api/v1/insight/msme-watchlist` | manager/owner | Bills near/past the MSME 45-day cliff, with basis and amount at risk |
| GET | `/api/v1/insight/opportunities` | manager/owner | Opportunity radar: money at stake × evidence confidence |
| GET | `/api/v1/insight/order-to-cash` | signed-in | Order→invoice→payment cycle by stage with unknown reasons and measurement rule |
| GET | `/api/v1/insight/pass-through` | manager/owner | Cost pass-through pricing view (no frontend consumer found — API-only) |
| GET | `/api/v1/insight/payables` | manager/owner | Same measurement from the payable side (vendors) |
| GET | `/api/v1/insight/payments` | signed-in | Receivable settlement behaviour: distribution, patterns, slowest payers, per-owner books |
| GET | `/api/v1/insight/quote-outcomes` | signed-in | Win/loss analysis: rates by customer/principal/product-line/month, loss-reason mix with reason_catalogue and owner mapping, decided quotes, awaiting… |
| GET | `/api/v1/insight/quote-pricing` | manager/owner | Losing vs winning median price per item/quantity band, margin on wins vs losses, gap vs the customer's own price history — the margin behind the… |
| GET | `/api/v1/insight/revenue-flow` | signed-in | Revenue waterfall buckets with top movers for drill |
| GET | `/api/v1/insight/schemes` | manager/owner | Target wall: progress vs pace, secured/at-stake scheme value, projection or refusal |
| GET | `/api/v1/insight/self-funding` | owner | Retained PAT vs revenue growth per entity; blocked until each entity's figure is confirmed and its sales are on file from the start of the earlier year |
| POST | `/api/v1/insight/simulate` | manager/owner | Run PRICE_CHANGE / MARGIN_FLOOR / CUSTOMER_RECOVERY scenario; deterministic, same inputs same answer |
| GET | `/api/v1/insight/simulate/scenarios` | manager/owner | Which scenarios can run, and which are blocked on data with reasons |
| GET | `/api/v1/insight/stock` | signed-in | Shelf: KPIs, server-defined filters, per-item drain/health/buyers, operational groups, unavailable list |
| GET | `/api/v1/insight/storyboard` | signed-in | Home briefing beats: what changed / why / where to go |
| GET | `/api/v1/insight/supply` | manager/owner | Supplier concentration, lead times/credit rates/price spreads where evidenced, open POs |
| GET | `/api/v1/insight/targets` | manager/owner | List principal targets |
| PUT | `/api/v1/insight/targets` | manager/owner | Create/update a principal target with scheme slabs |
| DELETE | `/api/v1/insight/targets/{target_id}` | manager/owner | Delete a target |
| POST | `/api/v1/insight/tenders` | manager/owner | Record a tender result observation (no frontend consumer found — API-only) |
| GET | `/api/v1/insight/quote-book` | signed-in | Every quote the connected ERP raised, newest first, with the ERP's own status word beside the WON/LOST/UNRECORDED the sync read off it; counts partition the book and a missing total is reported, never summed as zero. Salesperson narrowed to their own accounts, and sent the branch and only those custom fields an owner has switched on (Setup → Policy & people → ERP fields shown to sales) |
| GET | `/api/v1/insight/quote-book/{quote_ref}/lines` | signed-in | What was on one ERP quote, in the order the ERP wrote it; scoped through the book itself so a quote the reader may not see is a 404, and `lines_held` distinguishes a quote with no lines from one whose breakdown has not been pulled |
| GET | `/api/v1/insight/unrecorded-quotes` | signed-in | Ranked worklist of ERP quotes with no recorded outcome: three server-published groups (PAST_EXPIRY / EXPIRY_NOT_RECORDED / STILL_OPEN), totals over… |
| GET | `/api/v1/insight/vendor-terms` | manager/owner | Agreed payment terms beside Zoho's, with schedule shift |
| PUT | `/api/v1/insight/vendor-terms` | manager/owner | Record/replace one supplier's agreed term (days + basis + note) |
| DELETE | `/api/v1/insight/vendor-terms/{vendor_id}` | manager/owner | Clear an agreed term (back to ERP dates) |
| GET | `/api/v1/insight/wallet/{customer_id}` | signed-in | Share of wallet for one customer (no frontend consumer found — API-only) |
| GET | `/api/v1/insight/weather` | manager/owner | Weather fronts with band + drill_to destination |
| GET | `/api/v1/insight/withholding-crossings` | manager/owner | 194Q threshold crossings; silent until the org's turnover gate is confirmed in Settings |
| GET | `/api/v1/internal/ai-metrics` | owner | 7-day AI telemetry (calls, cost, latency, degraded/failed rates, failure reasons, health band) — feeds the AI layer panel |
| GET | `/api/v1/internal/ai-readiness` | owner | Which provider would really run, next-run call count and cost estimate — feeds the AI layer panel |
| GET | `/api/v1/internal/attribute-coverage` | owner | How much of this organization's catalogue carries decoded technical attributes, by source and field — the measure Phase 1 succeeds or fails on |
| POST | `/api/v1/internal/decisions/generate` | manager/owner +plan | Turn latest signals into persisted decisions via the AI layer |
| POST | `/api/v1/internal/demo-seed` | manager/owner | Seed the demo dataset and run the pipeline (dev/demo only) |
| GET | `/api/v1/internal/detector-outcomes` | owner | Per-detector signal volume vs what humans did with it (dismissal rates) |
| POST | `/api/v1/internal/detectors/run` | manager/owner +plan | Run the deterministic Signal Engine; 403 PlanRefused without the plan |
| GET | `/api/v1/internal/health` | public | Liveness: SELECT 1 + zoho_source; no migration awareness |
| GET | `/api/v1/internal/observability/api-performance` | manager/owner | This worker's API counters since process start (window_minutes parameter removed as a lie) |
| GET | `/api/v1/internal/observability/caches` | manager/owner | In-process cache stats for this replica |
| GET | `/api/v1/internal/observability/capacity` | manager/owner | Capacity analysis and safe headroom |
| GET | `/api/v1/internal/observability/dashboard` | manager/owner | Full ops dashboard payload: health, load, api, database, jobs, syncs, capacity, tenants (tenant scope reported as OWN_ORGANIZATION vs… |
| GET | `/api/v1/internal/observability/database` | manager/owner | Database performance/status metrics |
| GET | `/api/v1/internal/observability/health` | manager/owner | Component health statuses |
| GET | `/api/v1/internal/observability/jobs` | manager/owner | Background job status (the ERP sync is the only recorded kind, stated in job_kinds) |
| GET | `/api/v1/internal/observability/metrics` | manager/owner | One worker's raw metric counters, with scope/worker/composition fields stating how to combine workers |
| GET | `/api/v1/internal/observability/prometheus` | scrape token | Prometheus text exposition of one worker's process-level counters; no DB touch, no tenant or margin data |
| GET | `/api/v1/internal/observability/syncs` | manager/owner | ERP sync status: active by connection, 24h outcomes, throughput (null = unknown, never 0), issues |
| GET | `/api/v1/internal/observability/tenants` | manager/owner | Signal counts per organization with an honest scope field |
| GET | `/api/v1/internal/queue` | manager/owner | Org-scoped queue state: dispatch mode, scheduler lease holder, worker_running, depth, recent, dead_letters (payloads omitted) |
| GET | `/api/v1/internal/queue-adoption` | owner | Whether the decision queue is worked; per-user acceptance; includes cost-derived value-at-risk (hence owner-only) |
| GET | `/api/v1/internal/queue/{message_id}` | manager/owner | One queued message with its payload |
| POST | `/api/v1/internal/queue/{message_id}/retry` | owner | Requeue a dead-lettered message; 409 if not actually failed |
| POST | `/api/v1/internal/sync/zoho` | manager/owner | Legacy synchronous inline sync; returns the report in the response |
| GET | `/api/v1/internal/zoho/check` | manager/owner | Verify Zoho credentials without pulling data; distinguishes no-connection / wrong DC / bad token / invisible org |
| GET | `/api/v1/onboarding` | signed-in | Setup checklist: connect (required), history (required), policy, team — derived from real rows on every request, no stored flag |
| GET | `/api/v1/organizations` | signed-in | Workspaces this identity may open, with role in each, plus current — feeds the switcher |
| GET | `/api/v1/organizations/current` | signed-in | Current workspace identity: name, currency, timezone, country, caller's role |
| POST | `/api/v1/organizations/{organization_id}/switch` | signed-in | Open a NEW session against another workspace (old session untouched); returns token, org, name, role |
| GET | `/api/v1/outcomes` | signed-in | Every visible decision-outcome snapshot with its evaluation (PENDING/REALISED/UNKNOWN) computed on read; optional validated status_filter (400 on… |
| POST | `/api/v1/quote-diagnosis/assess` | signed-in | Diagnose each line against evidence that was knowable when the quote was written, and record it; a salesperson receives the operations card, a manager the owner report, and an account the reader may not see answers as a customer nobody knows; walk-guards: as_of ±90d, ≤200 lines |
| POST | `/api/v1/quote-diagnosis/erp-quote/{quote_ref}` | signed-in, narrowed to the accounts the reader holds | Diagnose a quote the ERP already issued, as of the day it was raised. Takes no lines and no date: both are read from the document, which is what lets it answer for quotes older than `/assess` will — a date a caller supplies is a date a caller can walk, and `erp_quotes` is written by the sync and by no endpoint. Records nothing; 404 rather than 403 on a quote the reader may not see |
| GET | `/api/v1/quote-diagnosis/quote/{quote_id}` | signed-in | The diagnosis in force for each line of a quote, read from the stored rows rather than recomputed |
| POST | `/api/v1/quote-diagnosis/{quote_diagnosis_id}/dismiss` | signed-in | Somebody read a card and judged it wrong: an append-only row carrying one of the seven reason codes; the diagnosis is untouched. 404 for a card on a quote the reader may not open |
| GET | `/api/v1/quote-diagnosis/reasons` | signed-in | The dismissal vocabulary, served rather than duplicated in TypeScript so the front end cannot offer a reason the service refuses |
| GET | `/api/v1/quote-diagnosis/evaluation` | managers/owners | How each diagnosis code has done against recorded outcomes, and what people dismissed it for — the tuning instrument, computed on read and written nowhere |
| POST | `/api/v1/quote-intelligence/assess` | signed-in | Whole-quote deterministic assessment: per-line references, exceptions, economics (mgmt), quantity bands, outcome echo; walk-guards: as_of ±90d, ≤200… |
| POST | `/api/v1/quote-intelligence/outcome` | signed-in | The one writer moving a quote along DRAFT→SENT→WON/LOST, by platform quote_id or ERP quote_document_ref; 422 LOST-without-reason (names choices) or… |
| GET | `/api/v1/quote-intelligence/quotes/{quote_id}` | signed-in | Full audit trail: outcome row + every snapshot ever recorded, oldest first |
| POST | `/api/v1/quote-intelligence/snapshot` | signed-in | Freeze the re-derived assessment (with optional override reason/code) into the append-only quote_decisions trail; releases no-longer-needed… |
| GET | `/api/v1/quote-intelligence/thresholds` | signed-in | The pricing policy in force: band edges + tolerance for everyone; target/min/floor margins for managers/owners |
| POST | `/api/v1/quote-support` | signed-in | QUOTE_CONTEXT decision support: deterministic facts + separated AI recommendation; persists a decision for later accept/modify/reject |
| GET | `/api/v1/quotes` | signed-in | The workspace: every draft in the organization with number, customer, owner, line count, selling total, who changed it, whether this reader may edit it, and the send gate's readiness |
| GET | `/api/v1/quotes/assignees` | signed-in | Who a quote can be handed to: the organization's active members, id and name only |
| GET | `/api/v1/quotes/field-definitions` | signed-in | The quote-level fields this organization asks for (built-in plus custom), which are required, for the builder to render |
| POST | `/api/v1/quotes` | signed-in | Create a draft outright — customer optional and empty by default; number minted from the org's sequence (QB-0001…); stamped with the principal's organization_id. Not what "New quote" calls: see /quotes/form |
| POST | `/api/v1/quotes/form` | signed-in | Open a blank quote form. **Creates no quote and mints no number** — a `quote_form_drafts` row scoped to the caller, in no listing, answering the Quote shape with `saved: false`. The company is still settled here |
| POST | `/api/v1/quotes/from-erp` | signed-in | Pick up a quote the ERP raised as a form: its customer, company and every line through the ordinary intake (a line naming no item arrives under its description), priced at the ERP's net rate; `revisionOf` names the book, reference and number. 404 where the reader may not see the quote, as its lines are; 409 while its lines have not been read, and 409 naming the company where it is disabled |
| POST | `/api/v1/quotes/form/{form_id}/save` | signed-in | Save the form: mint the number, write the quote, drop the form. The only place the builder creates a quote. Idempotent under a unique constraint, so a second click returns the quote the first made |
| DELETE | `/api/v1/quotes/form/{form_id}` | signed-in | Throw an unsaved form away; nothing was ever written to the workspace. Idempotent — discarding one already gone answers ok |
| DELETE | `/api/v1/quotes/{quote_id}` | signed-in | Remove an unsent draft; 409 once a document has been written for it. An unsaved form under the same id is discarded instead |
| GET | `/api/v1/quotes/{quote_id}` | signed-in | Read one quote, serialized via Quote.to_dict(mgmt) — economics/marginFloor/MFLOOR absent for a salesperson; 'estimate' block joined from the… |
| PUT | `/api/v1/quotes/{quote_id}/customer` | signed-in | Say who the quote is for, or change it; lines already on it are re-resolved under the customer's identity scope, typed prices kept where the product is unchanged |
| PUT | `/api/v1/quotes/{quote_id}/fields` | signed-in | Save the quote-level details, checked against the definitions (400 naming the field otherwise); required ones are judged at the send |
| PUT | `/api/v1/quotes/{quote_id}/owner` | signed-in | Hand the quote to another member; owner or a permitted manager only |
| POST | `/api/v1/quotes/{quote_id}/discount` | signed-in | Apply a percentage discount to selected line ids, off the current quoted rate; returns 'applied' count |
| POST | `/api/v1/quotes/{quote_id}/estimate` | signed-in | The send: blocker/unpriced refusals naming lines, assess_and_record snapshot, quote_submission_block (incl. screen's below-floor lines), fingerprint… |
| POST | `/api/v1/quotes/{quote_id}/mark-sent` | signed-in | A person says the quote went out another way: the send's gates, assessment and revision plan with no writer; records a MANUAL document row (content, revision, policy; no number) and moves the outcome to SENT. Same guard as the send |
| POST | `/api/v1/quotes/{quote_id}/intake` | signed-in | Paste RFQ text: AI reading with regex fallback, per-line pie-parser resolution + Zoho enrichment, AI_CALL audit, optional enquiry-corpus capture… |
| DELETE | `/api/v1/quotes/{quote_id}/lines/{line_id}` | signed-in | Remove a line from the quote |
| POST | `/api/v1/quotes/{quote_id}/lines/{line_id}/confirm-reading` | signed-in | Clear the proposed flag on one AI/heuristic-read line — one at a time by design |
| POST | `/api/v1/quotes/{quote_id}/lines/{line_id}/create-item` | signed-in | Create the supply product in the books; failure returns createItemError and leaves the line CREATE FAILED |
| GET | `/api/v1/quotes/{quote_id}/lines/{line_id}/options` | signed-in | Ranked supply candidates for one line (the supply drawer's data) |
| GET | `/api/v1/quotes/{quote_id}/item-search` | signed-in | Find an item by hand: this company's decoded catalogue and its synced ERP item master, searched together and reported separately. Carries no price, cost or margin. Each half says whether it could be searched, so an unsearchable catalogue never reads as "no such item" |
| POST | `/api/v1/quotes/{quote_id}/lines/{line_id}/quantity` | signed-in | Correct the quantity on one line; a whole number, one or more |
| POST | `/api/v1/quotes/{quote_id}/lines/{line_id}/price` | signed-in | Set/clear the quoted rate on one line (priceSource USER/LIST) |
| POST | `/api/v1/quotes/{quote_id}/lines/{line_id}/cost` | signed-in | Set/clear the custom cost price on one line; `null` falls back to the cost on record |
| POST | `/api/v1/quotes/{quote_id}/lines/{line_id}/supply` | signed-in | Select/revert a supply product; runs the identity-confirmation gate (confirm_proposed_identity) and re-enriches the line; note in response when a… |
| POST | `/api/v1/resolve` | api-key | Resolve one enquiry line (≤512 chars) into the public provenance document; 200 for answers and evidence-bearing abstentions… |
| POST | `/api/v1/resolve/confirm` | api-key | Confirm a customer's code → record mapping through the same confirm_proposed_identity gate as the Quote Builder; line re-resolved server-side; every… |
| GET | `/api/v1/resolve/openapi.json` | public | Generated OpenAPI contract for the resolution routes; shapes only, built once per process |
| GET | `/api/v1/retrospective` | manager/owner +plan | First-run look-back: verdict (UNEXAMINED/PARTIAL/EXAMINED), history coverage, per-detector judged/withheld/found |
| POST | `/api/v1/contact` | public | Record an enquiry from the landing page's form — name, company, email, ERP, the plan they were reading about; creates nothing and licenses nothing (202) |
| GET | `/api/v1/signup` | public | Whether self-serve sign-up is offered; trial length, landing plan, plan ladder for the form |
| POST | `/api/v1/signup` | public | Create organization + owner + trial, record requested plan (never granted), sign the owner straight in (login envelope, 201) |
| GET | `/api/v1/trust/access` | owner | Every break-glass grant, per-use access, and revocation against this tenant — no filter, no suppression |
| GET | `/api/v1/trust/audit` | owner | Hash-chained audit entries newest first, with a whole-chain verification verdict and action counts; ?action filter |
| GET | `/api/v1/trust/audit/export` | owner | The whole chain as JSON (with method statement) or CSV attachment, independently re-verifiable |
| GET | `/api/v1/trust/audit/verify` | owner | Walk the chain; report the first break or a clean bill — the pollable incident check |
| GET | `/api/v1/trust/disclosure` | owner | The published what-reaches-a-model statement, served from the same ALLOWED/NEVER constants the payload checker enforces |
| GET | `/api/v1/trust/erasure` | owner | Erasure status + key_destroyed flag + the signed receipt (signature re-verified on every read) when erased |
| POST | `/api/v1/trust/erasure` | owner | Destroy the tenant data key and issue a signed receipt listing both what died and what survives in plaintext; irreversible, idempotent if already… |
| GET | `/api/v1/trust/export` | owner | Everything the organization owns as JSON, including the cross-connector identity graph no single source system holds |
| GET | `/api/v1/trust/payloads` | owner | Every model payload logged for this org with findings summary; ?reveal=true decrypts the actual sent text for its owner |
| GET | `/api/v1/operator/whoami` | operator key | Confirm a key is live and name its holder — the console's sign-in, so a bad key is reported at the door rather than as an empty queue |
| GET | `/api/v1/operator/enquiries` | operator key | The demo-request queue. Waiting, oldest first (what `app.contact list` prints); `?handled=true` is the answered history the CLI cannot show |
| POST | `/api/v1/operator/enquiries/{contact_request_id}/handled` | operator key | Record that somebody replied; stamped with the operator's own id, never a caller-supplied name; a second stamp is refused (400) |
| GET | `/api/v1/operator/requests` | operator key | The three ask-queues in one answer — wanted at sign-up, requested from inside the product, asked from the public site |
| POST | `/api/v1/operator/requests/{request_id}/decide` | operator key | Grant (`apply: true`) or refuse an in-product plan request via `entitlements.decide_request`; 409 if already decided |
| GET | `/api/v1/operator/organizations` | operator key | Every tenant with its licensed plan, currency and start date — vendor billing metadata, nothing from inside the book |
| POST | `/api/v1/operator/organizations/{organization_id}/plan` | operator key | Put a tenant on a plan through `entitlements.set_plan`, the one function that grants anything |
| POST | `/api/v1/operator/organizations/{organization_id}/access` | operator key | Open a time-boxed break-glass grant with a justification the customer reads verbatim; under 10 characters is refused |
| GET | `/api/v1/monetization/access` | signed-in | May this identity open the pricing console? Always 200, never a refusal — a client has to know whether to draw the door without probing for a 403 |
| GET | `/api/v1/monetization/parameters` | operator key | PIE's own assumption set, its version, and what in it still needs validating |
| GET | `/api/v1/monetization/segments` | operator key | The reference customer archetypes and impact sets, for seeding the calculator |
| GET | `/api/v1/monetization/scorecard` | operator key | Every pricing metric, scored and ranked, with its incentive register |
| POST | `/api/v1/monetization/calculate` | operator key | One customer, every pricing model side by side: the waterfall, three rate ladders, five hybrids, the recommendation and what PIE would charge |
| GET | `/api/v1/monetization/report` | operator key | The whole analysis in one document — every segment, the scorecard, five years, elasticity and the experiments; large by design |
| GET | `/api/v1/monetization/observed/{organization_id}` | operator key | What one tenant's own rows say and the profile they ground; the gaps are the point — no connected books produces an UNKNOWN, never a zero |
| DELETE | `/api/v1/operator/access/{grant_id}` | operator key | Hand the key back before it expires (idempotent) |
| GET | `/api/v1/operator/organizations/{organization_id}/support` | operator key | The only panel that reads inside a tenant: seat count and last sync. 403 without a live grant, and every read writes an ACCESSED event |
| GET | `/api/v1/operator/organizations/{organization_id}/access` | operator key | Whether a grant is open now, and the last 50 access events — the record *of* break-glass, so readable without one |
