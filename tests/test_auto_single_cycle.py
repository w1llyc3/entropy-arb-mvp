"""Synthetic exchange views only: these tests never construct real signers."""
import asyncio
import copy
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from entropy_arb.auto_single_cycle import CycleJournal,SingleCycle
from entropy_arb.auto_live import run,validate_scope,validate_entry_market,limits
from entropy_arb.storage import RecoveryRequired,ObservationUnavailable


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


def test_four_slow_reads_do_not_consume_budget_then_fresh_signal_opens_once(cycle):
    c,b,j,t=cycle
    original=b.inspect
    async def unavailable():raise ObservationUnavailable('OBSERVATION_WINDOW_TOO_WIDE')
    b.inspect=unavailable
    deadline=j.load()['deadline']
    for _ in range(4):
        t[0]+=9
        s=asyncio.run(c.tick())
        assert s['state']=='WAITING_EVIDENCE' and not s['entry_disabled'] and not s['entry_used']
        assert not b.sent and not b.view['operations'] and s['deadline']==deadline
    b.inspect=original
    t[0]=j.load()['next_read_at']
    b.view['quotes_valid']=False
    asyncio.run(c.tick());assert not b.sent
    b.view['quotes_valid']=True
    asyncio.run(c.tick());asyncio.run(c.tick())
    assert b.sent==['entry'] and j.load()['read_failures']==4
    assert j.db.execute("select count(*) from audit where kind='READ_RETRY_NO_ORDER'").fetchone()[0]==4


@pytest.mark.parametrize('boundary',['stop','deadline','restart','clock'])
def test_waiting_read_failure_cannot_erase_stop_deadline_or_recovery(cycle,boundary):
    c,b,j,t=cycle;original=b.inspect
    async def unavailable():raise ObservationUnavailable('READ_NETWORK_UNAVAILABLE')
    b.inspect=unavailable;asyncio.run(c.tick())
    if boundary=='stop':c.stop()
    elif boundary=='deadline':t[0]+=3601
    elif boundary=='restart':c.recover()
    else:c.stop('CLOCK_OR_SCHEDULER_INTERRUPTION')
    asyncio.run(c.tick());assert j.load()['entry_disabled']
    assert j.load()['state']=='RECOVERY_REQUIRED'  # Cannot declare flat from failed reads.
    b.inspect=original
    s=asyncio.run(c.tick())
    assert s['state']=='EXPIRED' and not b.sent
    assert s['termination_reason']


def test_read_failure_after_submission_keeps_budget_and_queries_unknown(cycle):
    c,b,j,t=cycle;asyncio.run(c.tick());original=b.inspect
    async def unavailable():raise ObservationUnavailable('READ_NETWORK_UNAVAILABLE')
    b.inspect=unavailable;asyncio.run(c.tick())
    assert j.load()['entry_used'] and j.load()['entry_disabled']
    b.inspect=original;b.view['operations'][0]['legs'][0]['outcome']='unknown'
    asyncio.run(c.tick());asyncio.run(c.tick())
    assert b.sent==['entry'] and b.canceled==['entropy','entropy']


@pytest.mark.parametrize('fault',['foreign','position','evidence'])
def test_fresh_read_after_wait_still_requires_clean_account_and_ledger(cycle,fault):
    c,b,j,t=cycle;original=b.inspect
    async def unavailable():raise ObservationUnavailable('OBSERVATION_WINDOW_TOO_WIDE')
    b.inspect=unavailable;asyncio.run(c.tick());b.inspect=original;t[0]=j.load()['next_read_at']
    if fault=='foreign':b.view['operations']=[dict(id='foreign')]
    elif fault=='position':b.view['positions_match']=False
    else:b.view['evidence_errors']=['unverified']
    s=asyncio.run(c.tick())
    assert s['state']=='RECOVERY_REQUIRED' and s['entry_disabled'] and not b.sent


