# SNDK bounded automatic execution

This isolated worker connects strategy decisions to the existing real Hyperliquid /
Lighter adapters. The 8770 dashboard controls it through a dedicated real-mode
API, with separate evidence and state from PAPER. The 8766 collector is unchanged.
No per-order UI confirmation is required after session authorization.
Code availability is not deployment approval or evidence of real fills.

## Attended, awake-only startup (2026-10-29)

The dashboard now offers an explicit attended-test checkbox within the same
spread-triggered session. It freezes `supervision=ATTENDED_AWAKE` into the saved
policy, receipt, worker policy file, journal and execution ledger. This scope
requires SNDK SELL_ENTROPY, one entry, at most $11 per leg, a finite duration (up to 60 minutes) or explicit unlimited duration,
and a loss trigger at most $0.25. The user confirms staying present and keeping
the host awake; the checkbox is a declaration, not proof of human presence.
Closing the browser does not stop the worker. Existing clock discontinuity,
unknown-order, ownership, stale-book and bounded reduction rules still apply.

The Windows sleep evidence checks and fixed soak duration are waived for this
scope. They remain UNVERIFIED unless separately proven. Standard mode still
requires them. The waiver is validated
again at worker startup, entry preparation and immediately before signing;
it never disables account, source, ledger, quantity or price checks. The
attended scope also requires its ten isolated process fault scenarios in the
current source's completed validation evidence. It does not authorize unattended use
or count an hour as 24 hours.

Saving parameters never starts checks or orders. A stale account report can
make `ready=false` while `can_start_preflight=true`: the user can request startup,
but the server first runs the pinned read-only helper, retaining a unique report
and isolated read-state directory. It does not load the HL transaction signer.
Any read error, timeout, changed code, wrong account or nonflat result prevents
worker creation. The entire gate runs again after the read. Only then is a
durable session receipt written and one worker launched. The worker receives
that exact report, and refreshes/rechecks again when an entry signal arrives.
Polling status performs no network refresh and never starts a worker. The
UI distinguishes refreshable account checks from fixed deployment blockers.

Missing Lighter per-fill fee fields still mean financial evidence is incomplete;
the runner may conservatively reduce confirmed inventory immediately. A
completed quantity cycle is not a verified financial settlement or profitable
strategy. Real venue behavior remains subject to the user-operated test.

## Current implemented scope

The numerical values below are defaults. On 8770, entry/exit thresholds, order
amount, inventory/unhedged limits, duration, cost estimates, limit slippage and
loss trigger are editable before startup. The complete validated policy is frozen
in the receipt, hashed worker policy file, controller journal and execution
ledger. Status/report shows the applied values. Running sessions cannot be edited.

- SNDK only: choose BUY_ENTROPY (buy Entropy / sell Lighter) or SELL_ENTROPY
  (sell Entropy / buy Lighter). Direction is frozen in the session receipt,
  controller policy hash and order ledger. One paired opening for the lifetime of
  the state directory; up to four separately verified reduce-only attempts.
- Entry: selling venue bid / buying venue ask minus one, in bps, minus a
  **6.8 bp assumed cost buffer** >=4 bp. Exit residual reverses the executable
  sides: original selling venue ask / original buying venue bid minus one,
  in bps, <=2 bp. Both formulas follow the selected direction. The buffer is an
  assumption, not a promise of net returns; funding is not included in P&L.
- Opening order, per-venue inventory and unhedged budget have a $11 hard ceiling; each is independently editable below it. Order amount must fit both inventory and unhedged budgets.
  The common quantity grid must also satisfy actual minimum quantity/notional.
  The runner never raises $11 to meet an exchange minimum.
- Finite session duration defaults to 60 minutes; duration 0 explicitly selects
  an unlimited single cycle. Finite expiry disables new entry; existing
  managed inventory enters reduction. A flat, expired session is not a trade.
- Confirmed-fill cash flow plus executable mark triggers reduction at -$0.25.
  Unknown fees also trigger reduction once quantity ownership is verified.
  $0.25 is a **trigger**, not a guaranteed loss ceiling. Execution latency,
  partial fills, minimum quantities, funding and unavailable venues can prevent
  immediate or complete closure.
- Intent and lifetime budgets persist before send. SDK dispatch uses existing
  stable client IDs and transactional claim. A claimed intent is never resent.
- UNKNOWN/pending, mismatched positions or incomplete quantity evidence block
  new entries. Cancellation uses only owned IDs and a stable cancellation key.
  A proven PREPARED unsent plan can be aborted; UNKNOWN is never failed/unsent.
- A process restart permanently disables new entry in that session. Resume
  queries the exchange, then may reduce only verified owned inventory. Other
  accounts, positions, manual ledgers and source-ledger operations are not adopted.
