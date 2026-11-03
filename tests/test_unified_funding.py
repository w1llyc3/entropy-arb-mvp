"""Synthetic cross-DEX collateral evidence; never signs or sends."""
import asyncio
import copy
import time
from decimal import Decimal as D

import pytest

from entropy_arb.live_check import entropy_available
from entropy_arb.storage import RecoveryRequired


class Rest:
    def __init__(self):
        self.mode='unifiedAccount'
        self.catalog=[None,{'name':'io'},{'name':'other'}]
        self.spot={'balances':[dict(coin='USDC',token=0,total='99.810698',hold='0')]}
        empty=dict(time=int(time.time()*1000),assetPositions=[],
                   marginSummary=dict(totalMarginUsed='0'),crossMaintenanceMarginUsed='0')
        self.states={name:copy.deepcopy(empty) for name in ('','io','other')}
        self.orders={name:[] for name in self.states}
        self.tokens={name:0 for name in self.states}
        self.calls=[]

    async def info(self,p):
        self.calls.append(p)
        kind=p['type']; name=p.get('dex','')
        if kind=='userAbstraction': return self.mode
        if kind=='perpDexs': return self.catalog
        if kind=='allPerpMetas':return [dict(collateralToken=self.tokens[n],universe=[dict(name=n+':TEST' if n else 'TEST')]) for n in ('','io','other')]
        if kind=='spotClearinghouseState': return self.spot
        if kind=='meta': return dict(collateralToken=self.tokens[name])
        if kind=='clearinghouseState': return self.states[name]
        if kind=='openOrders': return self.orders[name]
        raise AssertionError(kind)


def read(rest):
    return asyncio.run(entropy_available(rest,'synthetic-public-account',dict(withdrawable='0')))


def position(margin,pnl='0',kind='cross'):
    return dict(position=dict(marginUsed=margin,unrealizedPnl=pnl,leverage=dict(type=kind)))


def test_unified_spot_balance_is_not_zero_io_withdrawable():
    assert read(Rest())==D('99.810698')


def test_reserves_other_dex_shared_margin_orders_and_losses_not_profits():
    r=Rest();r.spot['balances'][0]['hold']='5'
    r.states['']['assetPositions']=[position('10','-2')]
    r.states['other']['assetPositions']=[position('7','9','isolated')]
    r.states['other']['marginSummary']['totalMarginUsed']='8'
    r.states['io']['crossMaintenanceMarginUsed']='3'
    r.orders['other']=[dict(sz='0.1',limitPx='100')]
    assert read(r)==D('99.810698')-5-12-8-3-10


def test_different_collateral_dex_does_not_consume_usdc():
    r=Rest();r.tokens['other']=1
    r.states['other']['assetPositions']=[position('1000','-1000')]
    r.orders['other']=[dict(sz='1',limitPx='1000')]
    assert read(r)==D('99.810698')


def test_exhausted_funds_clamp_to_zero_not_negative_or_borrowed():
    r=Rest();r.orders['io']=[dict(sz='1',limitPx='1000')]
    assert read(r)==0


def test_standard_keeps_separate_io_balance_without_using_spot():
    r=Rest();r.mode='disabled'
    assert asyncio.run(entropy_available(r,'synthetic',dict(withdrawable='12')))==12
    assert len(r.calls)==4


@pytest.mark.parametrize('mode',['portfolioMargin',None,'unknown','dexAbstraction'])
def test_unsupported_mode_cannot_fall_back_to_zero_or_spot(mode):
    r=Rest();r.mode=mode
    with pytest.raises(RecoveryRequired,match='unsupported'): read(r)


@pytest.mark.parametrize('damage',[
    lambda r:r.spot['balances'].clear(),
    lambda r:r.spot['balances'].append(copy.deepcopy(r.spot['balances'][0])),
    lambda r:r.spot['balances'][0].update(total='NaN'),
    lambda r:r.spot['balances'][0].update(hold='-1'),
    lambda r:r.states['other'].pop('crossMaintenanceMarginUsed'),
    lambda r:r.states['other'].update(time=0),
    lambda r:r.states['other'].update(assetPositions=None),
    lambda r:r.catalog.append(dict(name='io')),
    lambda r:r.orders.update(other=[dict(sz='1')]),
    lambda r:r.tokens.update(io=1),
])
def test_incomplete_evidence_cannot_credit_funds(damage):
    r=Rest();damage(r)
    with pytest.raises((RecoveryRequired,ValueError)): read(r)


def test_account_mode_change_during_read_cannot_credit_funds():
    r=Rest();original=r.info; reads=0
    async def info(p):
        nonlocal reads
        if p['type']=='userAbstraction':
            reads+=1
            if reads==2:return 'disabled'
        return await original(p)
    r.info=info
    with pytest.raises(RecoveryRequired):read(r)


def test_catalog_change_during_read_cannot_omit_new_shared_exposure():
    r=Rest();original=r.info; reads=0
    async def info(p):
        nonlocal reads
        if p['type']=='perpDexs':
            reads+=1
            if reads==2:return r.catalog+[dict(name='new-dex')]
        return await original(p)
    r.info=info
    with pytest.raises(RecoveryRequired):read(r)


