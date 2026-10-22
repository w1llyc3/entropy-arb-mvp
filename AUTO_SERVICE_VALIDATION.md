# Isolated automatic-service validation

This validates the actual automatic runner in disposable child processes, not
just PAPER or controller method calls. Production has no added simulation mode
or gate bypass. Validation-only patches live in `tools/auto_worker_fixture.py`;
the workbench launches that harness only through an injected test launcher.

## Exercised chain

Actual FastAPI lifespan and live APIs -> draft save/version -> session receipt ->
independent Popen worker -> `auto_live.run` -> RealBackend -> `live_check.run` ->
real adapter serializers/queries -> durable dispatcher/order ledger -> restart,
exchange reconciliation/reductions -> real-panel evidence report.

Only exchange I/O, signing, public configuration, entry readiness and feed inputs
are synthetic in the child. Network connect/connect_ex/create_connection are
denied. Env reads accept only an artificial nonexistent file path and return fake
identifiers; no real credentials or native transaction signer is loaded. The fake
exchange has a separate SQLite ledger so killing the worker does not erase its
accepted orders or positions. The fixture requires a matching validation marker;
it cannot be pointed at an unmarked production state directory. Account/signer
identities are derived per validation case to avoid live/test ownership overlap.

## Short fault matrix

```powershell
.venv-audit/Scripts/python.exe tools/validate_auto_service.py --seconds 1 --cycle-sec 0 --output .web/prelive-validation/auto-matrix-FRESH.json
```

The mandatory matrix runs to completion even with --seconds 1 (about a minute).
Both directions exercise nine scenarios: normal entry/exit, accepted response
lost, terminal partial fill, process exit after acceptance, process exit before
submission, unresolved order indexing, stale books, operator stop, and simulated
clock discontinuity. Start is replayed five times, and replay after completion
must not launch another worker. Cases verify exactly one pair of opening SDK
submissions (zero for proven pre-submit death), only owned reduce orders,
exchange-confirmed flat quantity, no network attempts and retained ledger hashes.

Final short matrix: `.web/prelive-validation/auto-process-matrix-20261022-final.json`
contains 18 passed cases, no real orders, and explicitly false 24h/Windows flags.
The full pytest result is `.web/auto-service-full-20261022-a.xml` (586 passed,
1 skipped); the frontend harness has 10 passed cases. Short runs cannot establish
24h stability, real Windows recovery or real exchange behavior.

## Continuous 1-hour worker (current admission minimum)

```powershell
.venv-audit/Scripts/python.exe tools/validate_auto_service.py --seconds 3600 --cycle-sec 0 --output .web/prelive-validation/auto-1h-FRESH.json
```

After the mandatory fault matrix, one additional worker holds and manages a
matched synthetic inventory for a full hour in one bounded session. Heartbeats verify
fresh exchange observations, exact owned positions, no new opening submissions
and the same candidate/harness fingerprints. It then reduces inventory and
checks the retained ledgers. Qualification requires a full actual worker lifetime
and continuous hold of at least 3600 seconds plus matching source, successful cases and ledger
hashes. The output stays running=true/passed=false until completion.

Do not edit candidate sources or the harness during this run; changes cause a
failure with preserved evidence, never silently qualify a different candidate.
Natural suspension can also end the hold early and fail the continuous test.
No output is reused or overwritten. No collector control or app automation is
created. This is a finite background validation job, not real trading.

## Windows maintenance-window observer

```powershell
.venv-audit/Scripts/python.exe tools/validate_auto_service.py --observe-windows --seconds 90000 --output .web/prelive-validation/auto-windows-FRESH.json
```

Arm this only when arranging the user's maintenance window. The tool never
requests suspend. The disposable worker runs with synthetic owned inventory. A
real clock interruption must invalidate its books and disable opening; its
subsequent queries/reductions must confirm flat quantity with no second entry.
The new `CLOCK_INTERRUPTION_BOOKS_INVALIDATED` audit event is emitted immediately
after the runner actually clears books. A natural sleep/wake pair in Windows
System events must overlap the observation and its wake must correlate with that
worker audit event (20s tolerance). A scheduler gap or a fake clock fault alone
is INCONCLUSIVE, never real Windows proof. With no event, timeout remains failed/
inconclusive. Events unavailable due to permissions also cannot pass.

Do not arrange actual sleep while requiring uninterrupted collection on this
same host. Prefer finishing the continuous one-hour hold before the sleep test.

## Limits and release boundary

These are execution-path tests using artificial fills and assumptions. They do
not prove native exchange SDK authorization, actual fills/latency/slippage,
account fee conversions, final settlement or profitability. Candidate/account
read-only checks and a reviewed bounded real test remain separate. Reports keep
automatic_live_enabled=false. The old manual-entry release gate is not replaced
or relaxed; this tool does not enable a production switch or certify the old
PAPER-only artifacts as new-service evidence.


Policy change: the minimum is now SOAK_MIN_SECONDS=3600, not 24 hours.
Reports distinguish qualifies_as_minimum_soak / qualifies_as_1h_soak from the
legacy qualifies_as_24h_soak flag. An hour never counts as 24 hours. Source,
completion, fault coverage, actual continuous hold and retained ledger hashes
are still required. The entry gate recognizes the new independent-process report
format as well as existing PAPER evidence. Other gates are unchanged. Prior
24h-run evidence is retained as incomplete/cancelled after the requested duration
change; it is not relabeled as a completed one-hour run for the new candidate.
