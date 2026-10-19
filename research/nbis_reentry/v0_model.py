#!/usr/bin/env python3
"""Offline minute-close scenario study, NOT a replay of real/paper fills.

No network, API credentials, SQLite write, or trade execution. Reads a frozen
market-data ZIP. Prices/depth/latency not present in the file are not reconstructed.
The explicit scenario assumes fills of <=$11 at last bid/ask with 1bp adverse
slippage per leg. 60-minute calendar sessions are a model scheduling assumption.
The one-minute variant revalidates entries and reprices at the next minute;
it is a coarse persistence stress, not an exchange-latency simulation.
"""
from __future__ import annotations
import argparse, csv, hashlib, io, json, math, statistics, zipfile
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from datetime import datetime, timezone

D = Decimal
CANDIDATES = [
    ('SNDK', 'SELL_ENTROPY', D('4'), 'logs/minutes.csv'),
    ('DRAM', 'SELL_ENTROPY', D('4'), 'logs/record-only/DRAM/minutes.csv'),
    ('NBIS', 'BUY_ENTROPY', D('6'), 'logs/record-only/NBIS/minutes.csv'),
]
SLIP = D('0.0001')
FEE = {'entropy': D('0.00009'), 'lighter': D('0')}
BUDGET = D('11')
COST_BUFFER = D('6.8')
EXIT_THRESHOLD = D('2')
Q_STEP = D('0.000001')

def iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()

def decimal(value: object) -> D | None:
    try:
        n = D(str(value))
        return n if n.is_finite() else None
    except Exception:
        return None

def load_rows(z: zipfile.ZipFile, filename: str, max_samples: int = 60):
    raw = z.read(filename)
    all_rows = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
    grouped: dict[int, list[dict]] = {}
    for r in all_rows:
        ts = int(r['minute_ts'])
        grouped.setdefault(ts, []).append(r)
    result: dict[int, dict] = {}
    invalid_counts: dict[str, int] = {}
    reasons: dict[int, str] = {}
    for minute, group in sorted(grouped.items()):
        reason = ''
        if len(group) != 1:
            reason = 'ambiguous_duplicate_minute'
        r = group[0]
        values = {k: decimal(r.get(k)) for k in
                  ['entropy_bid', 'entropy_ask', 'hedge_bid', 'hedge_ask',
                   'samples', 'depth_ok_frac']}
        if not reason and any(v is None for v in values.values()):
            reason = 'missing_numeric_value'
        if not reason and not (48 <= values['samples'] <= max_samples):
            reason = 'sample_count_outside_range'
        if not reason and values['depth_ok_frac'] < D('0.8'):
            reason = 'aggregate_depth_coverage_below_80pct'
        if not reason and not (
            0 < values['entropy_bid'] < values['entropy_ask'] and
            0 < values['hedge_bid'] < values['hedge_ask']):
            reason = 'nonpositive_or_crossed_quotes'
        # Minute-end observation time; source does not retain exact quote times.
        t = minute + 60
        if reason:
            invalid_counts[reason] = invalid_counts.get(reason, 0) + 1
            reasons[t] = reason
            continue
        result[t] = {
            'entropy': {'bid': values['entropy_bid'], 'ask': values['entropy_ask']},
            'lighter': {'bid': values['hedge_bid'], 'ask': values['hedge_ask']},
        }
    start, end = min(grouped), max(grouped) + 60
    return result, start, end, {
        'raw_rows': len(all_rows), 'unique_minutes': len(grouped),
        'total_calendar_minutes': (end - start)//60,
        'missing_minutes': (end-start)//60-len(grouped),
        'valid_minutes': len(result), 'excluded_minutes': invalid_counts,
        'file_sha256': hashlib.sha256(raw).hexdigest(),
    }

def edges(book: dict, direction: str) -> tuple[D, D, str, str]:
    long = 'entropy' if direction == 'BUY_ENTROPY' else 'lighter'
    short = 'lighter' if long == 'entropy' else 'entropy'
    entry = (book[short]['bid']/book[long]['ask']-1)*10000
    exit_residual = (book[short]['ask']/book[long]['bid']-1)*10000
    return entry, exit_residual, long, short

def quantity(book: dict) -> D:
    return (BUDGET / max(b['ask'] for b in book.values()) / (1+SLIP)).quantize(Q_STEP, rounding=ROUND_DOWN)