- Account OS leases prevent overlapping manual/automatic executors. Each command
  still performs identity, reviewed commit, order budget and exchange checks.
- Clock discontinuity or a scheduler gap disables entry and invalidates books.
  Stale books never authorize a blind exit. This is not proof of actual Windows
  suspend/resume recovery.

## Deployment prerequisites (not enabled by this change)

The reviewed execution checkout must be clean, the operator's opt-in and reviewed
commit must match HEAD, and runtime source/account evidence must qualify. Both
new automatic modules are included in the source fingerprint; older source
evidence cannot qualify this code. Existing exports are deliberately preserved
and are not hidden to bypass the clean-checkout requirement.

The existing conservative first-entry evidence is necessary, not a claim that
unlimited automatic trading is qualified. The separate once-only authorization
and hard-coded single-cycle policy bound this runner. Before entry, the runner
automatically refreshes read-only SDK/account/history evidence and retains a
timestamped artifact, then re-evaluates source, retained fault-validation ledgers,
scope-appropriate stability/recovery evidence and account identity. Send rechecks this evidence, actual
signal, depth and $11 cap. Expired entry evidence does not by itself block an
already-owned inventory reduction after resume.

## Operator interface

Run with the pinned `.venv-live` Python. The default command is `status`; it does
not read env, construct signers, authorize a session or send orders:

```powershell
.venv-live/Scripts/python.exe -m entropy_arb.auto_live status
```

`run` accepts `--direction BUY_ENTROPY` or `--direction SELL_ENTROPY` (legacy CLI
default SELL_ENTROPY); restart must use the frozen direction. `run` requires
`--accept-real-orders` with the existing documented LIVE_ACK
constant, an explicitly configured `--env-file` and a dedicated `--state-dir`.
This is a startup session authorization, not a request for each order. It does
not modify env, bypass evidence gates or turn on the web UI's live mode. The
operator's approval to develop this feature has not started the runner.

To stop entry safely, create a file named `STOP` in that state directory. The
loop will cancel/query managed pending work and, when evidence and books allow,
reduce owned inventory. It does not flatten unrelated positions. Killing the
process is not a confirmed cancellation or closure. Restart using `--resume`
with the same state directory; never delete state to reset the entry budget.

Inspect `cycle.sqlite` audit events and `ledger.sqlite` for controller and order
evidence. DONE means exchange-confirmed flat quantity; it does not prove funding
or final financial settlement. RECOVERY_REQUIRED can remain blocked indefinitely
if the exchange cannot establish ownership or fill identity; review is required.

## Validation boundaries

Automated tests inject synthetic venues and never submit to real accounts.
They cover the controller lifecycle, concurrent ticks, timeout/restart budget,
UNKNOWN, stale quotes, loss/partial-fill reductions, entry caps before key load,
read-only quantity/fee projection and borrowed account ownership.

This change does not claim real order timing, real fills, full financial
settlement, 24-hour stability of this candidate, actual Windows recovery, or
production readiness.

## 8770 real-mode integration

The workbench now exposes `GET /api/live`, `POST /api/live/start`,
`POST /api/live/{id}/stop`, `POST /api/live/{id}/resume`, and
`GET /api/live/{id}/report`. The existing loopback / same-origin middleware also
protects these commands. Start accepts an idempotency key and a rules object. The preview endpoint
`POST /api/live/preview` validates/normalizes the same rules without starting any
worker. Clients cannot override symbol, the hard monetary ceiling, env path,
executable or worker arguments.
Reusing a key with different direction or parameters is rejected. Legacy stored sessions keep
SELL_ENTROPY when their pre-migration receipt has no policy column value.

Choose SNDK and REAL_AUTO, then click the explicit real-session startup button.
The full form is editable until real startup, then locked to the actual stored
policy. In REAL_AUTO mode the form is submitted to the real API; in PAPER mode
it goes to the separate virtual ledger. Mode switching preserves separate drafts.
The preview explicitly displays the values the real worker will apply. Active
PAPER/observation sessions and real sessions cannot be
created concurrently. API status, page load and dashboard restart never authorize
or launch a real session. Failed/uncertain launch receipts are retained and block
allocating a new budget. A repeat key returns the same session.

The web process reads public env fields for the deployment readiness display;
transaction signing is confined to the pinned-runtime worker. The worker runs as
a separate hidden process and survives page closure or dashboard restart. No
collector control endpoint is used. Workbench startup selects the worker env path
through `--live-env-file` (default `../.env`); this does not alter that file or its
deployment switches. `create_app()` without a configured env leaves live disabled.

