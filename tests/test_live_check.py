"""End-to-end CLI workflow with injected transports, never real SDKs/accounts."""
import asyncio
from argparse import Namespace
from decimal import Decimal as D

import pytest

from entropy_arb.live_check import run
from entropy_arb.live_execution import LIVE_ACK
from entropy_arb.storage import RecoveryRequired


@pytest.fixture
def runtime(tmp_path,monkeypatch):
    monkeypatch.setattr('entropy_arb.live_check.require_manual_entry_evidence',lambda root,**kw:dict(synthetic_test_evidence=True))
    state=dict(hl=[],lighter=[],e=D(0),h=D(0),sends=0)
    env=tmp_path/'test.env'
    env.write_text('ENTROPY_HL_ACCOUNT=0x'+'1'*40+'\nLIGHTER_ACCOUNT_INDEX=7\n'
        'ENTROPY_LIVE_TEST=YES\nENTROPY_REVIEWED_COMMIT='+'a'*40+'\n'
        'LIGHTER_TRADE_FEE_SCALE=1000000\nLIGHTER_READ_TOKEN=synthetic\n')
    monkeypatch.setattr('entropy_arb.live_check.subprocess.check_output',
        lambda command,**kw:'a'*40 if command[1]=='rev-parse' else '')
    env.write_text(env.read_text()+'LIGHTER_API_KEY_INDEX=2\n')
    class Rest:
        def __init__(self,*a): self.token=None
        async def info(self,p):
            kind=p['type']
            if kind=='userAbstraction': return 'disabled'
            if kind=='spotClearinghouseState': return dict(balances=[])
            if kind=='allPerpMetas': return []  # Standard mode never consumes unified metadata.
            if kind=='perpDexs': return [None,dict(name='io')]
            if kind=='extraAgents':
                import time
                return [] if state.get('agent_invalid') else [dict(address='0x'+'2'*40,validUntil=int(time.time()*1000)+86400000)]
            if kind=='meta': return dict(universe=[dict(name='io:SNDK',szDecimals=2)])
            if kind=='l2Book': return dict(levels=[[dict(px=state.get('entropy_bid','1599.9'),sz='1')],[dict(px=state.get('entropy_ask','1600'),sz='1')]])
            if kind=='openOrders': return []
            if kind=='clearinghouseState': return dict(withdrawable='1000',assetPositions=[dict(position=dict(coin='io:SNDK',szi=str(state['e'])))])
            if kind=='orderStatus':
                order=next((r for r in state['hl'] if r['cloid']==p['oid']),None)
                return dict(status='order',order=dict(status='filled',order=order)) if order else dict(status='unknownOid')
            if kind=='userFillsByTime': return [dict(coin='io:SNDK',oid=r['oid'],tid=r['oid'],sz=r['qty'],px=r['price'],fee='0.001',feeToken='USDC') for r in state['hl']]
            raise AssertionError(kind)
        async def exchange(self,p):
            assert p['action']['type']=='order'
            for wire in p['action']['orders']:
                state['sends']+=1
                state['e']+=D(wire['s'])*(1 if wire['b'] else -1)
                state['hl'].append(dict(coin='io:SNDK',cloid=wire['c'],oid=len(state['hl'])+1,timestamp=1,
                    qty=wire['s'],price=wire['p'],origSz=wire['s'],limitPx=wire['p'],side='B' if wire['b'] else 'A',reduceOnly=wire['r']))
            return dict(status='ok')
        async def lighter(self,path,p):
            if path=='accountLimits': return dict(code=200,current_maker_fee_tick=state.get('fee_tick',0),current_taker_fee_tick=state.get('fee_tick',0))
            if path=='orderBooks': return dict(order_books=[dict(symbol='SNDK',status='active',market_type='perp',market_id=139,
                supported_size_decimals=4,supported_price_decimals=2,min_base_amount='.0035',min_quote_amount='10')])
            if path=='account': return dict(code=200,accounts=[dict(account_index=7,available_balance='1000',pending_order_count=0,
                positions=[dict(market_id=139,position=str(abs(state['h'])),sign=1 if state['h']>=0 else -1,pending_order_count=0)])])
            if path=='accountActiveOrders': return dict(code=200,orders=[])
            if path=='accountInactiveOrders': return dict(code=200,orders=state['lighter'],next_cursor='')
            if path=='orderBookOrders': return dict(code=200,bids=[dict(price=state.get('lighter_bid','1599'),remaining_base_amount='1')],asks=[dict(price=state.get('lighter_ask','1599.1'),remaining_base_amount='1')])
            if path=='trades':
                r=next(r for r in state['lighter'] if str(r['order_index'])==p['order_index_str'])
                ask=r['is_ask']; side='ask' if ask else 'bid'; other='bid' if ask else 'ask'
                trade=dict(trade_id=r['order_index'],market_id=139,is_maker_ask=not ask,
                    size=r['filled_base_amount'],price=r['price'],type='trade',taker_fee=state.get('raw_fee',1),maker_fee=0,
                    integrator_maker_fee=0,integrator_taker_fee=0)
                trade.update({side+'_account_id':7,side+'_id':r['order_index'],side+'_client_id':r['client_order_index'],
                    other+'_account_id':8,other+'_id':42,other+'_client_id':42})
                if state.get('missing_fees'):
                    for name in ('maker_fee','taker_fee','integrator_maker_fee','integrator_taker_fee'):trade.pop(name)
                if state.get('trade_identity_bad'):trade[side+'_client_id']+=1
                return dict(code=200,trades=[trade],next_cursor='')
            raise AssertionError(path)
    class Signer:
        async def create_order(self,**kw):
            state['sends']+=1
            qty=D(kw['base_amount']).scaleb(-4)
            filled=qty*(state.pop('next_exit_fraction',D(1)) if kw['reduce_only'] else D(1))
            state['h']+=filled*(-1 if kw['is_ask'] else 1)
            state['lighter'].append(dict(owner_account_index=7,market_index=139,order_index=len(state['lighter'])+100,
                client_order_index=kw['client_order_index'],initial_base_amount=str(qty),filled_base_amount=str(filled),
                remaining_base_amount=str(qty-filled),status='filled' if filled==qty else 'canceled',
                is_ask=kw['is_ask'],price=str(D(kw['price']).scaleb(-2)),reduce_only=kw['reduce_only']))
            return None,None,None
        def create_auth_token_with_expiry(self,**kw):
            assert kw['api_key_index']==2
            return 'synthetic',None
        async def close(self): pass
    async def signers(values):
        from types import SimpleNamespace
        return SimpleNamespace(address='0x'+'2'*40),lambda *a:{},Signer()
    monkeypatch.setattr('entropy_arb.live_check.RestTransport',Rest)
    monkeypatch.setattr('entropy_arb.live_check.make_signers',signers)
    def args(command,**kw):
        return Namespace(env_file=str(env),state_dir=str(tmp_path/'state'),command=command,ack=LIVE_ACK,**kw)
    return state,args,env


