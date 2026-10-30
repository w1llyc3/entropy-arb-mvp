import asyncio
import json
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from entropy_arb.auto_single_cycle import policy_from_rules,policy_for,normalize_policy,SingleCycle,CycleJournal
from entropy_arb.auto_live import validate_scope,validate_entry_market,RealBackend,run
from entropy_arb.live_execution import LIVE_ACK
from entropy_arb.storage import RecoveryRequired
from web.workbench import create_app
from test_auto_single_cycle import Backend,entry
from test_live_sessions import manager


def rules(**updates):
    return dict(dict(symbol='SNDK',strategy='SPREAD',run_mode='REAL_AUTO',direction='SELL_ENTROPY',
        entry_bps=4,exit_bps=2,order_usd=11,max_inventory_usd=11,max_unhedged_usd=11,
        duration_minutes=60,duration_explicit=True,fee_entropy_bps=.9,fee_lighter_bps=0,slippage_bps=1,funding_buffer_bps=1,max_loss_usd=.25),**updates)


@pytest.mark.parametrize('updates',[
    {'order_usd':12},{'order_usd':True},{'order_usd':float('nan')},{'entry_bps':float('inf')},
    {'duration_minutes':1.5},{'duration_minutes':True},{'duration_minutes':-1},{'duration_minutes':1441},
    {'max_inventory_usd':5},{'max_unhedged_usd':5},{'slippage_bps':6},{'max_loss_usd':12},
    {'fee_entropy_bps':-1},{'fee_entropy_bps':True},{'symbol':'NBIS'},{'strategy':'PASSIVE'},
    {'env_file':'outside.env'},{'max_entries':100},
])
def test_invalid_parameters_never_become_execution_policy(updates):
    with pytest.raises(RecoveryRequired):policy_from_rules(rules(**updates))


def test_cost_budget_duration_and_numbers_are_canonical_and_validated():
    p=policy_from_rules(rules(entry_bps='7.00',duration_minutes=20,slippage_bps=.5,fee_entropy_bps=1,fee_lighter_bps=.2,funding_buffer_bps=2))
    assert p['entry_net_bps']=='7' and p['entry_wait_seconds']==1200
    assert D(p['cost_buffer_bps'])==D('6.4')
    assert normalize_policy(p)==p
    p['cost_buffer_bps']='0'
    with pytest.raises(RecoveryRequired):normalize_policy(p)


def test_controller_uses_edited_entry_exit_loss_and_deadline(tmp_path):
    p=policy_from_rules(rules(entry_bps=8,exit_bps=.5,max_loss_usd=.1,duration_minutes=2))
    clock=[1000.];j=CycleJournal(tmp_path/'cycle.sqlite');b=Backend()
    c=SingleCycle(j,b,policy=p,now=lambda:clock[0]);c.authorize(live_enabled=True)
    assert j.load()['deadline']==1120
    async def workflow():
        await c.tick();assert not b.sent  # 12 gross minus6.8 < edited8.
        b.view.update(entropy_bid='100.20',entropy_ask='100.21')
        await c.tick();assert b.sent==['entry']
        b.view.update(entropy_bid='100',entropy_ask='100.006',lighter_bid='100',lighter_ask='100.01')
        await c.tick();assert b.sent==['entry']  # 0.6 > edited exit0.5; old2 would exit.
        b.view['pnl_before_funding']='-.10'
        await c.tick();assert b.sent==['entry','exit1']
    try:asyncio.run(workflow())
    finally:j.close()


def test_dispatch_boundary_uses_custom_cap_and_signal_not_legacy_constants():
    op=entry();p=policy_from_rules(rules(order_usd=9,max_inventory_usd=9,max_unhedged_usd=9))
    with pytest.raises(RecoveryRequired,match='9 entry cap'):validate_scope(op,policy=p)
    books=dict(entropy=([(D('100.12'),D(1))],[(D('100.13'),D(1))]),
        lighter=([(D('99.99'),D(1))],[(D('100'),D(1))]))
    for l in op['legs']:l['limit_px']='100.11' if l['venue']=='entropy' else '100.01'
    validate_entry_market(op,books)
    with pytest.raises(RecoveryRequired):validate_entry_market(op,books,policy=policy_from_rules(rules(entry_bps=8)))


