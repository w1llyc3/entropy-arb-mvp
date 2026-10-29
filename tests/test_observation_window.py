"""Observation scheduling/freshness contracts with synthetic read-only endpoints."""
import asyncio
from decimal import Decimal as D

import pytest

from entropy_arb.live_check import observe
from entropy_arb.live_adapter import MarketRules
from entropy_arb.storage import RecoveryRequired


ACCOUNTS=dict(entropy='synthetic',lighter='7')
RULES={v:MarketRules(v,139,4,2,D('.0001'),D('10')) for v in ACCOUNTS}


class Rest:
    async def info(self,p):
        if p['type']=='clearinghouseState':return dict(assetPositions=[])
        if p['type']=='openOrders':return []
        if p['type']=='l2Book':return dict(levels=[[dict(px='100',sz='1')],[dict(px='101',sz='1')]])
        raise AssertionError(p['type'])

    async def lighter(self,path,p):
        if path=='account':return dict(code=200,accounts=[dict(account_index=7,positions=[],available_balance='100',pending_order_count=0)])
        if path=='accountActiveOrders':return dict(code=200,orders=[])
        if path=='orderBookOrders':return dict(code=200,bids=[dict(price='100',remaining_base_amount='1')],asks=[dict(price='101',remaining_base_amount='1')])
        raise AssertionError(path)


def test_funding_and_books_overlap_instead_of_serializing_old_market_data(monkeypatch):
    async def workflow():
        funding_started=asyncio.Event();book_started=asyncio.Event()
        class BlockingRest(Rest):
            async def info(self,p):
                if p['type']=='l2Book':
                    book_started.set()
                    await asyncio.wait_for(funding_started.wait(),1)
                return await super().info(p)
        async def funds(*args):
            funding_started.set()
            await asyncio.wait_for(book_started.wait(),1)
            return D('99.81')
        monkeypatch.setattr('entropy_arb.live_check.entropy_available',funds)
        snapshots,_=await observe(BlockingRest(),ACCOUNTS,RULES)
        assert snapshots['entropy'].available==D('99.81')
    asyncio.run(workflow())


@pytest.mark.parametrize('elapsed',[5.001,-1])
def test_parallel_reads_never_relax_observation_window(monkeypatch,elapsed):
    readings=iter([100,100+elapsed])
    monkeypatch.setattr('entropy_arb.live_check.time.time',lambda:next(readings))
    async def funds(*args):return D('100')
    monkeypatch.setattr('entropy_arb.live_check.entropy_available',funds)
    with pytest.raises(RecoveryRequired):asyncio.run(observe(Rest(),ACCOUNTS,RULES))


def test_failed_funding_never_returns_a_tradeable_snapshot(monkeypatch):
    async def funds(*args):raise RecoveryRequired('synthetic missing funding evidence')
    monkeypatch.setattr('entropy_arb.live_check.entropy_available',funds)
    with pytest.raises(RecoveryRequired):asyncio.run(observe(Rest(),ACCOUNTS,RULES))


def test_inspection_does_not_scan_or_credit_shared_collateral(monkeypatch):
    async def funds(*args):pytest.fail('inspection must not scan all DEX collateral')
    monkeypatch.setattr('entropy_arb.live_check.entropy_available',funds)
    snapshots,_=asyncio.run(observe(Rest(),ACCOUNTS,RULES,inspection_only=True))
    assert snapshots['entropy'].position==0 and not snapshots['entropy'].open_orders
    assert snapshots['entropy'].available==0