The real panel and downloadable JSON show persisted controller observations,
actual cumulative order quantities, confirmed financial fills, known fees and
audit events. Snapshots include observation time and stale labels. UNKNOWN and
incomplete financial data do not become zero fills or zero P&L. DONE proves flat
quantity at the recorded observation, not final funding/financial settlement.


## Editable input contract

Amounts/inventory/unhedged limits: $0.01..$11; order <= both risk budgets.
Loss trigger: $0.01..inventory limit (default $0.25). Duration: integer
0 (unlimited) or 1..1440 minutes. Limit slippage: 0..5 bps, also enforced before SDK dispatch.
Entry/exit thresholds must be finite and form a positive gap after cost budget.
Cost estimates are finite/nonnegative (each <=1000 bps); they are not exchange
fee overrides. Buffer =2*(Entropy fee + Lighter fee)+4*slippage+funding reserve.
Actual fees remain separately verified; funding is not declared settled.

The pinned worker accepts --policy-file only for policy.json inside its isolated
state directory and requires its --policy-hash. API rules are normalized before
receipt creation. Restart recreates the approved policy file from the receipt;
changed journal/ledger policies are rejected, never used to reset entry budgets.


## Real draft save is separate from execution

The dashboard opens in REAL_AUTO view without starting a worker. PAPER and
observation remain explicit modes; their controls and reports are hidden in the
real view. `POST /api/live/draft` accepts key/rules/version and persists a real
parameter draft to SQLite even when deployment gates are closed. This endpoint
does not evaluate credentials/readiness, create a trading intent or launch a
worker. Reload restores the saved draft. Writes are versioned/idempotent and
reject stale windows and modifications during a running real session.

Saving and starting are distinct buttons. The page requires its preview to match
the saved policy hash and submits draft_version on real startup; the backend
checks that the saved version and policy still match before allocating a budget.
Saving does not opt in, change env, pass evidence gates, or authorize real orders.
## Read-only observation retry (2026-10-29)

Before consuming the entry budget, a classified account-read timeout or observation
window exceeding five seconds enters `WAITING_EVIDENCE`. It does not create an
intent, sign, submit, extend the deadline, or declare the account flat. The existing
one-second loop retries queries; a successful query must still pass account/ledger
ownership, order-state and fresh-book checks before evaluating the entry signal.

Only transient errors raised during `inspect` qualify. Authentication, identity,
schema, funding-coverage and unexpected errors remain fail-closed. Once entry is
consumed, an order is unknown, recovery is entered, STOP is requested, the deadline
is reached or continuity is lost, a later successful read cannot re-enable entry.
Preparation/send errors never reset the consumed entry budget.

New audit rows retain sanitized reason codes. Terminal snapshots retain
`termination_reason` and the first `stop_reason`, separately from the final flat
confirmation. Existing audit rows without details remain readable; the original
causes of old sessions cannot be reconstructed retrospectively.

## Quantity monitoring and funding admission (2026-10-30)

`auto-inspect` queries current SNDK positions, open orders, known execution IDs and
market books without scanning every DEX for available collateral on each tick.
Its result explicitly has `collateral_verified=false`; the internal Entropy
snapshot credits zero headroom. It cannot authorize an order or supply a cached
funding balance. Startup preflight, entry preparation and send-time checks retain
the full unified collateral scan and all shared-margin reservations.

Before entry, consecutive transient read failures use a 1/2/4/8/16/30-second
query backoff, capped at 30 seconds and reset only after verified account recovery.
The runner still checks STOP and clock continuity each second. No entry deadline
is extended. HTTP 429 is identified separately; malformed/authentication/identity
evidence remains fail-closed. Existing inventory recovery is not delayed by this
pre-entry backoff. Known local recovery errors retain fixed diagnostic codes,
including changed collateral domain and stale collateral; arbitrary SDK exception
messages are never persisted. Historical generic errors cannot be reconstructed.

## Bounded release validation without a fixed waiting period (2026-10-30)

At the user's request, MANUAL_AWAKE_ONLY and ATTENDED_AWAKE_SINGLE_CYCLE
no longer require a one-hour hold after every code change. Run
`tools/validate_auto_service.py --faults-only --output <fresh evidence path>`
to complete all 30 real-child synthetic fault cases and retain their SQLite
ledgers. The report must finish successfully, match current source and harness,
and pass ledger hash verification; running, failed or stale evidence cannot
authorize entry. Fresh account, deployment opt-in, reviewed version, risk bounds,
funding, ownership and send-time checks remain required.

The timed soak checks remain visible as unverified/waived for these bounded
scopes. Short fault validation is never labelled one-hour or 24-hour stability.
Standard/unattended release still requires stability and recovery evidence;
this change does not authorize unattended trading. Extended stability runs can
be scheduled deliberately for deployment or significant execution changes,
without imposing a fixed wait on every attended test iteration.


