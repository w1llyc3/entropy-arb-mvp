"""Synthetic exchange views only: these tests never construct real signers."""
import asyncio
import copy
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from entropy_arb.auto_single_cycle import CycleJournal,SingleCycle,policy_from_rules
from entropy_arb.auto_live import run,validate_scope,validate_entry_market,limits
from entropy_arb.storage import RecoveryRequired


class Backend:
    def __init__(self):
        self.view=dict(operations=[],positions_match=True,evidence_errors=[],
            terminal_states=['filled','canceled','not_sent','rejected'],
            positions=dict(entropy='0',lighter='0'),quotes_valid=True,
            entropy_bid='100.12',entropy_ask='100.13',lighter_bid='99.99',lighter_ask='100',
            fees_complete=True,pnl_before_funding='0.01')
        self.sent=[];self.canceled=[];self.aborted=[];self.fail_send=False

    async def inspect(self):return copy.deepcopy(self.view)

    async def prepare_open(self,view):
        op=dict(id='entry',intent='open',state='INTENT_COMMITTED',legs=[
            dict(id=v,venue=v,outcome='open',submit_state='PREPARED') for v in ('entropy','lighter')])
        self.view['operations'].append(op);return op

    async def prepare_close(self,view,number):
        op=dict(id='exit'+str(number),intent='reduce',state='INTENT_COMMITTED',legs=[
            dict(id=v+'exit',venue=v,outcome='open',submit_state='PREPARED') for v in ('entropy','lighter')])
        self.view['operations'].append(op);return op

    async def send(self,operation):
        self.sent.append(operation)
        if self.fail_send:raise TimeoutError()
        op=next(o for o in self.view['operations'] if o['id']==operation)
        op['state']='EXECUTING'
        for l in op['legs']:l.update(outcome='filled',submit_state='REPORTED')
        self.view['positions']=dict(entropy='-.1',lighter='.1') if operation=='entry' else dict(entropy='0',lighter='0')

    async def cancel(self,leg):self.canceled.append(leg)
    async def abort(self,operation):
        self.aborted.append(operation)
        op=next(o for o in self.view['operations'] if o['id']==operation)
        op['state']='ABORTED'
        for l in op['legs']:l.update(outcome='not_sent',submit_state='REPORTED')


@pytest.fixture
def cycle(tmp_path):
    clock=[1000.]
    journal=CycleJournal(tmp_path/'cycle.sqlite',now=lambda:clock[0])
    backend=Backend();controller=SingleCycle(journal,backend,now=lambda:clock[0])
    controller.authorize(live_enabled=True)
    yield controller,backend,journal,clock
    journal.close()


def test_once_authorized_entry_and_exit_need_no_per_order_confirmation(cycle):
    c,b,j,t=cycle
    async def workflow():
        await asyncio.gather(c.tick(),c.tick())
        assert b.sent==['entry']
        b.view.update(entropy_bid='100',entropy_ask='100.001',lighter_bid='100',lighter_ask='100.01')
        await c.tick();assert b.sent==['entry','exit1']
        assert (await c.tick())['state']=='DONE'
        await c.tick();assert len(b.sent)==2
    asyncio.run(workflow())
    with pytest.raises(RecoveryRequired):c.authorize(live_enabled=True)


def test_manual_cycle_opens_without_signal_waits_for_close_and_replays_safely(tmp_path):
    policy=policy_from_rules({'run_mode':'REAL_MANUAL'})
    j=CycleJournal(tmp_path/'cycle.sqlite'); b=Backend(); c=SingleCycle(j,b,policy=policy)
    c.authorize(live_enabled=True)
    async def workflow():
        b.view['entropy_bid']='99.90'  # negative entry edge
        await asyncio.gather(c.tick(),c.tick())
        assert b.sent==['entry']
        # Even when the automatic exit signal is met, wait for operator close.
        b.view.update(entropy_bid='100',entropy_ask='100.001',lighter_bid='100',lighter_ask='100.01')
        await c.tick();assert b.sent==['entry']
        c.stop('OPERATOR_CLOSE');c.stop('OPERATOR_CLOSE')
        await c.tick();assert b.sent==['entry','exit1']
        assert (await c.tick())['state']=='DONE'
        await c.tick();assert len(b.sent)==2
    try:asyncio.run(workflow())
    finally:j.close()


def test_manual_mode_still_checks_slippage_and_risk(cycle):
    p=policy_from_rules({'run_mode':'REAL_MANUAL'})
    op=entry();books=dict(entropy=([(D('99.9'),D(1))],[(D('100'),D(1))]),
        lighter=([(D('100'),D(1))],[(D('100.1'),D(1))]))
    op['legs'][0]['limit_px']='99.9';op['legs'][1]['limit_px']='100.1'
    validate_entry_market(op,books,policy=p)
    op['legs'][1]['limit_px']='101'
    with pytest.raises(RecoveryRequired):validate_entry_market(op,books,policy=p)


