# Hosting

Running pie-portal on a machine you control, with Docker Compose.

This is the *packaging* layer. What every setting means, what the operational
endpoints do, and how to read the AI health band all live in
[operations.md](operations.md) — this document does not repeat them, because two
copies of a configuration reference is how one of them ends up wrong.

---

## What it deploys

```
                    :80 ── ACME challenge, then redirect to :443
   internet ────────:443 ─┐
                          │
                     ┌────▼──────────────────────────────┐
                     │  web   Caddy                      │
                     │        · certificate, renewed     │
                     │        · /srv  ← the built app    │
                     │        · /api/* → api:8000        │
                     └────┬──────────────────────────────┘
                          │  one origin, so the app addresses
                          │  the API as "/api/v1/..." and CORS
                          │  never enters the picture
                     ┌────▼──────────────────────────────┐
                     │  api   uvicorn · FastAPI          │
                     │        queues background work     │
                     └────┬──────────────────────────────┘
                          │
                     ┌────▼─────────┐   ┌────────────────────┐
                     │  db          │◄──┤  worker            │
                     │  Postgres 17 │   │  drains the queue: │
                     │  (volume)    │   │  syncs, rebuilds   │
                     └──────────────┘   │  (scale to taste)  │
                                        └────────────────────┘

   release   one-shot: alembic upgrade head, then seed. Behind a profile,
             so `up` can never migrate anything.
```

Only `web` publishes ports. Postgres is reachable on the compose network and
nowhere else, and `worker` serves nothing at all — it takes its work from the
`queued_messages` table (`docs/caching-and-queue.md`).

### The files

| File | What it is |
|---|---|
| `compose.yaml` | The stack. Also the place the backend's environment is defined, once, shared by `api` and `release`. |
| `deploy/backend.Dockerfile` | API image: dependencies, the app and pie-parser. Each company's catalogue is decoded from the database as the API starts. |
| `deploy/web.Dockerfile` | `npm ci && npm run build`, then the output copied into Caddy. |
| `deploy/Caddyfile` | TLS, the `/api` proxy, SPA fallback, cache and security headers. |
| `deploy/release.sh` | Migrations and seeding — the deliberate step. |
| `deploy/production.env.example` | The template for `.env.production`. |

---

## Before you start

- A Linux machine with Docker Engine and the Compose plugin. Two CPUs and 2 GB
  of RAM is enough for the fixture dataset; give it 4 GB before a live Zoho
  account, because a pull holds a lot of rows in flight.
- **A hostname whose A/AAAA record already points at that machine.** Caddy
  proves control of the name over port 80 before it is issued a certificate, so
  DNS has to be correct *first* — this is the step that most often turns a
  ten-minute deploy into an hour.
- **Ports 80 and 443 open from the internet.** 80 is not just a redirect; it is
  how the certificate is issued and renewed.
- **pie-parser, if you want the Quote Builder.** It is a private submodule, so
  the build machine needs credentials for it:

  ```bash
  git submodule update --init --recursive pie-parser   # or ./scripts/setup_pie_parser.sh
  ```

  Without it everything else still runs. `deploy/backend.Dockerfile` treats a
  missing pie-parser as non-fatal, the API logs `pie-parser not found at
  /app/pie-parser` at startup, and every quote line reports **PIE OFFLINE** —
  the degradation the Quote Builder is designed around. A deploy that cannot
  reach a private repository should lose one surface, not fail to boot.

---

## First deploy

```bash
git clone --recurse-submodules https://github.com/srisankethu/pie-portal
cd pie-portal

cp deploy/production.env.example .env.production
$EDITOR .env.production          # every blank value has a generator command beside it

make deploy-build                # ~3 minutes; builds both images
make deploy-release              # migrations + seed
make deploy-up
```

Then open `https://<your SITE_ADDRESS>` and sign in with one of the three seeded
accounts (`s.menon@` owner, `m.rao@` manager, `r.nair@` salesperson) using
`SEED_PASSWORD`. Every one is flagged `must_change_password`, so that value is
what each person signs in with **once**.

### Why release is a separate command

`make deploy-up` does not migrate, and cannot. Nothing in the stack depends on
the `release` service — it sits behind a compose profile and runs only when
somebody names it. That is [operations.md](operations.md)'s "schema changes
become a deliberate, reviewed deploy step" expressed in the topology rather than
in a comment, and it is there because of the incident recorded in CLAUDE.md §4.

