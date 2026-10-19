"""Offline, read-only candidate ledger export. No runtime, signer or env imports.

python -m tools.export_candidate_reports --repo-root .
Unknown financial evidence is deliberately not inferred from market CSVs.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid
import zipfile

VERSION = "1.1.0"
D = Decimal
FINAL = {"FILLED", "CANCELED", "REJECTED", "NOT_SENT"}
RULE_KEYS = {"symbol", "strategy", "direction", "entry_bps", "exit_bps", "order_usd",
             "max_inventory_usd", "max_unhedged_usd", "duration_minutes", "run_mode",
             "fee_entropy_bps", "fee_lighter_bps", "slippage_bps", "funding_buffer_bps", "max_loss_usd"}
CANDIDATES = {
    "SNDK_SELL_4_2_V1": dict(symbol="SNDK", direction="SELL_ENTROPY", entry_bps=4),
    "DRAM_SELL_4_2_V1": dict(symbol="DRAM", direction="SELL_ENTROPY", entry_bps=4),
    "NBIS_BUY_6_2_V1": dict(symbol="NBIS", direction="BUY_ENTROPY", entry_bps=6),
}
COMMON = dict(strategy="SPREAD", exit_bps=2, order_usd=11, max_inventory_usd=11,
              max_unhedged_usd=11, duration_minutes=60, fee_entropy_bps=.9,
              fee_lighter_bps=0, slippage_bps=1, funding_buffer_bps=1, run_mode="PAPER")
HEADERS = {
    "sessions": "candidate_id session_id symbol evidence_type match_status mismatch_fields state created_epoch created_utc started_epoch started_utc planned_end_epoch planned_end_utc ended_epoch ended_utc draining_epoch draining_utc last_entry_epoch last_entry_utc pause_count resume_count paused_seconds active_seconds end_reason flat evidence_complete rule_hash",
    "orders": "candidate_id session_id order_id client_id batch_id venue account_alias symbol side reduce_only qty limit_px state truth_state intent_epoch intent_utc sent_epoch sent_utc ack_epoch ack_utc first_fill_epoch first_fill_utc terminal_epoch terminal_utc reconciled_epoch reconciled_utc timestamps_note",
    "fills": "candidate_id session_id fill_id order_id venue source qty price fee_usd fee_currency confirmed observed_epoch observed_utc slippage_bps quantity_unit multiplier quote_currency contract_assumption",
    "round_trips": "candidate_id session_id cycle_id status order_ids qty_entropy qty_lighter matched_open_base_qty started_epoch started_utc ended_epoch ended_utc elapsed_seconds entropy_price_pnl_usd lighter_price_pnl_usd fees_usd pnl_before_funding_usd funding_net_usd pnl_after_funding_usd funding_status entry_long_notional_usd net_bps_before_funding exit_reason evidence_complete",
    "inventory": "candidate_id session_id observed_epoch observed_utc source entropy_qty lighter_qty net_base_qty open_orders unknown_orders attributable reliably_valued",
    "equity_curve": "candidate_id session_id observed_epoch observed_utc realized_price_pnl_usd unrealized_pnl_usd fees_usd funding_net_usd pnl_before_funding_usd pnl_after_funding_usd funding_status valuation_source quote_age_seconds complete",
    "funding": "candidate_id session_id cashflow_id observed_epoch observed_utc venue amount_usd currency period source status",
    "capital_schedule": "candidate_id session_id effective_epoch effective_utc entropy_capital_usd lighter_capital_usd reserve_usd allocated_capital_usd currency source hypothetical shared_capital_verified",
    "candidate_summary": "candidate_id symbol direction rules_hash evidence_type status session_count evaluation_start_epoch evaluation_start_utc evaluation_end_epoch evaluation_end_utc observation_days active_seconds paused_seconds missing_sample_fraction market_sessions trigger_count unique_opportunities opening_batches complete_round_trips incomplete_cycles order_count fill_count round_trips_per_day turnover_usd hold_median_seconds hold_p95_seconds gross_price_pnl_usd fees_usd pnl_before_funding_usd funding_net_usd pnl_after_funding_usd funding_status allocated_capital_usd capital_source annualization_type apr_before_funding apr_after_funding max_drawdown_usd max_drawdown_pct worst_cycle_usd largest_winning_cycle_usd pnl_excluding_largest_win_usd apr_excluding_largest_win_before_funding average_cycle_net_usd average_cycle_net_bps net_bps_denominator open_inventory unknown_orders window_comparable frequency_rank_eligible return_rank_eligible missing_reasons conclusion sample_warning",
    "benchmark_template": "benchmark_id strategy_name strategy_type source source_date evidence_type venue_pair asset_scope period_start period_end observation_days capital_definition allocated_capital leverage_definition fees_included funding_included rebates_included unrealized_pnl_included net_pnl simple_apr max_drawdown capacity reported_metric_type comparable reason_not_comparable",
}


def canonical(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def iso(epoch):
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat() if epoch is not None else None


def times(prefix, epoch):
    return {prefix + "_epoch": epoch, prefix + "_utc": iso(epoch)}


def cost_buffer(rules):
    return 2 * (D(str(rules["fee_entropy_bps"])) + D(str(rules["fee_lighter_bps"]))) + 4 * D(str(rules["slippage_bps"])) + D(str(rules["funding_buffer_bps"]))


def signal_prices(direction, entropy_bid, entropy_ask, lighter_bid, lighter_ask):
    """Reference formulas for audit/tests; no live quotes or decisions."""
    lb, la, sb, sa = ((entropy_bid, entropy_ask, lighter_bid, lighter_ask)
                      if direction == "BUY_ENTROPY" else (lighter_bid, lighter_ask, entropy_bid, entropy_ask))
    return (D(str(sb)) / D(str(la)) - 1) * 10000, (D(str(sa)) / D(str(lb)) - 1) * 10000


def simple_apr(pnl, capital, start, end):
    if pnl is None or capital is None or start is None or end is None or end <= start:
        return None
    capital = D(str(capital))
    if not capital.is_finite() or capital <= 0:
        raise ValueError("positive finite capital required")
    return D(str(pnl)) / capital * D(365 * 86400) / D(str(end - start))


def deduplicate(rows, key):
    unique = {}
    for row in rows:
        identity = row[key]
        if identity in unique and unique[identity] != row:
            raise ValueError("conflicting duplicate " + key)
        unique[identity] = row
    return list(unique.values())


def classify(rules, candidates):
    cid = next((c for c in candidates if CANDIDATES[c]["symbol"] == rules.get("symbol", "SNDK")), None)
    expected = dict(COMMON, **CANDIDATES[cid]) if cid else {}
    mismatch = [k for k, v in expected.items() if rules.get(k) != v]
    # Loss limit was deliberately not specified by the task; retain the frozen value.
    if cid and (not isinstance(rules.get("max_loss_usd"), (int, float)) or rules["max_loss_usd"] <= 0):
        mismatch.append("max_loss_usd_missing_or_invalid")
    return cid, "MATCH" if cid and not mismatch else "RULE_MISMATCH" if cid else "OUT_OF_SCOPE", mismatch


def redact(value):
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if re.search(r"secret|private|token|auth|account|address|credential", k, re.I) else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"0x[0-9a-fA-F]{40,}|(?i:bearer)\s+\S+", "[REDACTED]", value)
    return value


def snapshot_rows(path):
    """WAL-aware backup. Never instantiate SessionStore (it migrates/recovers)."""
    path = Path(path).resolve()
    if not path.is_file():
        return None, dict(status="DATABASE_MISSING", path=str(path))
    began = time.time()
    with tempfile.TemporaryDirectory(prefix="candidate-snapshot-") as temp:
        src = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        dst = sqlite3.connect(str(Path(temp) / "snapshot.sqlite"))
        try:
            def deadline(status, remaining, total):
                if time.time() - began > 15:
                    raise TimeoutError("snapshot deadline exceeded")
            src.backup(dst, pages=128, progress=deadline, sleep=.01)
            version = dst.execute("PRAGMA user_version").fetchone()[0]
            if version != 2:
                raise ValueError("unsupported schema; source was not migrated")
            dst.row_factory = sqlite3.Row
            data = {t: [dict(r) for r in dst.execute("SELECT * FROM " + t)]
                    for t in ("sessions", "events", "paper_orders", "paper_fills", "paper_signals")}
            # Do not read account_evidence or stored reports containing public accounts.
            return data, dict(status="CONSISTENT_SQLITE_BACKUP", path=str(path), schema_version=version,
                              snapshot_started_utc=iso(began), snapshot_finished_utc=iso(time.time()),
                              snapshot_sha256=digest(Path(temp) / "snapshot.sqlite"),
                              table_rows={t: len(r) for t, r in data.items()})
        finally:
            dst.close()
            src.close()


def cycles_and_inventory(session, orders, fills, cid):
    """Reconstruct zero-to-zero cycles, including partial/unknown/unclosed tails."""
    sid = session["id"]
    orders = deduplicate(orders, "id")
    fills = deduplicate(fills, "order_id")
    by_id = {o["id"]: o for o in orders}
    for o in orders:
        if o["venue"] not in ("entropy", "lighter") or o["side"] not in (0, 1) or o["symbol"] != session["rules"]["symbol"]:
            raise ValueError("order identity mismatch")
        f = next((f for f in fills if f["order_id"] == o["id"]), None)
        total = D(f["qty"]) if f else D(0)
        if o["state"] == "FILLED" and total != D(o["qty"]):
            raise ValueError("FILLED cumulative quantity mismatch")
        if o["state"] in ("NOT_SENT", "REJECTED") and total != 0:
            raise ValueError("unsent/rejected order has fill")
    positions = {v: D(0) for v in ("entropy", "lighter")}
    cash = {v: D(0) for v in positions}
    fee = D(0)
    inventory, equity, cycles = [], [], []
    current = None
    unknown = any(o["state"] not in FINAL for o in orders)
    unconfirmed = any(not f["confirmed"] for f in fills)
    long = "entropy" if session["rules"]["direction"] == "BUY_ENTROPY" else "lighter"
    def checkpoint(ts, source):
        flat = all(q == 0 for q in positions.values())
        inventory.append(dict(candidate_id=cid, session_id=sid, **times("observed", ts), source=source,
                              entropy_qty=str(positions["entropy"]), lighter_qty=str(positions["lighter"]),
                              net_base_qty=str(sum(positions.values())), open_orders=None,
                              unknown_orders=None, attributable=True, reliably_valued=flat))
        equity.append(dict(candidate_id=cid, session_id=sid, **times("observed", ts),
                           realized_price_pnl_usd=str(sum(cash.values())) if flat else None,
                           unrealized_pnl_usd="0" if flat else None, fees_usd=str(fee),
                           pnl_before_funding_usd=str(sum(cash.values()) - fee) if flat else None,
                           funding_status="MISSING", valuation_source="CONFIRMED_FILL_CASH_FLOW_FLAT_ONLY",
                           complete=False))
    if session["started"] is not None:
        checkpoint(session["started"], "PAPER_MODEL_ZERO_INITIAL_INVENTORY")
    for f in sorted(deduplicate(fills, "order_id"), key=lambda r: (r["observed"], r["order_id"])):
        o = by_id.get(f["order_id"])
        if not o or o["venue"] != f["venue"] or o["session_id"] != f["session_id"]:
            raise ValueError("fill identity mismatch")
        q, px, ff = (D(f[k]) for k in ("qty", "price", "fee"))
        if not all(x.is_finite() for x in (q, px, ff)) or q <= 0 or px <= 0 or q > D(o["qty"]):
            raise ValueError("invalid fill amount")
        if not f["confirmed"]:
            continue
        if current is None:
            current = dict(start=f["observed"], ids=[], cash={v:D(0) for v in positions}, fee=D(0), long_notional=D(0), opened={v:D(0) for v in positions})
        change = q * (-1 if o["side"] else 1) * px
        cash[o["venue"]] += change
        current["cash"][o["venue"]] += change
        fee += ff
        current["fee"] += ff
        current["ids"].append(o["id"])
        if not o["reduce_only"]:
            current["opened"][o["venue"]] += q
        if not o["reduce_only"] and o["venue"] == long:
            current["long_notional"] += q * px
        positions[o["venue"]] += q * (1 if o["side"] else -1)
        checkpoint(f["observed"], "CONFIRMED_PAPER_FILL")
        if all(q == 0 for q in positions.values()):
            complete = all(by_id[i]["state"] in FINAL for i in current["ids"])
            paired = current["opened"]["entropy"] == current["opened"]["lighter"] > 0
            pnl = sum(current["cash"].values()) - current["fee"]
            cycles.append(dict(candidate_id=cid, session_id=sid, cycle_id=sid+":"+str(len(cycles)+1),
                               status=("COMPLETE" if paired else "ABORTED_FLAT") if complete else "UNKNOWN_ORDER", order_ids=";".join(current["ids"]),
                               matched_open_base_qty=str(current["opened"]["entropy"]) if paired else None,
                               qty_entropy="0", qty_lighter="0", **times("started", current["start"]),
                               **times("ended", f["observed"]), elapsed_seconds=f["observed"]-current["start"],
                               entropy_price_pnl_usd=str(current["cash"]["entropy"]), lighter_price_pnl_usd=str(current["cash"]["lighter"]),
                               fees_usd=str(current["fee"]), pnl_before_funding_usd=str(pnl) if complete else None,
                               funding_status="MISSING", entry_long_notional_usd=str(current["long_notional"]),
                               net_bps_before_funding=str(pnl/current["long_notional"]*10000) if complete and current["long_notional"] else None,
                               exit_reason="NOT_CAPTURED", evidence_complete=complete))
            current = None
    flat = all(q == 0 for q in positions.values()) and not unknown and not unconfirmed
    if current or unknown or unconfirmed:
        current = current or dict(start=None, ids=[], cash={v:D(0) for v in positions}, fee=D(0))
        cycles.append(dict(candidate_id=cid, session_id=sid, cycle_id=sid+":"+str(len(cycles)+1),
                           status="UNKNOWN_ORDER" if unknown or unconfirmed else "OPEN", order_ids=";".join(current["ids"]),
                           qty_entropy=str(positions["entropy"]), qty_lighter=str(positions["lighter"]),
                           **times("started", current["start"]), funding_status="MISSING", evidence_complete=False))
    # Current order states are not backdated into historical checkpoints.
    inventory.append(dict(candidate_id=cid, session_id=sid, source="SNAPSHOT_CONFIRMED_INVENTORY",
                          entropy_qty=str(positions["entropy"]), lighter_qty=str(positions["lighter"]), net_base_qty=str(sum(positions.values())),
                          open_orders=sum(o["state"] not in FINAL for o in orders), unknown_orders=sum(o["state"] == "UNKNOWN" for o in orders),
                          attributable=not unconfirmed, reliably_valued=flat))
    return dict(cycles=cycles, inventory=inventory, equity=equity, flat=flat, unknown=unknown or unconfirmed,
                positions={k:str(v) for k,v in positions.items()}, fees=fee, cash=sum(cash.values()),
                pnl=sum(cash.values())-fee if flat else None)


def lifecycle(s, events, end):
    start = s["started"]
    if start is None or end is None:
        return None, None
    paused, since = 0, None
    for e in sorted(events, key=lambda e:(e["observed"], e["seq"])):
        ts = min(end, max(start, e["observed"]))
        if e["kind"] in ("OBSERVATION_PAUSE", "PROCESS_RESTART_OBSERVATION_INTERRUPTED", "PAPER_CLOCK_DISCONTINUITY") and since is None:
            since = ts
        if e["kind"] in ("OBSERVATION_RESUME", "OBSERVATION_END") and since is not None:
            paused += ts-since; since=None
    if since is not None:
        paused += end-since
    return paused, max(0, end-start-paused)


def evaluate(data, candidates=None, start=None, end=None, capital=None, observed_at=None):
    candidates = list(candidates or CANDIDATES)
    observed_at = time.time() if observed_at is None else observed_at
    tables = {k: [] for k in HEADERS}
    rules_out, events_out, calculations = [], [], []
    data = data or {k:[] for k in ("sessions", "events", "paper_orders", "paper_fills", "paper_signals")}
    for original in sorted(data["sessions"], key=lambda r:(r["created"],r["id"])):
        s = dict(original); s["rules"] = json.loads(s["rules"])
        if set(s["rules"]) - RULE_KEYS:
            raise ValueError("unexpected rule fields; export stopped rather than leak configuration")
        if start is not None and (s["ended"] or observed_at) < start or end is not None and s["created"] > end:
            continue
        cid, match, mismatch = classify(s["rules"], candidates)
        if cid is None:
            continue
        sid, r = s["id"], s["rules"]
        rule_hash = hashlib.sha256(canonical(r).encode()).hexdigest()
        mode = "PAPER_SESSION" if r.get("run_mode") == "PAPER" else "MINUTE_SIGNAL_OBSERVATION"
        orders = [o for o in data["paper_orders"] if o["session_id"] == sid]
        fills = [f for f in data["paper_fills"] if f["session_id"] == sid]
        events = [e for e in data["events"] if e["session_id"] == sid]
        if mode != "PAPER_SESSION" and (orders or fills):
            raise ValueError("observation session contains paper execution evidence")
        calc = cycles_and_inventory(s, orders, fills, cid)
        effective_end = s["ended"] if s["ended"] is not None else observed_at
        paused, active = lifecycle(s, events, effective_end)
        reasons = ["FUNDING_MISSING", "EQUITY_SERIES_INCOMPLETE", "SIGNAL_HISTORY_NOT_RETAINED", "MARKET_SESSION_COVERAGE_NOT_RETAINED"]
        if capital is None: reasons.append("CAPITAL_UNSPECIFIED")
        if s["started"] is None: reasons.append("SESSION_NOT_STARTED")
        if s["ended"] is None: reasons.append("SESSION_NOT_ENDED")
        if not calc["flat"]: reasons.append("INCOMPLETE_VALUATION")
        if calc["unknown"]: reasons.append("UNKNOWN_ORDER")
        if (start is not None and (s["started"] is None or s["started"] < start)) or (end is not None and effective_end > end):
            reasons.append("WINDOW_CLIPPED_REQUIRES_BOUNDARY_VALUATION")
        # Window filter selects intersecting sessions; do not silently clip inventory.
        rules_out.append(dict(candidate_id=cid, session_id=sid, raw_frozen_rules=r, rule_hash=rule_hash,
                              match_status=match, mismatch_fields=mismatch, evidence_type=mode))
        draining = next((e["observed"] for e in events if e["kind"] == "DURATION_REACHED_PAPER_DRAINING"), None)
        session_row = dict(candidate_id=cid, session_id=sid, symbol=r.get("symbol","SNDK"), evidence_type=mode,
                           match_status=match, mismatch_fields=";".join(mismatch), state=s["state"], rule_hash=rule_hash,
                           **times("created",s["created"]), **times("started",s["started"]),
                           **times("planned_end",s["started"]+r["duration_minutes"]*60 if s["started"] is not None else None),
                           **times("ended",s["ended"]), **times("draining",draining),
                           **times("last_entry",max((o["created"] for o in orders if not o["reduce_only"]),default=None)),
                           pause_count=sum(e["kind"]=="OBSERVATION_PAUSE" for e in events),
                           resume_count=sum(e["kind"]=="OBSERVATION_RESUME" for e in events), paused_seconds=paused,
                           active_seconds=active, end_reason=events[-1]["kind"] if s["ended"] is not None and events else None,
                           flat=calc["flat"] if mode=="PAPER_SESSION" else None, evidence_complete=False)
        tables["sessions"].append(session_row)
        for o in orders:
            f = next((f for f in fills if f["order_id"] == o["id"]),None)
            tables["orders"].append(dict(candidate_id=cid, session_id=sid, order_id=o["id"], client_id=o["id"],
                batch_id=o["batch"], venue=o["venue"], account_alias="paper:"+sid+":"+o["venue"], symbol=o["symbol"],
                side="BUY" if o["side"] else "SELL", reduce_only=o["reduce_only"], qty=o["qty"], limit_px=o["limit_px"],
                state=o["state"], truth_state=o["truth_state"], **times("intent",o["created"]),
                **times("first_fill",f["observed"] if f else None), timestamps_note="Only intent and fill observation times retained; no inferred send/ack/terminal timestamps"))
        for f in deduplicate(fills,"order_id"):
            tables["fills"].append(dict(candidate_id=cid,session_id=sid,fill_id=f["order_id"]+":fill",order_id=f["order_id"],
                venue=f["venue"],source="CONFIRMED_PAPER_FILL" if f["confirmed"] else "UNCONFIRMED_FAKE_EXCHANGE_TRUTH",
                qty=f["qty"],price=f["price"],fee_usd=f["fee"],fee_currency="USD_MODEL",confirmed=f["confirmed"],
                **times("observed",f["observed"]),slippage_bps=r["slippage_bps"],quantity_unit="MODEL_BASE",multiplier=1,
                quote_currency="USD_MODEL",contract_assumption="linear equal base; 0.000001 step; real equivalence unverified"))
        for e in events:
            events_out.append(dict(candidate_id=cid,session_id=sid,seq=e["seq"],kind=e["kind"],
                                   **times("observed",e["observed"]),payload=redact(json.loads(e["payload"]))))
        if mode == "PAPER_SESSION":
            for key, src in (("round_trips","cycles"),("inventory","inventory"),("equity_curve","equity")):
                tables[key].extend(calc[src])
            tables["funding"].append(dict(candidate_id=cid,session_id=sid,status="MISSING",source="No funding cash-flow ledger in schema v2"))
            tables["capital_schedule"].append(dict(candidate_id=cid,session_id=sid,**times("effective",s["started"]),
                allocated_capital_usd=str(capital) if capital is not None else None,currency="USD_MODEL",
                source="HYPOTHETICAL_CAPITAL" if capital is not None else "CAPITAL_UNSPECIFIED",hypothetical=capital is not None,shared_capital_verified=False))
        calculations.append(dict(cid=cid,s=s,match=match,mode=mode,calc=calc,reasons=reasons,active=active,paused=paused,rule_hash=rule_hash))
    for cid in candidates:
        related=[c for c in calculations if c["cid"]==cid]
        matches=[c for c in related if c["match"]=="MATCH" and c["mode"]=="PAPER_SESSION"]
        summary=dict(candidate_id=cid,symbol=CANDIDATES[cid]["symbol"],direction=CANDIDATES[cid]["direction"],
                     evidence_type="PAPER_SESSION" if matches else "NO_MATCHING_PAPER_SESSION",status="INSUFFICIENT_EVIDENCE" if matches else "NOT_RUN",
                     session_count=len(matches),funding_status="MISSING",capital_source="HYPOTHETICAL_CAPITAL" if capital is not None else "CAPITAL_UNSPECIFIED",
                     allocated_capital_usd=str(capital) if capital is not None else None,window_comparable=False,
                     frequency_rank_eligible=False,return_rank_eligible=False,conclusion="NEED_MORE_DATA")
        if not matches:
            summary["missing_reasons"]="NO_MATCHING_PAPER_SESSION;CAPITAL_UNSPECIFIED;FUNDING_MISSING" if capital is None else "NO_MATCHING_PAPER_SESSION;FUNDING_MISSING"
            if related: summary["missing_reasons"]+=";RULE_MISMATCH_OR_OBSERVATION_ONLY"
        else:
            cycles=[r for c in matches for r in c["calc"]["cycles"]]
            complete=[r for r in cycles if r["status"]=="COMPLETE"]
            os=[o for c in matches for o in data["paper_orders"] if o["session_id"]==c["s"]["id"]]
            fs=deduplicate([f for c in matches for f in data["paper_fills"] if f["session_id"]==c["s"]["id"] and f["confirmed"]],"order_id")
            reasons=sorted({x for c in matches for x in c["reasons"]})
            if len(matches)!=1: reasons.append("WINDOW_MISMATCH_OR_UNPROVEN_CONTINUOUS_COVERAGE")
            closed=all(c["s"]["ended"] is not None and c["s"]["started"] is not None and c["calc"]["flat"] for c in matches)
            pnl=sum((c["calc"]["pnl"] for c in matches),D(0)) if closed and not any("WINDOW_CLIPPED" in x for x in reasons) else None
            first=min((c["s"]["started"] for c in matches if c["s"]["started"] is not None),default=None)
            last=max((c["s"]["ended"] or observed_at for c in matches),default=None)
            days=(last-first)/86400 if first is not None and last>first else None
            apr=simple_apr(pnl,capital,first,last) if len(matches)==1 else None
            pnls=[D(r["pnl_before_funding_usd"]) for r in complete]
            largest=max((p for p in pnls if p>0),default=None)
            excluded=pnl-largest if pnl is not None and largest is not None else None
            holds=sorted(r["elapsed_seconds"] for r in complete)
            summary.update(rules_hash=";".join(sorted({c["rule_hash"] for c in matches})),**times("evaluation_start",first),**times("evaluation_end",last),observation_days=days,
                active_seconds=sum(c["active"] or 0 for c in matches),paused_seconds=sum(c["paused"] or 0 for c in matches),
                opening_batches=len({(o["session_id"],o["batch"]) for o in os if not o["reduce_only"]}),
                complete_round_trips=len(complete),incomplete_cycles=len(cycles)-len(complete),order_count=len(os),fill_count=len(fs),
                round_trips_per_day=len(complete)/days if days and len(matches)==1 else None,
                turnover_usd=str(sum((D(f["qty"])*D(f["price"]) for f in fs),D(0))),
                hold_median_seconds=(holds[len(holds)//2] if len(holds)%2 else (holds[len(holds)//2-1]+holds[len(holds)//2])/2) if holds else None,
                hold_p95_seconds=holds[min(len(holds)-1, max(0, int(len(holds)*.95+.999)-1))] if holds else None,
                gross_price_pnl_usd=str(sum((c["calc"]["cash"] for c in matches),D(0))) if pnl is not None else None,
                fees_usd=str(sum((c["calc"]["fees"] for c in matches),D(0))),pnl_before_funding_usd=str(pnl) if pnl is not None else None,
                annualization_type="HYPOTHETICAL" if capital is not None else "PAPER_DESCRIPTIVE",apr_before_funding=str(apr) if apr is not None else None,
                largest_winning_cycle_usd=str(largest) if largest is not None else None,worst_cycle_usd=str(min(pnls)) if pnls else None,
                pnl_excluding_largest_win_usd=str(excluded) if excluded is not None else None,
                apr_excluding_largest_win_before_funding=str(simple_apr(excluded,capital,first,last)) if excluded is not None and capital is not None and len(matches)==1 else None,
                average_cycle_net_usd=str(sum(pnls)/len(pnls)) if pnls else None,
                average_cycle_net_bps=str(sum(D(r["net_bps_before_funding"]) for r in complete)/len(complete)) if complete and all(r["net_bps_before_funding"] is not None for r in complete) else None,
                net_bps_denominator="per-cycle opening long-leg notional; equally weighted cycle bp",
                open_inventory=canonical({c["s"]["id"]:c["calc"]["positions"] for c in matches}),unknown_orders=any(c["calc"]["unknown"] for c in matches),
                missing_reasons=";".join(reasons),sample_warning="VERY_SMALL_SAMPLE" if len(complete)<=2 else "SHORT_PAPER_SAMPLE_NOT_PROOF_OF_STABILITY")
        tables["candidate_summary"].append(summary)
    return tables,rules_out,events_out


def write_csv(path, headers, rows):
    with path.open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=headers.split(),extrasaction="raise")
        w.writeheader();w.writerows(rows)


def select_database(repo, *, state_dir=None, db_path=None):
    """Explicit paths resolve from repo-root. No scan, newest-file choice or merge."""
    if state_dir is not None and db_path is not None:
        raise ValueError("state_dir and db_path are mutually exclusive")
    path = Path(db_path) if db_path is not None else Path(state_dir)/"sessions.sqlite" if state_dir is not None else Path(".web/session-workbench/sessions.sqlite")
    return (path if path.is_absolute() else Path(repo)/path).resolve(), (
        "EXPLICIT_DB_PATH" if db_path is not None else "EXPLICIT_STATE_DIR" if state_dir is not None else "DEFAULT_STATE_DIR")


def version_evidence(repo, files):
    """An extracted source bundle has no Git metadata; do not fabricate a HEAD."""
    base = dict(source_sha256={f:digest(repo/f) for f in files if (repo/f).exists()},
                branch=None,head=None,status=None,diff_sha256=None,git_status="GIT_UNAVAILABLE")
    try:
        def git(*args):
            return subprocess.check_output(["git",*args],cwd=repo,text=True,stderr=subprocess.DEVNULL).strip()
        if Path(git("rev-parse","--show-toplevel")).resolve() != repo.resolve():
            return base
        base.update(branch=git("branch","--show-current"),head=git("rev-parse","HEAD"),status=git("status","--short"),
                    diff_sha256=hashlib.sha256(subprocess.check_output(["git","diff","HEAD","--",*files],cwd=repo,stderr=subprocess.DEVNULL)).hexdigest(),
                    git_status="AVAILABLE")
    except (OSError,subprocess.CalledProcessError):
        # Source file hashes remain the provenance, not a guessed version.
        pass
    return base


def export(repo, output, *, start=None, end=None, candidates=None, capital=None, state_dir=None, db_path=None):
    repo,output=Path(repo).resolve(),Path(output).resolve()
    if start is not None and end is not None and end<=start: raise ValueError("end must follow start")
    if capital is not None and (not D(str(capital)).is_finite() or D(str(capital))<=0):raise ValueError("positive finite capital required")
    database,selection=select_database(repo,state_dir=state_dir,db_path=db_path)
    created=time.time();run=output/(datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex[:8])
    run.mkdir(parents=True,exist_ok=False)
    data,source=snapshot_rows(database)
    source.update(selection=selection,state_path_confirmation="NOT_CHECKED_BY_OFFLINE_EXPORTER",
                  scope="Only the explicitly selected/default database; other state directories not inferred or merged")
    tables,rules,events=evaluate(data,candidates,start,end,capital,created)
    if data is None:
        for row in tables["candidate_summary"]:
            row.update(status="INSUFFICIENT_EVIDENCE",missing_reasons="DATABASE_MISSING;CAPITAL_UNSPECIFIED;FUNDING_MISSING")
    for name,rows in tables.items():write_csv(run/(name+".csv"),HEADERS[name],rows)
    def js(name,value):(run/name).write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding="utf-8")
    js("rules.json",rules)
    js("candidate_definitions.json",[dict(candidate_id=c,version=1,expected_rules=dict(COMMON,**CANDIDATES[c]),
        max_loss_usd="READ_FROZEN_VALUE_NO_NEW_ASSUMPTION",cost_buffer_bps=str(cost_buffer(COMMON)),
        minimum_gross_bps=str(D(CANDIDATES[c]["entry_bps"])+cost_buffer(COMMON))) for c in (candidates or CANDIDATES)])
    (run/"events.ndjson").write_text("".join(canonical(e)+"\n" for e in events),encoding="utf-8")
    files=["entropy_arb/paper_session.py","entropy_arb/workbench.py","entropy_arb/session_reconciliation.py","entropy_arb/session_books.py","web/workbench.py","tools/export_candidate_reports.py","tests/test_candidate_export.py","SESSION_EXECUTION_REVIEW.md","SESSION_WORKBENCH.md"]
    provenance=version_evidence(repo,files)
    readme="""# 三候选 PAPER 账本评估