def test_auto_scope_cap_blocks_before_transaction_keys(runtime,monkeypatch):
    state,args,_=runtime
    from entropy_arb.auto_single_cycle import POLICY_HASH
    from entropy_arb.live_transport import read_operator_env
    def guarded(path,**kwargs):
        assert not kwargs.get('secrets'), 'automatic cap must fail before transaction keys'
        return read_operator_env(path,**kwargs)
    async def workflow():
        op=await run(args('prepare',key='entry',qty='.01',buy='lighter',price_entropy='1599.9',price_lighter='1599.1'))
        monkeypatch.setattr('entropy_arb.live_check.read_operator_env',guarded)
        with pytest.raises(RecoveryRequired,match='11 entry cap'):
            await run(args('send',operation=op['operation']['id'],_auto_scope=POLICY_HASH))
        assert state['sends']==0
    asyncio.run(workflow())


@pytest.mark.parametrize('direction',['SELL_ENTROPY','BUY_ENTROPY'])
def test_auto_scope_uses_real_dispatcher_contract_with_synthetic_venues(runtime,direction):
    state,args,_=runtime
    state.update(entropy_bid='100.12',entropy_ask='100.13',lighter_bid='99.99',lighter_ask='100')
    from entropy_arb.auto_single_cycle import policy_for,policy_hash
    scope=policy_hash(policy_for(direction))
    if direction=='BUY_ENTROPY':state.update(entropy_bid='99.99',entropy_ask='100',lighter_bid='100.12',lighter_ask='100.13')
    async def workflow():
        buy=direction=='BUY_ENTROPY'
        op=await run(args('prepare',key='auto-entry',qty='.1',buy='entropy' if buy else 'lighter',price_entropy='100.01' if buy else '100.11',price_lighter='100.11' if buy else '100.01'))
        first=await run(args('send',operation=op['operation']['id'],_auto_scope=scope,_auto_direction=direction))
        assert not first['evidence_errors'] and state['sends']==2
        assert state['e']>0 if buy else state['e']<0
        await run(args('send',operation=op['operation']['id'],_auto_scope=scope,_auto_direction=direction))
        assert state['sends']==2  # Replay never crosses SDK boundary again.
        close=await run(args('prepare-close',key='auto-exit',price_entropy='99.99' if buy else '100.14',price_lighter='100.14' if buy else '99.99'))
        await run(args('send',operation=close['operation']['id'],_auto_scope=scope,_auto_direction=direction))
        assert state['sends']==4 and state['e']==state['h']==0
    asyncio.run(workflow())