The consequence worth knowing: **between `up` and `release`, the API is
deliberately unhealthy.** `/api/health` returns 503 and names every missing
table. That is the system working — a health check that passes on a database
the code cannot serve is a health check nobody should route on.

```
$ curl -s https://pie.example.com/api/health | python3 -m json.tool
{
    "ok": false,
    "migration": {
        "state": "EMPTY",
        "summary": "This database is empty. Run `alembic upgrade head` to create the schema."
    },
    ...
}
```

`release` prints the migration state before and after, so the log records what
the deploy actually did rather than only that it succeeded:

```
[release] before: This database is empty. Run `alembic upgrade head` to create the schema.
INFO  [alembic.runtime.migration] Running upgrade  -> 41730a334a54, phase1 decision platform foundation
...
[release] after: Database is at head (bcf507053964).
Seeded organization org_pie with 3 demo users.
```

It is idempotent. Re-running it on a current database prints `before:`/`after:`
at the same revision and leaves every existing password alone.

### Tenant isolation, and why it needs a second role

`release` also provisions the Postgres role that **serves requests**, and this
is the one step whose absence is invisible.

Every tenant-scoped table in this schema carries `ENABLE` + `FORCE ROW LEVEL
SECURITY` and a fail-closed `tenant_isolation` policy. A policy binds the role
that issued the query. `FORCE` binds the owner too — but nothing binds
`BYPASSRLS`, a superuser is exempt outright, and until this existed every
documented deployment connected as `POSTGRES_USER`, the role that owns the
schema. The policies were all there, all tested against a non-bypassing role in
the gate, and all inert in production.

Set `APP_DB_PASSWORD` in `.env.production` and `make deploy-release` creates
`pie_app` — LOGIN, NOSUPERUSER, NOCREATEDB, NOCREATEROLE, NOBYPASSRLS, owner of
nothing — and grants it what an application needs and no more. The API and the
worker then connect as it from the next `make deploy-up`.

**Run release before up.** The role has to exist before anything connects as it.
Getting that order wrong gives an API that cannot connect, which is loud; the
alternative shape of mistake — serving with the policies inert — is silent, and
that is why the ordering is this way round rather than the other.

```
[release] after: Database is at head (g1tax).
[app-role] pie_app ready on pie_portal: NOSUPERUSER, NOBYPASSRLS, owner of nothing.
```

Leave `APP_DB_PASSWORD` empty and the deployment runs exactly as it did before —
one role for everything, Python-side `organization_id` filtering doing the work
alone. That is a choice a deployment is allowed to make, and it is reported
rather than assumed:

```bash
curl -s https://<SITE_ADDRESS>/api/v1/internal/observability/health \
  | python3 -m json.tool | grep -A4 tenant_isolation
```

The component answers exactly one question — is the connection serving requests
one that policies apply to — and it is **UNHEALTHY until it is**, naming the
role and its `rolsuper` / `rolbypassrls` flags. It is deliberately not softened
by whether any policy exists: a connection that cannot be governed is the
finding.

`docs/postgres.md` has the role, the grants and the reasoning in full, including
what to do on a managed database where you cannot create roles.

---

## Upgrading

```bash
git pull
make deploy-runbook              # what this range's migrations actually do
make deploy-build
make deploy-release              # only if that runbook lists migrations
make deploy-up                   # recreates changed containers
```

`make deploy-runbook` reads the migrations between two revisions and reports
which of them rewrite tables or destroy data, so the backup decision is made
from evidence. It deliberately does **not** guess what the deployment is
currently at — ask `/api/health`, which knows.

Order matters: build, then release, then up. Migrating before the new image
exists means a rollback has nowhere to roll back to.

---

## Backups