先看 candidate_summary.csv，再通过 session_id/order_id/cycle_id 追查账本。空数值=未知/不可计算，不是0；不存在的候选为NOT_RUN。原始冻结规则保留，规则不匹配记录仍导出但不混算。没有启动新Session，没有加载env或执行交易。快照使用只读源SQLite backup，包含WAL；源库不迁移、不恢复、不修改。原始数据库、真实账户证据和含账户的存储报告不打包。

当前只查询manifest.source.path指明的一个数据库。默认 .web/session-workbench/sessions.sqlite；可互斥指定--state-dir或--db-path，相对路径以--repo-root解析。不扫描最新库，不自动合并其他工作区。空账本只证明所选快照没有运行证据，不证明其他目录从未运行过。离线导出器本身不核查运行进程，实际路径确认必须有单独只读证据。窗口默认全部保留Session；--start/--end选择相交Session，保留完整生命周期，跨边界时阻止窗口损益/年化而不猜起始库存。没有把工程soak/test目录或分钟行情当PAPER成绩。mode=OBSERVATION只出生命周期，不出成交结果；不含LIVE或外部收益排名。

模型：线性等价base，乘数1，USD_MODEL，数量步长0.000001；真实合约等价性未验证。开仓=(short bid/long ask−1)*10000−[2*(feeE+feeL)+4*slip+funding_buffer]。退出=(short ask/long bid−1)*10000。滑点已入成交价，不再次扣；手续费按成交逐条扣；funding_buffer只筛信号，不记付款。