## Explicit unlimited single cycle (2026-10-30)

The operator may save duration_minutes=0 (entry_wait_seconds=0). Its immutable
cycle journal stores deadline=null, never Infinity or an arbitrary far-future
date. It can wait for an executable signal beyond 60 minutes and does not reduce
solely due to elapsed time. Manual stop, loss/unknown fees, inventory imbalance,
UNKNOWN orders, stale books, process restart and clock discontinuity protections
remain active. This still permits only one entry and four reduction attempts,
requires attendance and an awake host, and never authorizes continuous reentry.
Old finite policies, hashes and deadlines are unchanged. Existing terminal
sessions are never revived. The new choice requires its own completed unlimited
fault cases and retained-ledger checks; startup remains a separate user action.

## New session duration defaults (2026-10-30)

New dashboard/API sessions default to unlimited. Legacy drafts without an explicit
duration choice are projected as zero; stored historical policies, receipts and
ledger hashes are unchanged. Finite new rules require duration_explicit=true,
which the dashboard sets only when the operator edits the duration input.
Saved explicit finite choices survive reloads. PAPER defaults are unchanged.

## Pre-entry failure diagnosis and retry (2026-10-31)

Preparation errors carry a fixed stage and allowlisted code, never raw SDK
exception text. Only transient observation failures or moved-price/depth guards
can release the reserved entry attempt, and only after the backend proves all
operations, legs, commands and fills tables empty. Missing/corrupt ledgers fail
closed. A committed intent, unknown outcome or send failure cannot release it.
Retries back off and always obtain a fresh exchange observation. Restart still
permanently disables entry. Historical failed sessions remain unchanged.

An independent asyncio clock sampler runs during awaited reads. Long asynchronous
I/O alone is not a scheduler interruption. Event-loop stalls, suspend gaps and
clock jumps still disable entry and invalidate quotes. A pre-command clock guard
also blocks prepare/send before the runner handles an interruption.

## Opt-in unsent-session restart task (2026-11-03)

The checkbox defaults off and is only valid in ATTENDED_AWAKE scope. Authorization
creates a durable run and its first child session in one SQLite transaction.
The run owns the frozen policy and the one-entry total budget. Each new child is
permitted only when every prior child has an empty operations/legs/commands/fills
ledger and an exchange-confirmed zero-position/no-open-orders terminal snapshot.
Missing, corrupt, unknown or mismatched evidence blocks reopening.

Twelve consecutive classified transient read failures stop new entry in the child;
it continues querying until flat is confirmed. Only READ_RETRY_EXHAUSTED qualifies
for automatic replacement, with 30/60/120/240/300 second cooldowns and five total
attempts. Shorter interruptions retry in the existing child. Any completed cycle,
fill, prepared/sent/unknown order, loss, manual stop, clock interruption or
unclassified/auth/schema error requires stopping or operator review. Failed restart
preflight stops for review; it does not guess that a failure is merely networking.

Each restart refreshes read-only accounts and rechecks current deployment/source
and account gates before launch. Receipt precedes spawn. Stop remains available
during preflight and invalidates its launch claim. Dashboard process restart
invalidates run authorization, even if its child continues running. A finite
operator-selected deadline applies to the whole run and never resets per child.
The default unlimited duration remains unchanged. GET endpoints never advance a run.

The report includes all child ledgers/events, counts, and the last owned round's
pre-funding PnL estimate, not a final financial settlement. Before a next round,
all previous rounds must have zero orders and fills, so budgets cannot be reset
by re-opening. This feature does not enable unattended or post-trade repeat entry.

Restart evidence must match the first authorized round's account-domain and source
fingerprints. Changed or missing identity evidence requires new operator review.

### Unified collateral identity validation (2026-11-03)

The funding admission check compares account mode, ordered DEX names/indices,
and collateral-token mappings before and after reading shared margin usage.
It no longer compares the complete `perpDexs` objects: streaming OI caps,
funding configuration and display metadata do not identify the collateral domain.
Both metadata snapshots must cover and correctly identify every DEX; a previously
skipped non-USDC DEX becoming USDC still blocks entry. Shared margin, unrealized
losses, outstanding orders, and observation freshness checks remain enforced.

Mode, DEX identity/order, and collateral-token changes now produce separate
sanitized error codes. These actual identity changes remain non-retryable;
unknown or incomplete evidence is never credited as funds. Historical generic
`domain changed` events cannot identify the changed field because old code did
not retain that distinction. A synthetic regression reproduces the old false
positive; sampled public catalogs did not capture the original incident.
