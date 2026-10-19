"""Offline synthetic controls; not strategy performance evidence."""
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path

from research.nbis_reentry import v0_model, v1_model
from research.nbis_reentry.gate import DeadlineReentryGate


def book(high=True):
    return {'entropy':{'bid':D('100'),'ask':D('100.01')},
            'lighter':{'bid':D('100.3') if high else D('100'),
                       'ask':D('100.31') if high else D('100.01')}}


def simulate(model, rows, delay=0, end=960):
    return model.simulate(rows,0,end,'NBIS','BUY_ENTROPY',D(6),
                          delay_minutes=delay,session_minutes=4,capital=D(30))


def test_continuously_high_does_not_reopen_after_deadline():
    rows={ts:book() for ts in range(60,961,60)}
    old=simulate(v0_model,rows);new=simulate(v1_model,rows)
    assert old['summary']['complete_round_trips']>1
    assert new['summary']['complete_round_trips']==1
    assert new['blocked_intents'] and new['final_gate_state']=='WAIT_FOR_LOW'


def test_valid_low_and_later_high_can_reenter():
    rows={ts:book() for ts in range(60,961,60)};rows[300]=book(False)
    new=simulate(v1_model,rows)
    assert new['cycles'][1]['entry_epoch']==360
    assert [e['kind'] for e in new['gate_events']][:3]==[
        'DEADLINE_FLAT_GATE_ARMED','VALID_SIGNAL_BELOW_THRESHOLD','VALID_SIGNAL_RETRIGGERED']


def test_missing_quote_does_not_reset_waiting():
    rows={ts:book() for ts in range(60,961,60)};del rows[300];del rows[360]
    new=simulate(v1_model,rows)
    assert new['summary']['complete_round_trips']==1
    assert all(e['kind']!='VALID_SIGNAL_BELOW_THRESHOLD' for e in new['gate_events'])


def test_threshold_equal_is_high_strictly_below_is_reset_and_later_quote_required():
    g=DeadlineReentryGate(D(6));g.after_deadline(D(6),100)
    assert not g.observe(D(6),200) and g.state=='WAIT_FOR_LOW'
    assert not g.observe(D('5.999999'),300) and g.state=='WAIT_FOR_HIGH'
    assert not g.observe(D(6),300)
    assert g.observe(D(6),400)


def test_checkpoint_keeps_wait_state_and_missing_quote_is_not_restart_reset():
    g=DeadlineReentryGate(D(6));g.after_deadline(D(7),100)
    checkpoint=json.loads(json.dumps(g.checkpoint()))
    restored=DeadlineReentryGate(D(6),checkpoint)
    assert not restored.observe(None,200)
    assert not restored.observe(D(8),300)
    assert restored.state=='WAIT_FOR_LOW'


def test_valid_low_on_deadline_exit_counts_but_never_same_quote_reopen():
    rows={ts:book() for ts in range(60,961,60)};rows[240]=book(False)
    new=simulate(v1_model,rows)
    assert new['cycles'][0]['exit_epoch']==240
    assert new['cycles'][1]['entry_epoch']==300
    assert new['gate_events'][0]['state']=='WAIT_FOR_HIGH'


def test_deadline_exit_and_first_cycle_costs_unchanged():
    rows={ts:book() for ts in range(60,961,60)}
    old=simulate(v0_model,rows);new=simulate(v1_model,rows)
    assert new['cycles'][0]==old['cycles'][0]
    c=new['cycles'][0]
    assert c['exit_reason']=='SESSION_DEADLINE' and c['fees_usd']>0
    assert c['pnl_before_funding_usd']<0
    assert new['summary']['actual_net_apr'] is None


def test_next_minute_still_revalidates_after_new_crossing():
    rows={ts:book() for ts in range(60,1201,60)}
    # Close300, low360/high420 reset; due480 is barred by the boundary.
    # A later proposal540 is due600, when the signal has disappeared.
    rows[360]=book(False);rows[480]=book(False);rows[600]=book(False)
    new=simulate(v1_model,rows,delay=1,end=1200)
    assert all(c['entry_epoch']!=480 for c in new['cycles'])
    assert all(c['entry_epoch']!=600 for c in new['cycles'])
    assert new['summary']['delayed_open_canceled']>=1


def test_open_tail_kept_when_end_has_no_valid_quote():
    new=simulate(v1_model,{60:book()},end=120)
    assert new['summary']['remaining_open_inventory']
    assert new['summary']['pnl_before_funding_usd'] is None
    assert new['summary']['hypothetical_simple_apr_before_funding'] is None


def test_original_v0_bytes_frozen():
    assert hashlib.sha256(Path(v0_model.__file__).read_bytes()).hexdigest()==(
        'b820f70e31849686ccc6066ee4590672c051f5752326b858d8b83db2b9b6b0ce')