Funding没有现金流账本，因此after-funding损益和APR为空。没有资本字段，因此不取11/22美元作资本；只有显式--hypothetical-capital-usd才给假设资本折算，永不写回源库。APR是比例（0.073=7.3%），不复利，pnl/capital*365/实际日历天数。多个不连续Session不合成年化；不同窗口不排名。

完整周期按逐腿数量从0到0重建，不能成交条数除4。未确认成交以FAKE_TRUTH导出，不混入已确认损益；未知订单阻止完整结果。库存净和0不等于两腿全平。回撤因缺持续可靠的包含未实现权益观测而NOT_ESTIMABLE（CSV空）；fill点现金流不能替代权益曲线。信号触发次数/去重机会、缺样比例、盘段、订单发送/确认/终态时间和每周期退出原因未完整存储，留空/NOT_CAPTURED，不从相邻事件猜测。snapshot库存是快照时点，历史点不反填当前挂单状态。

到期不强行归零；持仓可进入DRAINING，真实ended另列。规则中的最大亏损保留冻结值；本任务未指定新值。命令式end也可能进入DRAINING但代码事件名仍为OBSERVATION_END，不能将其视为最终平仓证明。pause duration统计仅能覆盖已记录的生命周期事件，隐式暂停/休眠不能补猜。