def test_auto_inspect_projects_exchange_quantity_and_known_fees(runtime):
    state,args,_=runtime
    async def workflow():
        op=await run(args('prepare',key='entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        await run(args('send',operation=op['operation']['id']))
        view=await run(args('auto-inspect'))
        assert view['positions_match'] and view['fees_complete'] and not view['evidence_errors']
        assert D(view['positions']['entropy'])==state['e']
        assert view['market_rules']['entropy']['size_decimals']==2
        state['missing_fees']=True
        view=await run(args('auto-inspect'))
        assert view['positions_match'] and not view['fees_complete']
        assert not view['evidence_errors']  # Quantity may be verified without financial settlement.
    asyncio.run(workflow())


def test_inspection_skips_funding_but_preflight_prepare_and_send_require_it(runtime,monkeypatch):
    state,args,_=runtime
    import entropy_arb.live_check as module
    original=module.entropy_available
    async def unavailable(*a,**kw):raise RecoveryRequired('synthetic collateral unavailable')
    async def workflow():
        monkeypatch.setattr(module,'entropy_available',unavailable)
        view=await run(args('auto-inspect'))
        assert view['collateral_verified'] is False and not view['operations']
        with pytest.raises(RecoveryRequired,match='collateral unavailable'):await run(args('preflight'))
        with pytest.raises(RecoveryRequired,match='collateral unavailable'):
            await run(args('prepare',key='blocked',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        monkeypatch.setattr(module,'entropy_available',original)
        plan=await run(args('prepare',key='valid',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        monkeypatch.setattr(module,'entropy_available',unavailable)
        with pytest.raises(RecoveryRequired,match='collateral unavailable'):await run(args('send',operation=plan['operation']['id']))
        assert state['sends']==0
    asyncio.run(workflow())


def test_attended_send_passes_frozen_policy_to_gate_before_signing(runtime,monkeypatch):
    from entropy_arb.auto_single_cycle import policy_from_rules,policy_hash
    state,args,_=runtime
    state.update(entropy_bid='100.12',entropy_ask='100.13',lighter_bid='99.99',lighter_ask='100')
    policy=policy_from_rules({'supervision':'ATTENDED_AWAKE'})
    seen=[]
    def gate(root,**kw):
        assert state['sends']==0
        assert kw['attended_policy']==policy
        assert not kw.get('manual_awake_only',False)
        seen.append(kw)
        raise RecoveryRequired('synthetic gate blocked')
    monkeypatch.setattr('entropy_arb.live_check.require_manual_entry_evidence',gate)
    async def workflow():
        op=await run(args('prepare',key='attended-entry',qty='.1',buy='lighter',price_entropy='100.11',price_lighter='100.01'))
        with pytest.raises(RecoveryRequired,match='synthetic gate blocked'):
            await run(args('send',operation=op['operation']['id'],_auto_scope=policy_hash(policy),_auto_policy=policy))
        assert seen and state['sends']==0
    asyncio.run(workflow())


def test_borrowed_auto_lease_preserves_lifetime_ownership(runtime):
    state,args,_=runtime
    from entropy_arb.ownership import AccountLease
    accounts=dict(entropy='0x'+'1'*40,lighter='7')
    first=AccountLease(accounts);second=AccountLease(accounts)
    assert first.acquire()
    try:
        asyncio.run(run(args('auto-inspect',_account_lease=first)))
        assert first.matches(accounts) and not second.acquire()
        with pytest.raises(RecoveryRequired,match='accounts owned'):
            asyncio.run(run(args('query')))
    finally:first.close();second.close()
    assert second.acquire();second.close()


def test_unknown_fees_do_not_trap_verified_inventory_or_fabricate_financial_fills(runtime):
    state,args,_=runtime
    state['missing_fees']=True
    async def workflow():
        plan=await run(args('prepare',key='entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        result=await run(args('send',operation=plan['operation']['id']))
        assert result['evidence_errors']  # Financial evidence remains incomplete.
        close=await run(args('prepare-close',key='exit',price_entropy='1599.9',price_lighter='1599.1'))
        assert all(leg['reduce_only'] for leg in close['operation']['legs'])
        result=await run(args('send',operation=close['operation']['id']))
        assert state['e']==state['h']==0 and result['evidence_errors']
        from entropy_arb.storage import Ledger
        ledger=Ledger(args('query').state_dir+'/ledger.sqlite')
        try:
            assert not list(ledger.db.execute("SELECT 1 FROM fills WHERE venue='lighter'"))
        finally:ledger.close()
        with pytest.raises(RecoveryRequired):
            await run(args('prepare',key='again',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
    asyncio.run(workflow())


def test_old_quantity_evidence_cannot_bypass_new_identity_failure(runtime):
    state,args,_=runtime
    async def workflow():
        plan=await run(args('prepare',key='entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        await run(args('send',operation=plan['operation']['id']))
        state['trade_identity_bad']=True
        with pytest.raises(RecoveryRequired):
            await run(args('prepare-close',key='unsafe-exit',price_entropy='1599.9',price_lighter='1599.1'))
        assert state['sends']==2
    asyncio.run(workflow())


def test_entry_evidence_gate_blocks_before_real_signer_loading(runtime,monkeypatch):
    state,args,_=runtime
    async def workflow():
        plan=await run(args('prepare',key='entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        def blocked(root,**kwargs):raise RecoveryRequired('synthetic missing validation')
        async def forbidden(*a):pytest.fail('signer constructed before validation gate')
        monkeypatch.setattr('entropy_arb.live_check.require_manual_entry_evidence',blocked)
        monkeypatch.setattr('entropy_arb.live_check.make_signers',forbidden)
        with pytest.raises(RecoveryRequired):await run(args('send',operation=plan['operation']['id']))
        assert state['sends']==0
    asyncio.run(workflow())


def test_manual_plan_send_replay_query_and_owned_close(runtime):
    state,args,_=runtime
    async def workflow():
        assert (await run(args('preflight')))['flat']
        plan=await run(args('prepare',key='entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        assert plan['sent'] is False and state['sends']==0
        op=plan['operation']['id']
        result=await run(args('send',operation=op))
        assert result['evidence_errors']==[] and state['sends']==2
        assert (await run(args('send',operation=op)))['replayed']
        assert state['sends']==2
        queried=await run(args('query'))
        assert queried['positions_observed_match'] and not queried['settlement_verified']
        close=await run(args('prepare-close',key='exit',price_entropy='1599.9',price_lighter='1599.1'))
        await run(args('send',operation=close['operation']['id']))
        assert state['sends']==4 and state['e']==state['h']==0
        queried=await run(args('query'))
        assert queried['positions_observed_match'] and not queried['settlement_verified']
        with pytest.raises(RecoveryRequired):
            await run(args('prepare',key='second-entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
    asyncio.run(workflow())


@pytest.mark.parametrize('qty,price',[('.02','1600'),('.01','1700')])
def test_cap_and_price_drift_block_before_any_transport(runtime,qty,price):
    state,args,_=runtime
    with pytest.raises(RecoveryRequired):
        asyncio.run(run(args('prepare',key='entry',qty=qty,buy='entropy',price_entropy=price,price_lighter='1599')))
    assert state['sends']==0


def test_external_position_never_adopted(runtime):
    state,args,_=runtime
    state['e']=D('.01')
    with pytest.raises(RecoveryRequired):
        asyncio.run(run(args('prepare',key='entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599')))
    assert state['sends']==0


def test_disabled_live_gate_does_not_construct_signers(runtime,monkeypatch):
    state,args,env=runtime
    env.write_text(env.read_text().replace('ENTROPY_LIVE_TEST=YES','ENTROPY_LIVE_TEST=NO'))
    async def forbidden(*a): pytest.fail('signer loaded before opt-in')
    monkeypatch.setattr('entropy_arb.live_check.make_signers',forbidden)
    with pytest.raises(RecoveryRequired): asyncio.run(run(args('send',operation='missing')))
    assert state['sends']==0


@pytest.mark.parametrize('fraction,remaining_qty',[('.5','.005'),('.99','.0001')])
def test_partial_exit_can_only_reduce_verified_remaining_position(runtime,fraction,remaining_qty):
    state,args,_=runtime
    async def workflow():
        plan=await run(args('prepare',key='entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        await run(args('send',operation=plan['operation']['id']))
        close=await run(args('prepare-close',key='exit1',price_entropy='1599.9',price_lighter='1599.1'))
        state['next_exit_fraction']=D(fraction)
        await run(args('send',operation=close['operation']['id']))
        assert state['e']==0 and state['h']==-D(remaining_qty)
        remaining=await run(args('prepare-close',key='exit2',price_entropy='1599.9',price_lighter='1599.1'))
        assert len(remaining['operation']['legs'])==1
        assert D(remaining['operation']['legs'][0]['qty'])==D(remaining_qty)
        await run(args('send',operation=remaining['operation']['id']))
        assert state['e']==state['h']==0 and state['sends']==5
        await run(args('send',operation=remaining['operation']['id']))
        assert state['sends']==5  # A completed tiny close cannot submit twice.
    asyncio.run(workflow())


def test_manual_executor_cannot_overlap_one_service_account(runtime,tmp_path):
    from entropy_arb.service import TradingService
    from fakes.venues import FakeVenue
    state,args,_=runtime
    async def workflow():
        venues=dict(entropy=FakeVenue(venue='entropy',account='0x'+'1'*40),
                    lighter=FakeVenue(venue='lighter',account='99'))
        service=TradingService(tmp_path/'other-service',simulation=True,venues=venues,books={})
        await service.start()
        try:
            with pytest.raises(RecoveryRequired,match='overlapping'):
                await run(args('preflight'))
            assert state['sends']==0
        finally: await service.close()
    asyncio.run(workflow())


def test_zero_only_fee_policy_rechecks_changed_tier_before_sending(runtime):
    state,args,env=runtime
    env.write_text(env.read_text().replace('LIGHTER_TRADE_FEE_SCALE=1000000','LIGHTER_TRADE_FEE_SCALE='))
    async def workflow():
        assert (await run(args('preflight')))['fee_policy']['allowed']
        plan=await run(args('prepare',key='entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        state['fee_tick']=1
        with pytest.raises(RecoveryRequired,match='nonzero fee'):
            await run(args('send',operation=plan['operation']['id']))
        assert state['sends']==0
        state['fee_tick']=0; state['raw_fee']=0
        result=await run(args('send',operation=plan['operation']['id']))
        assert not result['evidence_errors'] and state['sends']==2
    asyncio.run(workflow())


def test_unapproved_hl_key_blocks_both_legs_before_any_send(runtime):
    state,args,_=runtime
    async def workflow():
        plan=await run(args('prepare',key='entry',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        state['agent_invalid']=True
        with pytest.raises(RecoveryRequired,match='unexpired agent'):
            await run(args('send',operation=plan['operation']['id']))
        assert state['sends']==0
    asyncio.run(workflow())


def test_stale_unsent_plan_can_be_abandoned_without_losing_sent_evidence(runtime):
    state,args,_=runtime
    async def workflow():
        plan=await run(args('prepare',key='old',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        op=plan['operation']['id']
        assert (await run(args('abort-plan',operation=op)))['aborted']
        assert not (await run(args('abort-plan',operation=op)))['aborted']
        fresh=await run(args('prepare',key='fresh',qty='.01',buy='entropy',price_entropy='1600',price_lighter='1599'))
        await run(args('send',operation=fresh['operation']['id']))
        with pytest.raises(RecoveryRequired,match='send boundary'):
            await run(args('abort-plan',operation=fresh['operation']['id']))
        assert state['sends']==2
    asyncio.run(workflow())