def trade_cash(book: dict, direction: str, q: D, opening: bool):
    _, _, long, short = edges(book, direction)
    fills=[]; cash=D(0); fees=D(0); turnover=D(0)
    for venue in ['entropy','lighter']:
        buy = (venue == long) if opening else (venue == short)
        px = book[venue]['ask']*(1+SLIP) if buy else book[venue]['bid']*(1-SLIP)
        notional = q*px
        fee = notional*FEE[venue]
        cash += -notional if buy else notional
        fees += fee; turnover += notional
        fills.append({'venue':venue, 'side':'BUY' if buy else 'SELL',
                      'qty':q, 'price':px, 'notional':notional, 'fee':fee,
                      'reduce_only':not opening})
    return cash-fees, fees, turnover, fills

def simulate(rows: dict, start: int, end: int, symbol: str, direction: str,
             entry_threshold: D, *, delay_minutes: int, session_minutes: int,
             capital: D) -> dict:
    # One model lot; no add-on orders. No actual risk-limit configuration exists
    # in the empty ledger; no discretionary loss stop or margin liquidation model.
    interval = session_minutes*60
    realized=D(0);fees=D(0);turnover=D(0)
    inventory=None; pending_open=None; pending_close=None
    cycles=[]; fills=[]; equity=[]; orders=0
    n_trigger_minutes=0; run_count=0; previous_trigger_ts=None
    delayed_open_cancelled=0; invalid_inventory_minutes=0; longest_gap=0; this_gap=0
    max_equity=D(0); observed_mdd=D(0)
    n_samples=0
    for ts in range(start+60, end+1, 60):
        book=rows.get(ts)
        if inventory is not None and ts >= inventory['deadline'] and pending_close is None:
            pending_close={'due':ts+delay_minutes*60,'reason':'SESSION_DEADLINE'}
        if book is None:
            if pending_open is not None and ts >= pending_open['due']:
                pending_open=None; delayed_open_cancelled+=1
            if inventory is not None:
                invalid_inventory_minutes+=1; this_gap+=1;longest_gap=max(longest_gap,this_gap)
                inventory['missing_seen']=True
                equity.append({'epoch':ts,'utc':iso(ts),'equity_pnl_before_funding_usd':None,
                               'status':'OPEN_INVENTORY_NO_VALID_QUOTE'})
            # A known flat portfolio is still flat without a quote. No fills added.
            continue
        n_samples+=1;this_gap=0
        entry, exit_residual, long, short = edges(book,direction)
        qualified = entry >= entry_threshold+COST_BUFFER
        if qualified:
            n_trigger_minutes+=1
            if previous_trigger_ts != ts-60:run_count+=1
            previous_trigger_ts=ts
        else: previous_trigger_ts=None
        action=False
        if inventory is not None:
            inv=inventory
            if ts==end:
                pending_close={'due':ts,'reason':'RESEARCH_WINDOW_END'}
            elif pending_close is None and exit_residual<=EXIT_THRESHOLD:
                pending_close={'due':ts+delay_minutes*60,'reason':'EXIT_THRESHOLD'}
            if pending_close is not None and ts >= pending_close['due']:
                cf,fee,nt,leg_fills=trade_cash(book,direction,inv['qty'],False)
                pnl=inv['entry_cash']+cf
                realized+=pnl;fees+=fee;turnover+=nt
                reason=pending_close['reason']
                for f in leg_fills:
                    orders+=1;fills.append(dict(f,epoch=ts,utc=iso(ts),order_id=orders,
                                               cycle_id=len(cycles)+1,action='CLOSE'))
                total_cycle_fee=inv['entry_fees']+fee
                hold_sec=ts-inv['entry_epoch']
                cycles.append({
                    'cycle_id':len(cycles)+1,'symbol':symbol,'direction':direction,
                    'entry_epoch':inv['entry_epoch'],'entry_utc':iso(inv['entry_epoch']),
                    'exit_epoch':ts,'exit_utc':iso(ts),'qty':inv['qty'],
                    'entry_gross_bps':inv['entry_gross_bps'],
                    'exit_residual_bps':exit_residual,'entry_reference_notional_usd':inv['notional'],
                    'hold_seconds':hold_sec,'pnl_before_funding_usd':pnl,
                    'fees_usd':total_cycle_fee,'gross_price_pnl_usd':pnl+total_cycle_fee,
                    'net_bps_on_entry_buy_notional':pnl/inv['notional']*10000,
                    'notional_hours':inv['notional']*D(hold_sec)/3600,
                    'exit_reason':reason,'had_missing_quotes':inv['missing_seen'],
                    'max_sampled_adverse_pnl_usd':inv['mae'],
                })
                inventory=None;pending_close=None;pending_open=None;action=True
        if not action and inventory is None and ts < end:
            if pending_open is not None and ts >= pending_open['due']:
                proposal=pending_open;pending_open=None
                if ts==proposal['due'] and ts<proposal['deadline'] and qualified:
                    q=quantity(book)
                    cf,fee,nt,leg_fills=trade_cash(book,direction,q,True)
                    if q>0 and all(f['notional']<=BUDGET for f in leg_fills):
                        for f in leg_fills:
                            orders+=1;fills.append(dict(f,epoch=ts,utc=iso(ts),order_id=orders,
                                                       cycle_id=len(cycles)+1,action='OPEN'))
                        fees+=fee;turnover+=nt
                        notional=next(f['notional'] for f in leg_fills if f['side']=='BUY')
                        inventory={'qty':q,'entry_epoch':ts,'entry_cash':cf,'entry_fees':fee,
                                   'entry_gross_bps':entry,'notional':notional,
                                   'deadline':proposal['deadline'],'mae':D(0),'missing_seen':False}
                        action=True
                else:delayed_open_cancelled+=1
            # No same-minute re-arming after a canceled proposal.
            elif qualified:
                deadline=start+((ts-start)//interval+1)*interval
                if ts+delay_minutes*60<min(deadline,end):
                    if delay_minutes:
                        pending_open={'due':ts+delay_minutes*60,'deadline':deadline}
                    else:
                        q=quantity(book)
                        cf,fee,nt,leg_fills=trade_cash(book,direction,q,True)
                        if q>0 and all(f['notional']<=BUDGET for f in leg_fills):
                            for f in leg_fills:
                                orders+=1;fills.append(dict(f,epoch=ts,utc=iso(ts),order_id=orders,
                                                           cycle_id=len(cycles)+1,action='OPEN'))
                            fees+=fee;turnover+=nt
                            notional=next(f['notional'] for f in leg_fills if f['side']=='BUY')
                            inventory={'qty':q,'entry_epoch':ts,'entry_cash':cf,'entry_fees':fee,
                                       'entry_gross_bps':entry,'notional':notional,
                                       'deadline':deadline,'mae':D(0),'missing_seen':False}
                            action=True
        if inventory is not None:
            close_cf,_,_,_=trade_cash(book,direction,inventory['qty'],False)
            trade_mark=inventory['entry_cash']+close_cf
            inventory['mae']=min(inventory['mae'],trade_mark)
            current_equity=realized+trade_mark
            if (ts-60 not in rows) and ts>inventory['entry_epoch']:
                inventory['missing_seen']=True
        else:current_equity=realized
        max_equity=max(max_equity,current_equity)
        observed_mdd=max(observed_mdd,max_equity-current_equity)
        equity.append({'epoch':ts,'utc':iso(ts),'equity_pnl_before_funding_usd':current_equity,
                       'status':'MODEL_LIQUIDATION_VALUE' if inventory else 'FLAT'})
    days=D(end-start)/86400
    complete=len(cycles)
    wins=sum(c['pnl_before_funding_usd']>0 for c in cycles)
    losses=sum(c['pnl_before_funding_usd']<0 for c in cycles)
    largest=max((c['pnl_before_funding_usd'] for c in cycles),default=D(0))
    positive_largest=max(largest,D(0))
    pnl=realized if inventory is None else None
    nethours=sum((c['notional_hours'] for c in cycles),D(0))
    # Explicit hypothetical carry stress, not actual funding or the entry reserve.
    carry_stress_cost=nethours*D('0.5')/10000
    avg_bps=None
    if complete:
        avg_bps=realized/sum((c['entry_reference_notional_usd'] for c in cycles),D(0))*10000
    summary={
        'symbol':symbol,'direction':direction,'entry_net_bps':entry_threshold,
        'entry_gross_min_bps':entry_threshold+COST_BUFFER,'exit_residual_bps':EXIT_THRESHOLD,
        'scenario':'MINUTE_CLOSE_FILL_PROXY' if delay_minutes==0 else 'NEXT_MINUTE_REVALIDATED_PROXY',
        'session_minutes':session_minutes,'evidence_type':'OFFLINE_MODEL_REPLAY',
        'start_utc':iso(start),'end_utc':iso(end),'calendar_days':days,
        'hypothetical_capital_usd':capital,'max_order_per_leg_usd':BUDGET,
        'trigger_minutes':n_trigger_minutes,'consecutive_trigger_runs_not_independent_events':run_count,
        'complete_round_trips':complete,'winning_cycles':wins,'losing_cycles':losses,
        'remaining_open_inventory':inventory is not None,
        'pnl_before_funding_usd':pnl,'fees_usd':fees,'turnover_usd':turnover,
        'hypothetical_simple_apr_before_funding':None if pnl is None else pnl/capital*365/days,
        'average_net_bps_per_round_trip':avg_bps,
        'median_hold_minutes':statistics.median(c['hold_seconds']/60 for c in cycles) if complete else None,
        'max_hold_minutes':max((c['hold_seconds']/60 for c in cycles),default=None),
        'mean_round_trips_per_calendar_day':D(complete)/days,
        'sampled_mark_drawdown_usd_not_continuous':observed_mdd,
        'largest_winning_cycle_usd':positive_largest,
        'pnl_excluding_largest_win_before_funding_usd':None if pnl is None else pnl-positive_largest,
        'apr_excluding_largest_win_before_funding':None if pnl is None else (pnl-positive_largest)/capital*365/days,
        'hypothetical_adverse_carry_rate_bps_per_hour':D('0.5'),
        'hypothetical_carry_cost_usd':carry_stress_cost,
        'apr_after_hypothetical_carry_stress':None if pnl is None else (pnl-carry_stress_cost)/capital*365/days,
        'actual_funding_status':'UNVERIFIED_NOT_BOOKED','actual_net_apr':None,
        'exit_reasons':{r:sum(c['exit_reason']==r for c in cycles) for r in sorted({c['exit_reason'] for c in cycles})},
        'delayed_open_canceled':delayed_open_cancelled,
        'invalid_quote_minutes_while_holding':invalid_inventory_minutes,
        'longest_invalid_quote_gap_while_holding_minutes':longest_gap,
        'runtime_risk_limit_status':'NOT_REPRODUCED_NO_FROZEN_MAX_LOSS_VALUE',
    }
    return {'summary':summary,'cycles':cycles,'model_fills':fills,'sampled_model_equity':equity}

def dump(obj, path):
    path.write_text(json.dumps(obj,ensure_ascii=False,indent=2,
                              default=lambda x: str(x) if isinstance(x,D) else x),encoding='utf-8')

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market-zip',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--hypothetical-capital-usd',type=D,default=D('30'))
    args=parser.parse_args()
    if not args.hypothetical_capital_usd.is_finite() or args.hypothetical_capital_usd<=0:
        parser.error('hypothetical capital must be finite and positive')
    args.output.mkdir(parents=True,exist_ok=True)
    summaries=[]; quality={}; sensitivity=[]
    with zipfile.ZipFile(args.market_zip) as z:
        for symbol,direction,threshold,filename in CANDIDATES:
            rows,start,end,qual=load_rows(z,filename)
            quality[symbol]=qual
            for delay in [0,1]:
                res=simulate(rows,start,end,symbol,direction,threshold,
                             delay_minutes=delay,session_minutes=60,
                             capital=args.hypothetical_capital_usd)
                summaries.append(res['summary'])
                dump(res,args.output/f'{symbol}_delay_{delay}.json')
            # Session-phase/hold sensitivity; not parameter selection.
            for duration in [30,120]:
                res=simulate(rows,start,end,symbol,direction,threshold,
                             delay_minutes=0,session_minutes=duration,
                             capital=args.hypothetical_capital_usd)
                sensitivity.append(res['summary'])
            rows61,_,_,_=load_rows(z,filename,max_samples=61)
            for delay in [0,1]:
                res=simulate(rows61,start,end,symbol,direction,threshold,
                             delay_minutes=delay,session_minutes=60,
                             capital=args.hypothetical_capital_usd)
                res['summary']['sensitivity']='include_samples_61'
                sensitivity.append(res['summary'])
    dump(summaries,args.output/'summary.json');dump(sensitivity,args.output/'sensitivity.json')
    dump(quality,args.output/'data_quality.json')
    dump({'source_zip_sha256':hashlib.sha256(args.market_zip.read_bytes()).hexdigest(),
          'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
          'evidence_type':'OFFLINE_MODEL_REPLAY','note':'Not a Codex report, paper ledger, or real trading result.',
          'capital_is_hypothetical_not_approved_funding':True},args.output/'provenance.json')
    for s in summaries:
        print(s['symbol'],s['scenario'],'trades',s['complete_round_trips'],'pnl',s['pnl_before_funding_usd'],
              'APR',s['hypothetical_simple_apr_before_funding'],'reasons',s['exit_reasons'])

if __name__=='__main__':
    main()