下一步：只有用户明确批准最大亏损和运行时间后，通过8770建立冻结规则一致的有界PAPER Session，保留无成交、暂停、异常和未平仓结果。默认风险值不是批准证据。当前只允许一个未结束Session，三候选无法同期跑，顺序工程验证标WINDOW_MISMATCH。未来多个Session须预先定义campaign日历窗口、资本安排及空仓间隔证据，再讨论汇总APR，不删除等待时间。本工具未实现campaign汇总。补充Funding现金流、持续平仓侧估值、未实现权益及可审计终态时间后，再讨论完整净APR。历史回放须另标OFFLINE_MODEL_REPLAY并明确报价代理/延迟/缺口/尾仓估值；已有数据参与过选参，不能称独立样本外。本次不运行回放、不加入假设资本、不启动Session。
"""
    readme += "\n## 本次快照结论\n\n"
    readme += "|候选|状态|匹配PAPER Session|损益|资本|年化|\n|---|---|---:|---|---|---|\n"
    for row in tables["candidate_summary"]:
        readme += "|"+"|".join(str(row.get(k)) if row.get(k) is not None else "null（未知）" for k in ("candidate_id","status","session_count","pnl_before_funding_usd","allocated_capital_usd","apr_before_funding"))+"|\n"
    readme += "\n快照实际Session数量："+str(source.get("table_rows",{}).get("sessions","数据库缺失"))+"。未输出频率榜/收益榜：证据和窗口不足，三个候选均未获得可比较的完整净年化。\n"
    readme += "\n## 无Git环境复验\n\n解压后进入source目录，执行 `python -m pytest tests/test_candidate_export.py -q`（需pytest，测试与导出器本身只依赖Python标准库）。WAL测试独立建立合成schema，不导入watchlist/SessionStore。缺Git时manifest标GIT_UNAVAILABLE、HEAD为null，保留源码hash。合成测试只用于校验导出器，不能补造运行成绩。\n"
    (run/"README.md").write_text(readme,encoding="utf-8")
    validation="""# 口径与验证

