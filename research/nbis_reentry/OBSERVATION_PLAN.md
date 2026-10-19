# SNDK / DRAM: minimal future event evidence plan (not deployed)

Inspected scope: current repository `logs/` tree and public feed/recorder code,
plus known research server logs. Stored market files are minute CSVs and the
public market catalog. Existing feed logs record connection/snapshot level
counts and gap/reconnect warnings, not the complete event-time depth frames.
No usable original per-update depth archive was located in these sources for
the historical event. This is a scoped finding, not a search of every disk or
historical workspace. Do not interpolate or claim past depth can be recovered.

For a later approved deployment, add an optional public-feed evidence sink at
the frame acceptance boundary in `entropy_arb/feeds.py` / recorder path; do not
change trading or freshness decisions. Default off. No new subscriptions needed.
Do not implement/deploy it by restarting today's collector as part of this task.

Each schema-versioned frame should retain:

- Exact venue / deployment / market identifier / channel and contract label.
- Raw public bid/ask levels and quantities, snapshot vs diff, market sequence or
  nonce range, acceptance status and invalidation/recovery reason. A gap means the
  reconstructed depth is unusable until a new validated snapshot.
- Venue source timestamp only when present, otherwise null and an explicit
  missing-source-time reason. Local UTC receipt and monotonic receipt timestamps
  are separate. Include process/connection IDs; monotonic clocks from different
  process lifetimes must not be subtracted as if continuous.
- Separate connection heartbeat timestamps and actual market book-update times.
  No heartbeat may refresh the quote timestamp.
- At a signal: both referenced frame IDs, exact base size, each side's estimated
  VWAP / fillable quantity / original limit, quote age and inter-venue skew. Missing
  quantities, source times or conversions remain unknown. Same name is not proof
  of contract equivalence; link independently versioned public metadata.

Use a bounded pre/post-event ring per market, then append an immutable local
event bundle on threshold crossing, invalid signal, gap or recovery. Retain losing,
no-fill, rejected and failed-exit events as well as profitable-looking signals.
Shared shocks get an explicit shared-event tag, not an assumed independence claim.
UTC trigger, reset and expiry times and total watched calendar interval stay in
the bundle. Include hashes, schema version, queue/drop counts and coverage.

Only allowlisted public market channels enter the sink. Never capture account
subscriptions, authentication headers, env files or signing data. A bounded
writer queue must not block collection; queue overflow records lost-evidence
flags, not a fabricated complete archive. Define disk quota/rotation and preserve
whole snapshots needed to decode diffs. Unknown/dropped intervals invalidate
execution-evidence claims without silently altering production strategy behavior.

Before deployment, offline fixtures must verify source-time-null behavior,
heartbeat vs book freshness, out-of-order/duplicate/gap handling, snapshot recovery,
bounded buffers/drop reporting, quantity/VWAP/limit references and secret-channel
rejection. These observation-sink tests are **proposed, not executed**: this task
ships the plan only. Deployment and any restart require separate explicit approval.