@pytest.mark.parametrize('fault',['stale','unknown','restart','unknown_fee','imbalance'])
def test_manual_cycle_retains_safety_on_failure(tmp_path,fault):
    policy=policy_from_rules({'run_mode':'REAL_MANUAL'})
    j=CycleJournal(tmp_path/'cycle.sqlite');b=Backend();c=SingleCycle(j,b,policy=policy)
    c.authorize(live_enabled=True)
    async def workflow():
        if fault=='stale':
            b.view['quotes_valid']=False
            await c.tick();assert b.sent==[]
            return
        await c.tick();assert b.sent==['entry']
        if fault=='unknown':
            b.view['operations'][0]['legs'][0]['outcome']='unknown'
            await c.tick();assert b.sent==['entry'] and j.load()['entry_disabled']
        elif fault=='restart':
            recovered=SingleCycle(j,b,policy=policy);recovered.recover()
            await recovered.tick();assert b.sent==['entry','exit1']
        else:
            if fault=='unknown_fee':b.view['pnl_before_funding']=None
            else:b.view['positions']['lighter']='.05'
            await c.tick();assert b.sent==['entry','exit1']
    try:asyncio.run(workflow())
    finally:j.close()


@pytest.mark.parametrize('fault',['stale','below_signal','external_position','read_error'])
def test_unsafe_views_never_open(cycle,fault):
    c,b,j,t=cycle
    if fault=='stale':b.view['quotes_valid']=False
    elif fault=='below_signal':b.view['entropy_bid']='100.01'
    elif fault=='external_position':b.view['positions_match']=False
    else:b.view['evidence_errors']=['unknown order']
    asyncio.run(c.tick());assert not b.sent


def test_wait_expiry_is_not_a_successful_trade(cycle):
    c,b,j,t=cycle;t[0]+=3601
    assert asyncio.run(c.tick())['state']=='EXPIRED';assert not b.sent


@pytest.mark.parametrize('fault',['loss','unknown_fee','partial','stop','deadline'])
def test_owned_inventory_reduction_triggers(cycle,fault):
    c,b,j,t=cycle
    async def workflow():
        await c.tick()
        if fault=='loss':b.view['pnl_before_funding']='-.25'
        elif fault=='unknown_fee':b.view['pnl_before_funding']=None
        elif fault=='partial':b.view['positions']['lighter']='.05'
        elif fault=='stop':c.stop()
        else:t[0]+=3601
        await c.tick();assert b.sent==['entry','exit1']
    asyncio.run(workflow())


def test_unknown_never_replaces_or_reopens(cycle):
    c,b,j,t=cycle
    async def workflow():
        await c.tick()
        b.view['operations'][0]['legs'][0]['outcome']='unknown'
        await c.tick();await c.tick()
        assert b.sent==['entry'] and b.canceled==['entropy','entropy']
        assert j.load()['entry_disabled']
    asyncio.run(workflow())


def test_restart_only_queries_then_reduces_owned_inventory(cycle):
    c,b,j,t=cycle
    async def workflow():
        await c.tick()
        restarted=SingleCycle(j,b,now=lambda:t[0]);restarted.recover()
        await restarted.tick();assert b.sent==['entry','exit1']
    asyncio.run(workflow())


def test_send_timeout_consumes_entry_budget_and_aborts_only_proven_unsent(cycle):
    c,b,j,t=cycle;b.fail_send=True
    with pytest.raises(TimeoutError):asyncio.run(c.tick())
    assert j.load()['entry_used']
    c.recover();asyncio.run(c.tick())
    assert b.aborted==['entry'] and b.sent==['entry']
    assert asyncio.run(c.tick())['state']=='DONE'


def test_stale_position_never_exits_blindly(cycle):
    c,b,j,t=cycle
    async def workflow():
        await c.tick();b.view['quotes_valid']=False
        await c.tick();assert b.sent==['entry'] and j.load()['entry_disabled']
    asyncio.run(workflow())


def test_new_session_never_adopts_existing_ledger(cycle):
    c,b,j,t=cycle
    b.view['operations']=[dict(id='foreign')]
    b.view['positions']=dict(entropy='-.1',lighter='.1')
    assert asyncio.run(c.tick())['reason']=='UNOWNED_LEDGER_OPERATIONS'
    assert not b.sent and not j.load()['entry_used']


def test_changed_durable_policy_cannot_change_scope(cycle):
    c,b,j,t=cycle
    state=j.load();state['policy']['order_usd']='100';j.save(state,'TEST_TAMPER')
    with pytest.raises(RecoveryRequired):asyncio.run(c.tick())
    assert not b.sent


def test_reduction_budget_is_bounded(cycle):
    c,b,j,t=cycle
    asyncio.run(c.tick())
    s=j.load();s['exit_count']=4;s['entry_disabled']=True;j.save(s,'TEST')
    assert asyncio.run(c.tick())['reason']=='EXIT_BUDGET_EXHAUSTED'
    assert b.sent==['entry']


def entry():
    return dict(intent='open',legs=[dict(venue=v,market='SNDK',is_buy=v=='lighter',
        qty='.1',limit_px='100',reduce_only=False) for v in ('entropy','lighter')])