Confirmed by Code：开仓/退出公式与任务书一致；6.8bp为成本预留；滑点入成交价格；Funding未记账；资本未采集。schema v2；冻结规则hash为原始JSON规范化SHA256（不增加缺失默认值）。Session窗口包含暂停，但expire()仅扫描OBSERVING；暂停跨过截止时点不会即时触发DRAINING，resume()会拒绝过期恢复，需显式end。这是实际实现限制，未静默修复。

Confirmed by Snapshot：参见manifest的表行数与candidate_summary；所有匹配/不匹配及观察Session均保留。每腿数量=已确认成交带方向累计，现金流=卖出收入−买入支出，flat时pnl_before_funding=现金流−费用。未确认truth不计收入。终态订单+两腿各零+确认完整才允许flat；缺终点估值不报完整收益。

Requires Runtime Validation：当前源码hash不能证明历史进程运行的是此源码；库未记录运行commit、签名规则批准、全部信号历史、资本、Funding、连续权益或逐步下单时间。相关字段为空。没有用mock/soak声称真实交易验收；没有LIVE结果。

测试命令：.venv-audit/Scripts/python.exe -m pytest tests/test_candidate_export.py -q
本包生成时测试结果另附test_results.txt；没有运行实盘、物理休眠或长期新Session。
"""
    (run/"validation.md").write_text(validation,encoding="utf-8")
    source_dir=run/"source"
    source_dir.mkdir()
    for f in files:
        if (repo/f).is_file():
            target=source_dir/f
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes((repo/f).read_bytes())
    js("manifest.json",dict(exporter_version=VERSION,generated_utc=iso(created),query_window=dict(start_epoch=start,end_epoch=end,selection="all retained intersecting sessions, no clipping"),
        runtime_version=provenance,historical_runtime_version_verified=False,source=source,
        excluded_sources=[".web/prelive-validation/*.state/sessions.sqlite: synthetic engineering soak", "test fixture databases", "market CSV: signal-only, no execution/capital evidence", "real account and execution databases"],
        redaction="No source DB/account tables/reports/env; event secret/account keys and address-like values redacted; paper aliases are session/venue stable",source_modified=False,
        files={f.relative_to(run).as_posix():dict(sha256=digest(f),rows=len(tables[f.stem]) if f.parent==run and f.stem in tables else len(events) if f.name=="events.ndjson" else None) for f in sorted(run.rglob("*")) if f.is_file()}))
    package(run)
    return run


def package(run):
    with zipfile.ZipFile(str(run)+".zip","w",zipfile.ZIP_DEFLATED) as z:
        for f in sorted(Path(run).rglob("*")):
            if f.is_file():z.write(f,f.relative_to(run))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo-root",type=Path,default=Path.cwd())
    p.add_argument("--output",type=Path,default=Path(".web/reports/candidate-evaluation"))
    source=p.add_mutually_exclusive_group()
    source.add_argument("--state-dir",type=Path,help="explicit PAPER state directory; relative to repo-root")
    source.add_argument("--db-path",type=Path,help="explicit PAPER SQLite path; relative to repo-root")
    p.add_argument("--start",help="UTC ISO8601 with timezone")
    p.add_argument("--end",help="UTC ISO8601 with timezone")
    p.add_argument("--candidates",nargs="+",choices=list(CANDIDATES))
    p.add_argument("--hypothetical-capital-usd",type=D)
    args=p.parse_args()
    def parse(value):
        if value is None:return None
        dt=datetime.fromisoformat(value.replace("Z","+00:00"))
        if dt.tzinfo is None:raise ValueError("timezone required")
        return dt.timestamp()
    result=export(args.repo_root,args.output,start=parse(args.start),end=parse(args.end),candidates=args.candidates,capital=args.hypothetical_capital_usd,state_dir=args.state_dir,db_path=args.db_path)
    print(str(result));print(str(result)+".zip")


if __name__=="__main__":main()