def test_backend_sizes_order_from_custom_amount_and_passes_full_policy(tmp_path,monkeypatch):
    p=policy_from_rules(rules(order_usd=10.5,direction='BUY_ENTROPY'))
    captured=[]
    async def collect(*a,**k):return {'synthetic':True}
    monkeypatch.setattr('tools.prelive_readonly.collect',collect)
    monkeypatch.setattr('entropy_arb.auto_live.require_manual_entry_evidence',lambda *a,**k:None)
    async def command(args):
        captured.append(args)
        return dict(operation=dict(id='entry',intent='open',legs=[dict(venue=v,market='SNDK',is_buy=v==args.buy,reduce_only=False,qty=args.qty,limit_px=getattr(args,'price_'+v)) for v in ('entropy','lighter')]))
    monkeypatch.setattr('entropy_arb.auto_live.command',command)
    backend=RealBackend(tmp_path/'synthetic.env',tmp_path,None,SimpleNamespace(accounts={}),policy=p)
    view=dict(entropy_bid='100',entropy_ask='100.01',lighter_bid='100.2',lighter_ask='100.21',market_rules={v:dict(size_decimals=4,price_decimals=2) for v in ('entropy','lighter')})
    asyncio.run(backend.prepare_open(view));args=captured[0]
    assert args.buy=='entropy' and args._auto_policy==p
    assert D(args.qty)*max(D(args.price_entropy),D(args.price_lighter))<=D('10.5')
    assert D(args.qty)>D('.1')


def test_api_preview_and_start_freeze_same_parameters_and_worker_file(tmp_path):
    holders=[]
    def factory(path,env):
        service,launched=manager(path);holders.append((service,launched));return service
    r=rules(entry_bps=8,max_loss_usd=.15,duration_minutes=20,direction='BUY_ENTROPY')
    with TestClient(create_app(state_dir=tmp_path/'ui',data_root=tmp_path,live_factory=factory)) as client:
        preview=client.post('/api/live/preview',json={'rules':r});assert preview.status_code==200
        assert not holders[0][1]
        result=client.post('/api/live/start',json={'key':'custom-start','rules':r});assert result.status_code==200
        assert result.json()['policy']==preview.json()['policy']
        argv=holders[0][1][0][0];path=argv[argv.index('--policy-file')+1]
        from pathlib import Path
        assert json.loads(Path(path).read_text())==result.json()['policy']
        changed=dict(r,entry_bps=9)
        assert client.post('/api/live/start',json={'key':'custom-start','rules':changed}).status_code==409
        assert len(holders[0][1])==1


def test_modified_policy_file_is_blocked_before_env_or_keys(tmp_path,monkeypatch):
    path=tmp_path/'policy.json';path.write_text(json.dumps(policy_from_rules(rules())))
    monkeypatch.setattr('entropy_arb.auto_live.read_operator_env',lambda *a,**k:pytest.fail('must not read env'))
    args=SimpleNamespace(command='run',state_dir=tmp_path,accept_real_orders=LIVE_ACK,
        policy_file=path,policy_hash='incorrect',direction='SELL_ENTROPY')
    with pytest.raises(RecoveryRequired,match='changed after authorization'):asyncio.run(run(args))


def test_legacy_duration_requires_explicit_new_choice():
    assert policy_from_rules({})['entry_wait_seconds']==0
    assert policy_from_rules({'duration_minutes':60})['entry_wait_seconds']==0
    assert policy_from_rules({'duration_minutes':60,'duration_explicit':False})['entry_wait_seconds']==0
    assert policy_from_rules({'duration_minutes':20,'duration_explicit':True})['entry_wait_seconds']==1200
    assert normalize_policy(policy_for())['entry_wait_seconds']==3600