Postgres holds two kinds of data and only one of them is recoverable
([operations.md](operations.md#backup-and-recovery) has the reasoning):

- the **read model** — customers, products, sales, costs — is a projection of
  Zoho and can be rebuilt by re-running the sync;
- **platform state** — signals, decisions, the human action taken on each one,
  AI telemetry — **exists nowhere else**. Re-syncing does not bring it back.

```bash
# Dump (covers both). `pipefail` is load-bearing, see below.
set -o pipefail
docker compose --env-file .env.production exec -T db \
  pg_dump -U pie_portal pie_portal | gzip > pie-portal-$(date +%F).sql.gz

# Restore into an empty database, then re-run the sync to bring the read model current.
set -o pipefail
gunzip -c pie-portal-2026-08-07.sql.gz | \
  docker compose --env-file .env.production exec -T db \
    psql -v ON_ERROR_STOP=1 -U pie_portal -d pie_portal
```

**Both of those flags are the difference between a backup and a file.** A shell
pipeline reports its *last* command's status, so without `pipefail` a `pg_dump`
that dies halfway still exits 0 and leaves a perfectly valid gzip archive of
nothing. And `psql` logs a failed statement and carries on by default, so
without `ON_ERROR_STOP=1` a restore that dropped half the tables also exits 0.
Neither flag was here until `scripts/restore_drill.py` was written and had to
decide what "the restore succeeded" meant.

### Putting it on a schedule

`scripts/backup.sh` is those two flags plus the three things a hand-run command
line does not do, and each of them is a way the file on disk can lie about being
a backup:

- it writes to `.part`, verifies the archive with `gzip -t`, checks it is large
  enough to hold this schema at all, and only then renames into place. `mv`
  within a directory is atomic, so **the backup directory only ever contains
  dumps that completed**. `pipefail` catches a dump that *fails*; nothing
  catches one that is interrupted — a kill, a full disk, a container stopped
  mid-write — which leaves a partial file whose mtime is fresh and whose name is
  a backup. That is what the rename is for, and it is what lets the health check
  below trust an mtime instead of guessing;
- it never overwrites an existing dump. The `date +%F` above means a second run
  in a day silently replaces the first, and the day you take an extra dump is
  the day you are about to do something risky;
- it prunes past `BACKUP_RETAIN_DAYS`, and never the newest file whatever its
  age. `BACKUP_RETAIN_DAYS=0` means "keep only the latest", not "keep none".

```bash
# Nightly at 03:00. BACKUP_DIR must be a directory that exists.
(crontab -l 2>/dev/null; echo '0 3 * * * cd ~/pie-portal && BACKUP_DIR=/var/backups/pie-portal ./scripts/backup.sh >> ~/backup.log 2>&1') | crontab -
```

Exit codes are the interface to cron: `0` a verified dump is in place, `2` the
directory is unusable, `3` the dump failed or was implausible and **nothing was
moved into place**, `4` the dump is good but pruning failed. Anything non-zero
mails you.

Still copy the output off the machine. A backup that lives only on the host it
backs up is not one, and nothing in this repository does that step — it needs a
destination and a credential that only you have.

### The deployment says whether it has one

`BACKUP_DIR` also configures the `backups` component on
`/api/v1/internal/observability/health`, so "do we have backups" is a question
with an answer rather than a memory:

| What it finds | Verdict | What to do |
|---|---|---|
| `APP_ENV` is not production and nothing configured | healthy, and says so | nothing — a dev database is derived, `app.bootstrap` rebuilds it |
| production, `BACKUP_DIR` unset | **unhealthy** | you have no backups. Set it and add the cron above |
| directory missing or unreadable | **unhealthy** | usually a volume that did not mount |
| directory holds no dump | **unhealthy** | the job has never once completed — read `~/backup.log` |
| newest dump under `BACKUP_MIN_BYTES` | **unhealthy** | that is a file, not a database |
| newest dump older than `BACKUP_MAX_AGE_HOURS` | degraded | the job has stopped. A stale backup is still a backup |
| newest dump fresh and plausible | healthy | — |

An unset `BACKUP_DIR` on a production deployment is deliberately the loudest
thing that component says. It is not a statement that backups are handled
somewhere else; it is the absence of one, and reading it as good news is exactly
the failure the invariants in CLAUDE.md §1 are written against.

### The procedure is tested

`scripts/restore_drill.py` runs exactly the two commands above — the same
`pg_dump | gzip` and `gunzip -c | psql` pipelines, through `bash`, against a
disposable server — on every `make verify`. It seeds a database with
representative data including the platform state a re-sync cannot rebuild, dumps
it, restores into an empty database, and compares: every table's row count,
every row column-for-column, every `Decimal` money column's exact Σ, every audit
chain re-verified through `trust/audit.verify` with its head hash, and every
erasure receipt re-verified through `trust/erasure.verify_receipt`.

The audit chain is the reason it runs every time rather than once. Its entries
are HMAC-linked and anchored in `audit_chain_heads`, so **a restore that brings
the chain back in a state which fails `verify` is indistinguishable, from the
operator's chair, from somebody having tampered with the log** — and the failure
mode is real: `timestamptz` renders in the session's TimeZone, so a server set
to `Asia/Kolkata` would hash every entry differently if `audit.covered_body` did
not normalise to UTC first.

What the drill does **not** prove is the shorter and more important list. It
dumps a database it created seconds earlier, so it says nothing about whether
any *particular* backup file on disk is good, nothing about that file being
stored anywhere durable or off this host, and nothing about how long a restore
takes at production volume. The `backups` health component above covers the
first of those — a dump exists, it is recent, and it is large enough to be a
database — and the two together are still not a restore of a real file — the seed is a few hundred rows so the drill costs
the gate seconds. Verifying an actual backup is still a thing a person has to
do; this only removes the excuse that the procedure itself was never tried.

Worth keeping too: the `caddy-data` volume, which holds the issued certificate
and the ACME account key. Losing it is survivable — Caddy re-issues — but it
spends Let's Encrypt rate limit to do so.

---

## Operating it

The sync → detect → decide cycle, the operational endpoints, and the AI health
band are all in [operations.md](operations.md#runbook). Two container-specific
notes:

```bash
make deploy-logs                                        # follow everything
docker compose --env-file .env.production logs -f api   # just the backend
docker compose --env-file .env.production exec api sh   # a shell in the API
```

### The scheduled sync

```bash
docker compose --env-file .env.production exec -T api python -m app.sync_all
```

That pulls **every enabled connection at once** and then analyses the
organization **once**, after all of them. Both halves matter:

- Zoho meters its API per company and every imported table is keyed on
  `connection_id`, so the pulls are genuinely independent. Three companies that
  took three hours end to end now take about as long as the slowest one.
- Detectors, metrics, business state and decisions are scoped to the
  *organization*, whose read model all of its connections feed. Running them
  per-connection did not just cost three times over — the first pass analysed a
  book that was two thirds unread and spent real AI calls on it.

It blocks until the cycle is done, so two nightly runs cannot overlap, and it
exits non-zero if any pull failed or came back `PARTIAL` — which is what makes
cron mail you the night Zoho rate-limited the run.

### Two cadences, and why it is two

The nightly pull is **incremental**: it asks Zoho for the most recently modified
documents first and stops as soon as it reaches something the last finished pull
had already seen. The resume cursor already avoided re-*fetching* an unchanged
document; this avoids re-*listing* it too, which is the rest of the bill — two
years of history is one list call per 200 documents, every night, almost all of
it spent discovering that nothing moved.

What that buys costs one thing, and it is worth understanding rather than
discovering: a listing that stopped early has not seen the whole book, so it
cannot tell you about an invoice or a bill that was **deleted or voided** in
Zoho. (Orders, quotes, payments and credits are listed whole on every pull, so
one deleted there leaves on the next.) The code refuses to guess — an
early-stopped listing is not marked complete, and the deletion sweep declines to
run against it. Nothing is silently pruned; the mirror simply lags on deletions
until a full listing happens.

That is what `--reconcile` is for. It lists everything while still skipping
unchanged documents, so it costs list calls only — minutes, not the original
hour — and short of a full re-read it is the only mode that notices a deleted
invoice or bill.

The current month is looked after without it. No pull looks past its own day, so
the first one of each day lists the month it is in whole: a document raised
earlier and dated today is under the mark already and would never be reached.

What neither mode does is re-read a document whose modified stamp has not moved.
A document edited in Zoho replaces the lines it had; one imported wrongly by an
earlier version and not edited since is only corrected by `--full`.

```bash
# Nightly at 01:30 — incremental. Minutes.
(crontab -l 2>/dev/null; echo '30 1 * * * cd ~/pie-portal && docker compose --env-file .env.production exec -T api python -m app.sync_all >> ~/sync.log 2>&1') | crontab -

# Sundays at 02:30 — full listing, so deletions and voids land. Still minutes.
(crontab -l 2>/dev/null; echo '30 2 * * 0 cd ~/pie-portal && docker compose --env-file .env.production exec -T api python -m app.sync_all --reconcile >> ~/sync.log 2>&1') | crontab -
```

| Mode | Detail calls | List calls | Sees deleted invoices and bills | Use |
|---|---|---|---|---|
| default | changed only | stops at the mark | no | nightly |
| `--reconcile` | changed only | whole window | **yes** | weekly |
| `--full` | **every document** | whole window | yes | a read model you no longer trust |

The mark is where the last *finished* pull had read up to. A run that came back
`PARTIAL` or `FAILED` keeps what it read and does not move it, so the next pull
goes back to the last run that did finish and reads whatever was missed. Runs
recorded before each one said what it had listed are not relied on either: the
first pull after that upgrade lists every window whole, once, at the cost of a
`--reconcile`, and picks up any document an earlier pull had skipped.

### The enquiry alert

The public site's demo-request form writes to `contact_requests`, and until this
job existed the only thing standing between a buyer and silence was somebody
remembering to run `python -m app.contact list`. This is the job that says an
enquiry arrived, or that an owner has asked for a plan from inside the product.

Set one variable in `.env.production`:

```bash
ALERT_WEBHOOK=https://hooks.slack.com/services/…
```

Then a cron entry. Every fifteen minutes is not too often — the command is
silent unless something new arrived, so a quiet day produces no output at all:

```bash
(crontab -l 2>/dev/null; echo '*/15 * * * * cd ~/pie-portal && docker compose --env-file .env.production exec -T api python -m app.contact alert >> ~/alerts.log 2>&1') | crontab -
```

**Before the first run,** if the table already holds a backlog, stamp it as
history rather than having it announced as news:

```bash
docker compose --env-file .env.production exec -T api python -m app.contact alert --mark-only
```

**Where it can send.** The body is `{"text": "…"}`, which Slack, Mattermost and
most relays take unchanged. Two that need a little more:

```bash
# Telegram — needs a chat_id, so it goes through the extra-headers escape hatch
# only for auth; the chat id itself needs a two-line relay or a bot library.
# The simplest working shape is ntfy, which takes the text as-is:
ALERT_WEBHOOK=https://ntfy.sh/your-private-topic-name

# Anything that authenticates with a header:
ALERT_WEBHOOK_HEADERS={"Authorization":"Bearer …"}
```

There is still no SMTP anywhere in this application, and there will not be. Mail
goes out through Resend's API instead — see the next section — which is a
different trade from running a mail server: a key and a verified domain, no
port 25.

### The enquiry email

The same news as the webhook, by a route you can answer. Every message sets
`Reply-To` to the prospect, so replying reaches the buyer rather than the
sending domain — which is the half a webhook cannot do.

The two channels are **independent**. Set either, both or neither; each
announces every enquiry exactly once, and turning this on does not switch the
webhook off.

```bash
RESEND_API_KEY=re_…                      # server-side secret — never commit it
RESEND_FROM=PIE <hello@syncpie.com>      # must be a domain verified with Resend
RESEND_TO=sales@syncpie.com              # comma-separated for several people
# RESEND_TIMEOUT_SECONDS=10
```

**All three are required before anything is sent.** With any of them empty the
app uses an offline sender that records and sends nothing, and says so in the
log. That is deliberate: a deployment halfway through configuring mail must not
look finished.

**The key is read by the backend only.** It never appears in a response and
cannot reach the browser bundle — Vite exposes only `VITE_`-prefixed variables
to client code. `app/mailer.py` logs exception *classes* rather than messages,
because an SDK error string can quote the request it failed on and that request
carries the credential.

**A demo request is never lost to a mail problem.** The row is written to the
database and committed *before* the provider is contacted, so the visitor's
"thanks, we will come back to you" is earned by the database alone. If the send
fails, the enquiry is on the queue with `notification_status = FAILED`, and the
same `*/15` cron entry above retries it — `python -m app.contact alert` sweeps
both channels. The visitor is told the same thing either way; the difference is
for the operator, not for them.

**Before the first run,** a deployment that already has a backlog marks it as
history on both channels at once — this is the same flag as above, and it now
covers mail:

```bash
docker compose --env-file .env.production exec -T api python -m app.contact alert --mark-only
```

Those rows are recorded `SKIPPED` rather than `SENT`, because nothing was sent.

**What a failure costs.** Nothing but the announcement. `notified_at` is stamped
only after a delivery succeeds, so a webhook that was down leaves the rows
unannounced and the next run retries them. The enquiry itself is in the table
either way, `python -m app.contact list` still shows it, and the operator
console's Enquiries tab has an **Alerted** column that reads "not sent" — which
is where a webhook that has been broken for a week becomes visible.

The failure that remains is the harmless direction: a crash between sending and
committing announces something twice. Being told twice is an annoyance; being
told never is the defect this job exists to end.

`--full` is the original hour-long pull. It is not a schedule; it is a repair.

Other flags: `--since YYYY-MM-DD` sets the start date, `--organization` limits
it to one tenant (repeatable), `--json` emits the raw result.

Host cron rather than a scheduler container: one less thing to keep alive, and
it fails in the place you already read mail from. The Data screen's own Sync
button is unaffected — it still starts one company and returns immediately.

---

## Troubleshooting

**The certificate never issues.** Almost always DNS or a closed port 80. Check
the name resolves to this machine from *outside* it, then read
`make deploy-logs`; Caddy states the ACME failure plainly. Use
`SITE_ADDRESS=:80` to confirm the rest of the stack works while you sort DNS
out — but do not leave a deployment there.

**`/api/health` is 503.** Read it — it names the state and the gap. `EMPTY` or
`BEHIND` means `make deploy-release`. Any other state: the table in CLAUDE.md §4
says what each one actually needs, and for two of them upgrading is the wrong
move.

**`compose.yaml: required variable AUTH_SECRET is missing`.** The `:?` guards in
`compose.yaml` fired. Compose names the variable; the generator command for it
is beside it in `deploy/production.env.example`.

**A setting in `.env.production` seems to do nothing.** Only the names listed in
`compose.yaml` reach the containers. Every one in
`deploy/production.env.example` is listed. One you took from
[operations.md](operations.md) may not be: add it to the `x-backend-env` block,
then `make deploy-up`. `docker compose --env-file .env.production config` prints
what each container will receive, secrets included.

**`AUTH_SECRET is …, which a production environment does not start with`.** The
value is empty, printed in this repository or under 32 characters. An
installation that ran on one before an upgrade stops here too:
[operations.md](operations.md#auth_secret-is-refused-after-an-upgrade) says what
changing it costs, which is one sign-in each.

**`release` exits with "SEED_PASSWORD is unset, or still the default".**
Working as intended — see the gates below.

**Quote lines all show PIE OFFLINE.** pie-parser was not in the build context.
Check out the submodule and rebuild; nothing else is affected.

**A build fails fetching packages inside the container.** If the machine is
behind a TLS-inspecting proxy, the container has to trust its CA. Add it to the
base image rather than disabling verification.

---

## What is still open before real customer data

Three of the four gates [operations.md](operations.md#before-going-live--known-gates)
lists are open, and one has since closed. Stating them accurately matters more
than stating them reassuringly:

1. **Authentication is real, but it is not an identity provider.** ~~Any
   password for a known email~~ — that is no longer true: `routers/platform_auth.py`
   verifies a PBKDF2 hash, a user row without one cannot sign in at all, and
   wrong credentials get a single indistinguishable 401. What you do *not* have
   is SSO, MFA, per-person provisioning, or a password-reset flow that does not
   go through an operator running `python -m app.seed --set-password`. For a
   handful of internal users behind a strong `SEED_PASSWORD` that is a defensible
   place to start. It is not where a public deployment should stay.

2. **Customer → salesperson assignment.** Still open. The sync maps the
   salesperson on a customer's most recent invoice to a platform user on an
   exact email match, and a salesperson only sees accounts where
   `assigned_user_id == user_id` — so any account it cannot map is invisible to
   the person who should act on it. After the first live sync, check **Skipped
   rows** on **Data & connection** for `UNMAPPED_SALESPERSON` and
   `ASSIGNMENT_UNAVAILABLE`.

3. **Tenant isolation is off until you set `APP_DB_PASSWORD`.** The policies
   exist on every tenant-scoped table and bind nothing while requests are served
   as the schema's owner — see [Tenant isolation](#tenant-isolation-and-why-it-needs-a-second-role)
   above. Python-side `organization_id` filtering is then the only control, and
   the RLS layer was added precisely because a survey found places where that
   filter lived in a comprehension rather than in SQL. One password and one
   `make deploy-release` closes it; `/api/v1/internal/observability/health`
   says which side of it you are on.

4. **The AI cost rates.** Still open until you edit them.
   `AI_COST_PER_MTOK_INPUT` and `AI_COST_PER_MTOK_OUTPUT` default to indicative
   values, and every figure on the owner's AI-spend screen derives from them.
   Leaving them produces a confident wrong number, which is worse than a missing
   one.

Until gate 2 is closed, run with `ZOHO_SOURCE=fixture`. It is deterministic
offline data, and it is also what stops a fabricated customer from ever
appearing beside a real one: the demo seed is ignored outright in production and
whenever the source is live.

`ZOHO_QUOTE_SERVICE=live` is a separate switch, and it is the one that lets the
Quote Builder read prices from the connected books and create quotes in them.
Without it a production deployment does neither and says so on every quote; it
never falls back to the development stand-in, whose prices are invented.
