"""Frozen NBIS V0/V1 offline experiment. No account/runtime or env imports."""
import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path
import statistics
import zipfile

from research.nbis_reentry import v0_model, v1_model

MARKET_SHA256 = "eb059d4276bd1645a8c526ccd652b47f3baff383d273290ec60a89cb143e2ecf"
RULES = dict(symbol="NBIS",direction="BUY_ENTROPY",entry_net_bps=6,exit_residual_bps=2,
             fee_entropy_bps="0.9",fee_lighter_bps="0",slippage_per_leg_bps=1,
             funding_signal_reserve_bps=1,entry_cost_buffer_bps="6.8",max_order_per_leg_usd=11,
             lots=1,session_calendar_minutes=60,hypothetical_capital_usd=30,
             v1_change="After SESSION_DEADLINE flat, require valid low then a later valid high; gaps never reset",
             sample_qualification="EXPLORATORY_ALREADY_USED_FOR_SELECTION_NOT_FORWARD_TEST")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def timeout_successors(cycles):
    return [dict(exit_epoch=a["exit_epoch"],exit_utc=a["exit_utc"],next_entry_epoch=b["entry_epoch"],
                 next_entry_utc=b["entry_utc"],gap_minutes=(b["entry_epoch"]-a["exit_epoch"])/60)
            for a,b in zip(cycles,cycles[1:]) if a["exit_reason"]=="SESSION_DEADLINE"]


def summarize(version, delay, result, valid, missing):
    s = result["summary"]
    follows = timeout_successors(result["cycles"])
    return dict(version=version,delay_minutes=delay,evidence_type="OFFLINE_MODEL_REPLAY",data_start_utc=s["start_utc"],
        data_end_utc=s["end_utc"],sample_qualification=RULES["sample_qualification"],calendar_days=s["calendar_days"],
        valid_quote_minutes=valid,missing_calendar_minutes=missing,complete_round_trips=s["complete_round_trips"],
        target_exits=s["exit_reasons"].get("EXIT_THRESHOLD",0),deadline_exits=s["exit_reasons"].get("SESSION_DEADLINE",0),
        research_window_end_exits=s["exit_reasons"].get("RESEARCH_WINDOW_END",0),deadline_followed_by_another_entry=len(follows),
        deadline_reentry_within_1_min=sum(x["gap_minutes"]==1 for x in follows),deadline_reentry_within_3_min=sum(x["gap_minutes"]<=3 for x in follows),
        mean_hold_minutes=statistics.mean(c["hold_seconds"]/60 for c in result["cycles"]) if result["cycles"] else None,
        max_hold_minutes=s["max_hold_minutes"],pnl_before_funding_usd=s["pnl_before_funding_usd"],
        funding_status=s["actual_funding_status"],pnl_after_funding_usd=None,hypothetical_capital_usd=30,
        hypothetical_simple_apr_before_funding=s["hypothetical_simple_apr_before_funding"],actual_net_apr=None,
        sampled_drawdown_usd=s["sampled_mark_drawdown_usd_not_continuous"],open_inventory=s["remaining_open_inventory"],
        invalid_quote_minutes_while_holding=s["invalid_quote_minutes_while_holding"],longest_invalid_quote_gap_minutes=s["longest_invalid_quote_gap_while_holding_minutes"],
        fees_usd=s["fees_usd"],turnover_usd=s["turnover_usd"],blocked_proposal_minutes=len(result.get("blocked_intents",[])),
        final_gate_state=result.get("final_gate_state","NOT_APPLICABLE"))


def run(market, output, baseline):
    market, output, baseline = Path(market), Path(output), Path(baseline)
    if output.exists():
        raise ValueError("use a fresh output directory; previous evidence must remain intact")
    if sha(market) != MARKET_SHA256:
        raise ValueError("frozen exploratory dataset hash mismatch")
    output.mkdir(parents=True,exist_ok=False)
    # Freeze before opening the market data, and bind all implementation bytes.
    sources=[Path(__file__),Path(v0_model.__file__),Path(v1_model.__file__),Path(v1_model.__file__).with_name("gate.py")]
    frozen=dict(frozen_at_utc=datetime.now(timezone.utc).isoformat(),rules=RULES,market_sha256=sha(market),
                source_sha256={p.name:sha(p) for p in sources},live_or_paper_session_started=False)
    frozen["rules_by_version"]={v:dict(RULES,version=v,v1_change=RULES["v1_change"] if v=="V1" else None) for v in ("V0","V1")}
    frozen["rules_hash_by_version"]={v:hashlib.sha256(json.dumps(r,sort_keys=True,separators=(",",":")).encode()).hexdigest() for v,r in frozen["rules_by_version"].items()}
    v0_model.dump(frozen,output/"frozen_rules.json")
    with zipfile.ZipFile(market) as z:
        rows,start,end,quality=v0_model.load_rows(z,"logs/record-only/NBIS/minutes.csv")
    summaries=[];blocked=[];baseline_checks={}
    for delay in (0,1):
        for version,model in (("V0",v0_model),("V1",v1_model)):
            result=model.simulate(rows,start,end,"NBIS","BUY_ENTROPY",D(6),delay_minutes=delay,session_minutes=60,capital=D(30))
            if version=="V0":
                original=json.loads((baseline/f"NBIS_delay_{delay}.json").read_text(encoding="utf-8"))
                normalized=json.loads(json.dumps(result,default=lambda x:str(x) if isinstance(x,D) else x))
                if normalized != original:
                    raise ValueError("V0 changed: chronological control must equal accepted baseline")
                baseline_checks[str(delay)]=True
            for row in result.get("blocked_intents",[]):
                blocked.append(dict(version=version,intent_id=f"MODEL_V1:NBIS:delay{delay}:{row['epoch']}",
                    source_minute_ts=row["epoch"]-60,proposal_base_qty=v0_model.quantity(rows[row["epoch"]]),**row))
            result["deadline_successors"]=timeout_successors(result["cycles"])
            v0_model.dump(result,output/f"{version}_delay_{delay}.json")
            summaries.append(summarize(version,delay,result,len(rows),quality["missing_minutes"]))
    v0_model.dump(summaries,output/"comparison.json")
    with (output/"comparison.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(summaries[0]));w.writeheader();w.writerows(summaries)
    v0_model.dump(blocked,output/"blocked_intents.json")
    with (output/"blocked_intents.csv").open("w",encoding="utf-8-sig",newline="") as f:
        fields=list(blocked[0]) if blocked else ["version","intent_id","epoch","utc","source_minute_ts","reason"]
        w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(blocked)
    v0_model.dump(quality,output/"data_quality.json")
    v0_model.dump(dict(v0_semantically_unchanged=baseline_checks,completed_chronological_replays=4),output/"control_checks.json")
    return summaries


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--market-zip",type=Path,required=True)
    p.add_argument("--baseline-results",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    print(json.dumps(run(args.market_zip,args.output,args.baseline_results),ensure_ascii=False,default=str,indent=2))


if __name__=="__main__":main()