def test_non_transient_read_error_is_not_retried_as_waiting(cycle):
    c,b,j,t=cycle
    async def invalid():raise RecoveryRequired('account identity mismatch')
    b.inspect=invalid
    with pytest.raises(RecoveryRequired):asyncio.run(c.tick())
    assert not b.sent and not j.load().get('read_failures')


def test_rate_limit_backoff_is_bounded_and_never_uses_cached_evidence(cycle):
    c,b,j,t=cycle;original=b.inspect;reads=[]
    async def unavailable():
        reads.append(t[0]);raise ObservationUnavailable('READ_RATE_LIMITED')
    b.inspect=unavailable;deadline=j.load()['deadline']
    for delay in (1,2,4,8,16,30,30):
        asyncio.run(c.tick())
        s=j.load();assert s['next_read_at']-t[0]==delay and s['deadline']==deadline
        count=len(reads);t[0]+=delay-.1
        asyncio.run(c.tick());assert len(reads)==count and not b.sent
        t[0]=s['next_read_at']
    b.inspect=original;asyncio.run(c.tick())
    assert b.sent==['entry'] and j.load()['consecutive_read_failures']==0


def test_stop_is_honored_during_read_backoff(cycle):
    c,b,j,t=cycle;original=b.inspect
    async def unavailable():raise ObservationUnavailable('READ_RATE_LIMITED')
    b.inspect=unavailable;asyncio.run(c.tick());b.inspect=original
    c.stop();s=asyncio.run(c.tick())
    assert s['state']=='EXPIRED' and s['termination_reason']=='OPERATOR_STOP' and not b.sent


def test_error_codes_preserve_local_cause_without_echoing_unknown_messages():
    from entropy_arb.auto_live import command_error_code
    assert command_error_code(RecoveryRequired('unified collateral coverage incomplete; no guessed funds'))=='UNIFIED_COLLATERAL_INCOMPLETE'
    assert command_error_code(ObservationUnavailable('READ_RATE_LIMITED'))=='READ_RATE_LIMITED'
    assert command_error_code(RecoveryRequired('untrusted-secret=do-not-log'))=='COMMAND_ERROR_RecoveryRequired'
    error=RecoveryRequired('unified collateral coverage incomplete; no guessed funds')
    error.__context__=ValueError('domain changed')
    assert command_error_code(error)=='UNIFIED_COLLATERAL_DOMAIN_CHANGED'
    error.__context__=ValueError('untrusted-secret=do-not-log')
    assert command_error_code(error)=='UNIFIED_COLLATERAL_INCOMPLETE'


def test_original_stop_cause_survives_flat_and_journal_reopen(cycle):
    import json
    c,b,j,t=cycle
    c.stop('COMMAND_ERROR_RecoveryRequired');c.stop('OPERATOR_STOP')
    s=asyncio.run(c.tick())
    assert s['reason']=='FLAT_CONFIRMED_BY_EXCHANGE'
    assert s['termination_reason']=='COMMAND_ERROR_RecoveryRequired'
    rows=j.db.execute("select detail from audit where kind='NEW_ENTRIES_DISABLED' order by seq").fetchall()
    assert json.loads(rows[0][0])['reason']=='COMMAND_ERROR_RecoveryRequired'


def test_legacy_audit_is_migrated_without_losing_prior_events(tmp_path):
    import sqlite3
    path=tmp_path/'legacy.sqlite'
    db=sqlite3.connect(path)
    db.execute('CREATE TABLE audit(seq INTEGER PRIMARY KEY,observed REAL NOT NULL,kind TEXT NOT NULL)')
    db.execute("INSERT INTO audit VALUES(1,1,'OLD_EVENT')");db.commit();db.close()
    j=CycleJournal(path)
    try:
        c=SingleCycle(j,Backend());c.authorize(live_enabled=True);c.stop('OPERATOR_STOP')
        assert j.db.execute('select kind,detail from audit where seq=1').fetchone()==('OLD_EVENT',None)
        assert j.load()['stop_reason']=='OPERATOR_STOP'
    finally:j.close()