def test_shared_funds_feed_actual_entry_collateral_check():
    from entropy_arb.live_check import check_specs
    from entropy_arb.account_state import AccountSnapshot
    from entropy_arb.live_adapter import MarketRules
    from entropy_arb.storage import LegSpec
    r=Rest()
    spec=LegSpec('entropy','synthetic',D('.0082'),D('1240'),False)
    rules={'entropy':MarketRules('entropy',200002,4,2,D('.0001'),D('10'))}
    books={'entropy':([(D('1240'),D(1))],[(D('1240.1'),D(1))])}
    def check():
        snapshot=AccountSnapshot('entropy','synthetic',D(0),read(r),time.time(),True,())
        check_specs([spec],{'entropy':snapshot},books,rules)
    check()  # Zero io.withdrawable no longer blocks a funded unified account.
    r.orders['other']=[dict(sz='1',limitPx='95')]
    with pytest.raises(RecoveryRequired,match='collateral'):check()


def test_failed_other_dex_query_cannot_be_treated_as_zero_usage():
    r=Rest();original=r.info
    async def info(p):
        if p['type']=='openOrders' and p.get('dex')=='other':
            raise RuntimeError('synthetic read failure')
        return await original(p)
    r.info=info
    with pytest.raises(RuntimeError):read(r)


@pytest.mark.parametrize('change',['missing','swapped','wrong-token'])
def test_bulk_metadata_cannot_misattribute_collateral(change):
    r=Rest();original=r.info
    async def info(p):
        result=await original(p)
        if p['type']=='allPerpMetas':
            if change=='missing':return result[:-1]
            if change=='swapped':return [result[0],result[2],result[1]]
            result[1]['collateralToken']=1
        return result
    r.info=info
    with pytest.raises(RecoveryRequired):read(r)


def test_bulk_filter_skips_only_proven_non_usdc_dex_reads():
    r=Rest();r.tokens['other']=1
    read(r)
    assert not any(p.get('dex')=='other' for p in r.calls)
    for name in ('','io'):
        assert any(p['type']=='clearinghouseState' and p.get('dex')==name for p in r.calls)
        assert any(p['type']=='openOrders' and p.get('dex')==name for p in r.calls)


@pytest.mark.parametrize('field,value',[
    ('assetToStreamingOiCap',[['other:TEST','120000.0']]),
    ('assetToFundingMultiplier',[['other:TEST','1.5']]),
    ('assetToFundingInterestRate',[['other:TEST','0.0001']]),
    ('assetToFundingClamp',[['other:TEST','0.05']]),
    ('fullName','Updated display name'),
])
def test_catalog_non_collateral_updates_do_not_invalidate_shared_reserves(field,value):
    r=Rest();original=r.info;reads=0
    r.orders['other']=[dict(sz='0.1',limitPx='100')]
    async def info(p):
        nonlocal reads
        result=copy.deepcopy(await original(p))
        if p['type']=='perpDexs':
            reads+=1
            if reads==2:result[2][field]=value
        return result
    r.info=info
    assert read(r)==D('99.810698')-10


@pytest.mark.parametrize('change',['token','mode','renamed','reordered','removed'])
def test_actual_funding_domain_changes_have_specific_safe_codes(change):
    from entropy_arb.auto_live import command_error_code
    r=Rest();original=r.info;counts={}
    async def info(p):
        kind=p['type'];counts[kind]=counts.get(kind,0)+1
        result=copy.deepcopy(await original(p))
        if counts[kind]==2:
            if kind=='userAbstraction' and change=='mode':return 'disabled'
            if kind=='allPerpMetas' and change=='token':result[2]['collateralToken']=1
            if kind=='perpDexs':
                if change=='renamed':result[2]['name']='new'
                if change=='reordered':result[1:]=reversed(result[1:])
                if change=='removed':result.pop()
        return result
    r.info=info
    expected={'token':'UNIFIED_COLLATERAL_TOKEN_CHANGED','mode':'UNIFIED_ACCOUNT_MODE_CHANGED'}.get(change,'UNIFIED_DEX_CATALOG_CHANGED')
    with pytest.raises(RecoveryRequired) as e:read(r)
    assert command_error_code(e.value)==expected


@pytest.mark.parametrize('name',[None,'',[],42,'io'])
def test_invalid_or_duplicate_dex_name_cannot_credit_funds(name):
    r=Rest();r.catalog[2]['name']=name
    with pytest.raises(RecoveryRequired):read(r)


@pytest.mark.parametrize('damage',['skipped-becomes-usdc','missing','swapped','negative-token','invalid-token'])
def test_second_metadata_read_cannot_hide_new_shared_usage(damage):
    r=Rest();r.tokens['other']=1;original=r.info;reads=0
    async def info(p):
        nonlocal reads
        result=copy.deepcopy(await original(p))
        if p['type']=='allPerpMetas':
            reads+=1
            if reads==2:
                if damage=='missing':return result[:-1]
                if damage=='swapped':return [result[0],result[2],result[1]]
                result[2]['collateralToken']={'skipped-becomes-usdc':0,'negative-token':-1,'invalid-token':'NaN'}[damage]
        return result
    r.info=info
    with pytest.raises(RecoveryRequired):read(r)
    assert not any(p.get('dex')=='other' for p in r.calls)