@pytest.mark.parametrize('fault',['cap','symbol','direction','unequal','nan','reduce_flag'])
def test_real_send_scope_rejects_policy_escape(fault):
    op=entry();leg=op['legs'][0]
    if fault=='cap':leg['limit_px']='111'
    elif fault=='symbol':leg['market']='NBIS'
    elif fault=='direction':leg['is_buy']=True
    elif fault=='unequal':leg['qty']='.09'
    elif fault=='nan':leg['qty']='NaN'
    else:leg['reduce_only']=True
    with pytest.raises(RecoveryRequired):validate_scope(op)


def test_entry_rechecks_touch_signal_and_adverse_price():
    op=entry();validate_scope(op)
    books=dict(entropy=([(D('100.12'),D(1))],[(D('100.13'),D(1))]),
        lighter=([(D('99.99'),D(1))],[(D('100'),D(1))]))
    op['legs'][0]['limit_px']='100.11';validate_entry_market(op,books)
    op['legs'][1]['limit_px']='100.02'
    with pytest.raises(RecoveryRequired):validate_entry_market(op,books)
    books['entropy']=([(D('100.01'),D(1))],[(D('100.02'),D(1))])
    with pytest.raises(RecoveryRequired):validate_entry_market(op,books)


def test_reduction_has_no_entry_dollar_cap():
    op=dict(intent='reduce',legs=[dict(market='SNDK',reduce_only=True,qty='1',limit_px='100')])
    validate_scope(op)


def test_default_status_does_not_read_env_or_construct_backend(tmp_path,monkeypatch):
    monkeypatch.setattr('entropy_arb.auto_live.read_operator_env',lambda *a,**k:pytest.fail('env read'))
    result=asyncio.run(run(SimpleNamespace(command='status',state_dir=tmp_path/'absent')))
    assert result==dict(mode='OFF',real_orders_sent_by_this_command=0)


def test_price_rounding_stays_within_one_bp():
    view=dict(entropy_bid='1350.12',entropy_ask='1350.13',lighter_bid='1350',lighter_ask='1350.01',
        market_rules={v:dict(price_decimals=2) for v in ('entropy','lighter')})
    px=limits(view)
    assert px['entropy']>=D(view['entropy_bid'])*D('.9999')
    assert px['lighter']<=D(view['lighter_ask'])*D('1.0001')


def test_buy_entropy_cycle_uses_reverse_signal_inventory_and_exit(tmp_path):
    j=CycleJournal(tmp_path/'buy.sqlite');b=Backend()
    c=SingleCycle(j,b,direction='BUY_ENTROPY');c.authorize(live_enabled=True)
    original=b.send
    async def send(op):
        await original(op)
        if op=='entry':b.view['positions']=dict(entropy='.1',lighter='-.1')
    b.send=send
    async def workflow():
        await c.tick();assert not b.sent  # SELL signal must never trigger BUY.
        b.view.update(entropy_bid='99.99',entropy_ask='100',lighter_bid='100.12',lighter_ask='100.13')
        await c.tick();assert b.sent==['entry']
        await c.tick();assert b.sent==['entry']  # Correct inventory signs are held.
        b.view.update(entropy_bid='100',entropy_ask='100.001',lighter_bid='100',lighter_ask='100.01')
        await c.tick();assert b.sent==['entry','exit1']
        assert (await c.tick())['state']=='DONE'
    try:asyncio.run(workflow())
    finally:j.close()


def test_direction_cannot_be_swapped_after_authorization(tmp_path):
    j=CycleJournal(tmp_path/'frozen.sqlite')
    try:
        SingleCycle(j,Backend(),direction='BUY_ENTROPY').authorize(live_enabled=True)
        other=SingleCycle(j,Backend(),direction='SELL_ENTROPY')
        with pytest.raises(RecoveryRequired):other.recover()
        with pytest.raises(RecoveryRequired):asyncio.run(other.tick())
    finally:j.close()


def test_buy_entropy_limits_scope_and_last_second_signal():
    view=dict(entropy_bid='99.99',entropy_ask='100',lighter_bid='100.12',lighter_ask='100.13',
        positions=dict(entropy='.1',lighter='-.1'),
        market_rules={v:dict(price_decimals=2) for v in ('entropy','lighter')})
    op=entry()
    for l in op['legs']:l['is_buy']=l['venue']=='entropy'
    prices=limits(view,direction='BUY_ENTROPY')
    for l in op['legs']:l['limit_px']=str(prices[l['venue']])
    validate_scope(op,'BUY_ENTROPY')
    with pytest.raises(RecoveryRequired):validate_scope(op,'SELL_ENTROPY')
    books={v:([(D(view[v+'_bid']),D(1))],[(D(view[v+'_ask']),D(1))]) for v in ('entropy','lighter')}
    validate_entry_market(op,books,'BUY_ENTROPY')
    close=limits(view,reducing=True,direction='BUY_ENTROPY')
    assert close['entropy']<=D(view['entropy_bid']) and close['lighter']>=D(view['lighter_ask'])