@pytest.mark.parametrize('status,category,retry',[(503,'HTTP',True),(429,'HTTP',True),(None,'TimeoutError',True),(401,'HTTP',False),(None,'ClientConnectorCertificateError',False)])
def test_backend_only_classifies_retryable_read_transport_errors(tmp_path,status,category,retry):
    from entropy_arb.auto_live import RealBackend
    from entropy_arb.live_transport import ExchangeReadError
    b=RealBackend(None,tmp_path,None,None)
    async def failed(*a,**kw):raise ExchangeReadError('/account',status,category)
    b.call=failed
    with pytest.raises(ObservationUnavailable if retry else ExchangeReadError):asyncio.run(b.inspect())


def test_stop_while_waiting_does_not_open_even_if_signal_arrives(cycle):
    c,b,j,t=cycle
    c.stop('OPERATOR_STOP');c.stop('OPERATOR_STOP')
    assert asyncio.run(c.tick())['state']=='EXPIRED'
    assert b.sent==[] and j.load()['entry_disabled']


def test_stop_with_owned_inventory_reduces_once(cycle):
    c,b,j,t=cycle
    async def workflow():
        await c.tick()
        c.stop('OPERATOR_STOP');c.stop('OPERATOR_STOP')
        await c.tick();await c.tick()
        assert b.sent==['entry','exit1'] and j.load()['state']=='DONE'
    asyncio.run(workflow())


def test_stop_with_unknown_order_does_not_open_or_blindly_reduce(cycle):
    c,b,j,t=cycle
    async def workflow():
        await c.tick()
        b.view['operations'][0]['legs'][0]['outcome']='unknown'
        c.stop('OPERATOR_STOP')
        result=await c.tick()
        assert result['state']=='RECOVERY_REQUIRED' and result['entry_disabled']
        assert b.sent==['entry'] and b.canceled==['entropy']
    asyncio.run(workflow())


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

@pytest.fixture
def unlimited_cycle(tmp_path):
    from entropy_arb.auto_single_cycle import policy_from_rules
    clock=[100.];b=Backend();j=CycleJournal(tmp_path/'unlimited.sqlite')
    c=SingleCycle(j,b,now=lambda:clock[0],policy=policy_from_rules({'supervision':'ATTENDED_AWAKE','duration_minutes':0}))
    c.authorize(live_enabled=True)
    yield c,b,j,clock
    j.close()


def test_unlimited_wait_survives_days_then_completes_only_one_pair(unlimited_cycle):
    c,b,j,t=unlimited_cycle
    async def flow():
        b.view['quotes_valid']=False
        t[0]+=3*86400
        assert (await c.tick())['state']=='WAITING' and not b.sent
        assert j.load()['deadline'] is None
        b.view['quotes_valid']=True
        await c.tick();assert b.sent==['entry']
        t[0]+=3*86400
        await c.tick();assert b.sent==['entry']  # No time-only liquidation.
        b.view.update(entropy_bid='100',entropy_ask='100.001',lighter_bid='100',lighter_ask='100.01')
        await c.tick();assert b.sent==['entry','exit1']
        assert (await c.tick())['state']=='DONE'
        await c.tick();assert b.sent==['entry','exit1']
    asyncio.run(flow())


@pytest.mark.parametrize('fault',['loss','unknown_fee','partial','stop','restart','clock'])
def test_unlimited_retains_owned_exit_and_no_reentry(unlimited_cycle,fault):
    c,b,j,t=unlimited_cycle
    async def flow():
        await c.tick();t[0]+=86400
        if fault=='loss':b.view['pnl_before_funding']='-.25'
        elif fault=='unknown_fee':b.view['pnl_before_funding']=None
        elif fault=='partial':b.view['positions']['lighter']='.05'
        elif fault=='restart':c.recover()
        elif fault=='clock':c.stop('CLOCK_OR_SCHEDULER_INTERRUPTION')
        else:c.stop()
        await c.tick();assert b.sent==['entry','exit1']
        assert (await c.tick())['state']=='DONE'
        await c.tick();assert len(b.sent)==2
    asyncio.run(flow())


def test_unlimited_read_retry_can_be_stopped_without_an_order(unlimited_cycle):
    c,b,j,t=unlimited_cycle;original=b.inspect
    async def unavailable():raise ObservationUnavailable('READ_RATE_LIMITED')
    b.inspect=unavailable;t[0]+=86400
    assert asyncio.run(c.tick())['state']=='WAITING_EVIDENCE'
    c.stop();b.inspect=original
    assert asyncio.run(c.tick())['state']=='EXPIRED'
    assert not b.sent and not j.load()['entry_used']


def test_unlimited_unknown_does_not_resubmit(unlimited_cycle):
    c,b,j,t=unlimited_cycle
    asyncio.run(c.tick());b.view['operations'][0]['legs'][0]['outcome']='unknown'
    t[0]+=86400;asyncio.run(c.tick());asyncio.run(c.tick())
    assert b.sent==['entry'] and j.load()['entry_disabled']

@pytest.mark.parametrize('failed_read',[False,True])
def test_finite_deadline_is_rechecked_after_waiting_for_account(cycle,failed_read):
    c,b,j,t=cycle;original=b.inspect
    async def slow():
        t[0]+=3601
        if failed_read:raise ObservationUnavailable('READ_NETWORK_UNAVAILABLE')
        return await original()
    b.inspect=slow
    s=asyncio.run(c.tick())
    assert not b.sent and s['state'] in ('EXPIRED','RECOVERY_REQUIRED')


def test_proven_prepare_failure_retries_then_sends_only_once(cycle):
    from entropy_arb.storage import PrepareNotSent
    c,b,j,t=cycle
    original=b.prepare_open
    async def fail(view):raise PrepareNotSent('PREPARE_DEPTH_UNAVAILABLE')
    b.prepare_open=fail
    asyncio.run(c.tick())
    assert not j.load()['entry_used'] and not b.sent
    assert j.load()['reason']=='PREPARE_DEPTH_UNAVAILABLE'
    b.prepare_open=original;t[0]+=31
    asyncio.run(c.tick());assert b.sent==['entry']


def test_unclassified_prepare_failure_keeps_budget_for_recovery(cycle):
    c,b,j,t=cycle
    async def fail(view):raise RecoveryRequired('uncertain')
    b.prepare_open=fail
    with pytest.raises(RecoveryRequired):asyncio.run(c.tick())
    assert j.load()['entry_used'] and not b.sent
    c.recover();assert j.load()['entry_disabled']


def test_stop_after_proven_prepare_failure_never_retries(cycle):
    from entropy_arb.storage import PrepareNotSent
    c,b,j,t=cycle
    async def fail(view):raise PrepareNotSent('PREPARE_PRICE_MOVED')
    b.prepare_open=fail;asyncio.run(c.tick());c.stop()
    assert asyncio.run(c.tick())['state']=='EXPIRED'
    assert not b.sent


def test_auto_restart_read_exhaustion_never_sends_before_flat(cycle):
    from entropy_arb.auto_single_cycle import policy_from_rules
    c,b,j,t=cycle
    # Separate explicitly opted-in journal.
    j.db.execute('DELETE FROM cycle');c.policy=policy_from_rules({'supervision':'ATTENDED_AWAKE','auto_restart':True})
    from entropy_arb.auto_single_cycle import policy_hash
    c.policy_hash=policy_hash(c.policy);c.authorize(live_enabled=True)
    original=b.inspect
    async def fail():raise ObservationUnavailable('READ_NETWORK_UNAVAILABLE')
    b.inspect=fail
    for _ in range(12):t[0]+=31;asyncio.run(c.tick())
    assert j.load()['stop_reason']=='READ_RETRY_EXHAUSTED' and not b.sent
    b.inspect=original
    assert asyncio.run(c.tick())['state']=='EXPIRED'
