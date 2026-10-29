"""Validation-only exchange boundary. Never imported by the production runner.

Durable synthetic exchange survives child death. No real env, SDK or network.
"""
import asyncio
from contextlib import ExitStack,contextmanager
from decimal import Decimal as D
import json
import hashlib
import os
from pathlib import Path
import socket
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import patch

from entropy_arb.book import OrderBook
from entropy_arb.continuity import ClockContinuity


class Exchange:
    def __init__(self,path,direction=None,fault='none'):
        self.path=Path(path)
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY,value TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY,venue TEXT,client TEXT,qty TEXT,filled TEXT,price TEXT,buy INTEGER,reduce_only INTEGER,status TEXT,UNIQUE(venue,client))')
            if direction:
                for k,v in dict(direction=direction,fault=fault,phase='entry',entropy='0',lighter='0',fault_used='0',network_attempts='0').items():
                    db.execute('INSERT INTO kv VALUES(?,?) ON CONFLICT DO NOTHING',(k,v))
    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=10)
        try:yield db;db.commit()
        except BaseException:db.rollback();raise
        finally:db.close()
    def get(self,key):
        with self.db() as db:return db.execute('SELECT value FROM kv WHERE key=?',(key,)).fetchone()[0]
    def set(self,key,value):
        with self.db() as db:db.execute('INSERT INTO kv VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,str(value)))
    def orders(self,venue=None):
        with self.db() as db:
            db.row_factory=sqlite3.Row
            return [dict(r) for r in db.execute('SELECT * FROM orders'+(' WHERE venue=?' if venue else '')+' ORDER BY id',(venue,) if venue else ())]
    def place(self,venue,client,qty,price,buy,reduce):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM orders WHERE venue=? AND client=?',(venue,str(client))).fetchone():
                raise AssertionError('duplicate SDK submission')
            old=D(db.execute('SELECT value FROM kv WHERE key=?',(venue,)).fetchone()[0])
            filled=D(qty)
            if reduce and (old==0 or (old>0)==buy or filled>abs(old)):raise AssertionError('exit exceeds synthetic owned inventory')
            fault=self.get('fault') if venue=='entropy' and not reduce else 'none'
            if fault=='partial':filled/=2
            status='canceled' if filled<D(qty) else 'filled'
            db.execute('INSERT INTO orders(venue,client,qty,filled,price,buy,reduce_only,status) VALUES(?,?,?,?,?,?,?,?)',
                (venue,str(client),str(qty),str(filled),str(price),int(buy),int(reduce),status))
            db.execute('UPDATE kv SET value=? WHERE key=?',(str(old+filled*(1 if buy else -1)),venue))
        return fault
    def prices(self):
        if self.get('phase')=='close':return dict(entropy=('100','100.01'),lighter=('100','100.01'))
        return dict(entropy=('99.99','100'),lighter=('100.12','100.13')) if self.get('direction')=='BUY_ENTROPY' else dict(entropy=('100.12','100.13'),lighter=('99.99','100'))
    def cancel(self,venue,client):
        with self.db() as db:db.execute("UPDATE orders SET status='canceled' WHERE venue=? AND client=?",(venue,str(client)))


async def worker(state,exchange_path,policy,resume=False):
    marker=json.loads((Path(state)/'validation-only.json').read_text())
    if marker!={'exchange':str(Path(exchange_path).resolve()),'mode':'SYNTHETIC_ONLY'}:
        raise AssertionError('validation marker mismatch; production state forbidden')
    # Imports occur before boundary installation; no production module gets a
    # simulation mode or a bypass command. Patches exist only in this child.
    from entropy_arb import auto_live,live_check
    from entropy_arb.live_execution import LIVE_ACK
    from entropy_arb.auto_single_cycle import policy_hash
    import tools.prelive_readonly
    exchange=Exchange(exchange_path)
    identity=hashlib.sha256(str(Path(state).resolve()).encode()).hexdigest()
    account=100000+int(identity[:7],16);agent='0x'+identity[8:48]
    values=dict(ENTROPY_HL_ACCOUNT='0x'+identity[:40],LIGHTER_ACCOUNT_INDEX=str(account),LIGHTER_API_KEY_INDEX='2',
        ENTROPY_LIVE_TEST='YES',ENTROPY_REVIEWED_COMMIT='a'*40,LIGHTER_TRADE_FEE_SCALE='1000000')
    def env(path,**kwargs):
        if Path(path).resolve()!=Path(state,'synthetic.env').resolve():raise AssertionError('real env access denied')
        return dict(values)
    def deny(*a,**kw):
        exchange.set('network_attempts',int(exchange.get('network_attempts'))+1)
        raise AssertionError('external network forbidden in synthetic validation')
    class Rest:
        def __init__(self,*a):self.token=None
        async def info(self,p):
            kind=p['type'];rows=exchange.orders('entropy')
            if kind=='userAbstraction':return 'disabled'
            if kind=='spotClearinghouseState':return dict(balances=[])
            if kind=='allPerpMetas':return []  # Standard-mode synthetic account.
            if kind=='perpDexs':return [None,dict(name='io')]
            if kind=='meta':return dict(universe=[dict(name='io:SNDK',szDecimals=2)])
            if kind=='extraAgents':return [dict(address=agent,validUntil=int(time.time()*1000)+86400000)]
            if kind=='l2Book':
                bid,ask=exchange.prices()['entropy'];return dict(levels=[[dict(px=bid,sz='10')],[dict(px=ask,sz='10')]])
            if kind=='openOrders':return []
            if kind=='clearinghouseState':return dict(withdrawable='1000',assetPositions=[dict(position=dict(coin='io:SNDK',szi=exchange.get('entropy')))])
            if kind=='orderStatus':
                if exchange.get('fault')=='unknown' and exchange.get('phase')!='close':return dict(status='unknownOid')
                r=next((r for r in rows if r['client']==p['oid']),None)
                if not r:return dict(status='unknownOid')
                order=dict(coin='io:SNDK',cloid=r['client'],oid=r['id'],timestamp=1,origSz=r['qty'],limitPx=r['price'],side='B' if r['buy'] else 'A',reduceOnly=bool(r['reduce_only']))
                return dict(status='order',order=dict(status=r['status'],order=order))
            if kind=='userFillsByTime':return [dict(coin='io:SNDK',oid=r['id'],tid=r['id'],sz=r['filled'],px=r['price'],fee='0.001',feeToken='USDC') for r in rows if D(r['filled'])]
            raise AssertionError(kind)
        async def exchange(self,p):
            action=p['action']
            if action['type']=='cancelByCloid':
                for wire in action['cancels']:exchange.cancel('entropy',wire['cloid'])
            else:
                assert action['type']=='order'
                for w in action['orders']:
                    fault=exchange.place('entropy',w['c'],w['s'],w['p'],w['b'],w['r'])
                    if fault in ('crash','lost_ack') and exchange.get('fault_used')=='0':
                        exchange.set('fault_used',1)
                        await asyncio.sleep(.1)  # Allow the companion leg to persist.
                        if fault=='crash':os._exit(79)
                        raise TimeoutError('synthetic accepted response lost')
            return dict(status='ok')
        async def lighter(self,path,p):
            rows=exchange.orders('lighter')
            def order(r):return dict(owner_account_index=account,market_index=139,order_index=r['id'],client_order_index=int(r['client']),initial_base_amount=r['qty'],filled_base_amount=r['filled'],remaining_base_amount=str(D(r['qty'])-D(r['filled'])),status=r['status'],is_ask=not bool(r['buy']),price=r['price'],reduce_only=bool(r['reduce_only']))
            if path=='accountLimits':return dict(code=200,current_maker_fee_tick=0,current_taker_fee_tick=0)
            if path=='orderBooks':return dict(order_books=[dict(symbol='SNDK',status='active',market_type='perp',market_id=139,supported_size_decimals=4,supported_price_decimals=2,min_base_amount='.0035',min_quote_amount='10')])
            if path=='account':
                q=D(exchange.get('lighter'));return dict(code=200,accounts=[dict(account_index=account,available_balance='1000',pending_order_count=0,positions=[dict(market_id=139,position=str(abs(q)),sign=1 if q>=0 else -1,pending_order_count=0)])])
            if path=='accountActiveOrders':return dict(code=200,orders=[])
            if path=='accountInactiveOrders':return dict(code=200,orders=[order(r) for r in rows],next_cursor='')
            if path=='orderBookOrders':
                bid,ask=exchange.prices()['lighter'];return dict(code=200,bids=[dict(price=bid,remaining_base_amount='10')],asks=[dict(price=ask,remaining_base_amount='10')])
            if path=='trades':
                r=next(r for r in rows if str(r['id'])==p['order_index_str']);side='bid' if r['buy'] else 'ask';other='ask' if r['buy'] else 'bid'
                trade=dict(trade_id=r['id'],market_id=139,is_maker_ask=bool(r['buy']),size=r['filled'],price=r['price'],type='trade',taker_fee=1,maker_fee=0,integrator_maker_fee=0,integrator_taker_fee=0)
                trade.update({side+'_account_id':account,side+'_id':r['id'],side+'_client_id':int(r['client']),other+'_account_id':account+1,other+'_id':999,other+'_client_id':999})
                return dict(code=200,trades=[trade],next_cursor='')
            raise AssertionError(path)
    class Signer:
        async def create_order(self,**kw):
            exchange.place('lighter',kw['client_order_index'],str(D(kw['base_amount']).scaleb(-4)),str(D(kw['price']).scaleb(-2)),not kw['is_ask'],kw['reduce_only'])
            return None,None,None
        def create_auth_token_with_expiry(self,**kw):return 'synthetic',None
        async def cancel_order(self,**kw):return None,None,None
        async def close(self):pass
    async def signers(*a):return SimpleNamespace(address=agent),lambda *a:{},Signer()
    async def reader(*a):return Signer()
    async def collect(*a,**kw):return dict(simulation=True,real_orders_sent=0)
    original_observe=live_check.observe
    async def observe(*a,**kw):
        # Replay four rejected account windows before a fresh observation.
        if exchange.get('fault')=='read_retry' and int(exchange.get('fault_used'))<4:
            exchange.set('fault_used',int(exchange.get('fault_used'))+1)
            from entropy_arb.storage import ObservationUnavailable
            raise ObservationUnavailable('OBSERVATION_WINDOW_TOO_WIDE')
        return await original_observe(*a,**kw)
    class Continuity(ClockContinuity):
        def observe(self):
            if exchange.get('fault')=='clock' and exchange.get('phase')=='simulate-gap' and exchange.get('fault_used')=='0':
                exchange.set('fault_used',1);return 'synthetic scheduler discontinuity, not a Windows event'
            return super().observe()
    from entropy_arb.live_execution import ManualLiveExecutor
    original_execute=ManualLiveExecutor.execute
    async def execute(executor,operation):
        if exchange.get('fault')=='crash_before_submit' and exchange.get('fault_used')=='0':
            exchange.set('fault_used',1);os._exit(80)
        return await original_execute(executor,operation)
    class Feed:
        def __init__(self):self.books={};self.task=None
        async def select(self,symbol,http):
            async def update():
                while True:
                    if exchange.get('phase')=='stale':
                        for b in self.books.values():b.clear()
                    else:
                        for venue,(bid,ask) in exchange.prices().items():
                            b=self.books.setdefault(venue,OrderBook());b.apply_hl([[dict(px=bid,sz='10')],[dict(px=ask,sz='10')]])
                    await asyncio.sleep(.1)
            self.task=asyncio.create_task(update());await asyncio.sleep(.01)
        async def close(self):
            if self.task:self.task.cancel();await asyncio.gather(self.task,return_exceptions=True)
    with ExitStack() as stack:
        for target,value in {'entropy_arb.auto_live.read_operator_env':env,'entropy_arb.live_check.read_operator_env':env,
            'entropy_arb.live_check.RestTransport':Rest,'entropy_arb.live_check.make_signers':signers,
            'entropy_arb.live_check.observe':observe,
            'entropy_arb.live_check.make_read_signer':reader,'entropy_arb.auto_live.SessionBooks':Feed,
            'entropy_arb.auto_live.ClockContinuity':Continuity,'entropy_arb.live_execution.ManualLiveExecutor.execute':execute,
            'entropy_arb.auto_live.require_manual_entry_evidence':lambda *a,**k:{'synthetic':True},
            'entropy_arb.live_check.require_manual_entry_evidence':lambda *a,**k:{'synthetic':True},
            'tools.prelive_readonly.collect':collect,'subprocess.check_output':lambda *a,**k:'a'*40 if a[0][1]=='rev-parse' else '',
            'socket.socket.connect':deny,'socket.socket.connect_ex':deny,'socket.create_connection':deny}.items():stack.enter_context(patch(target,value))
        args=SimpleNamespace(command='run',state_dir=state,env_file=str(Path(state)/'synthetic.env'),accept_real_orders=LIVE_ACK,
            direction=policy['direction'],policy_file=str(Path(state)/'policy.json'),policy_hash=policy_hash(policy),resume=resume)
        return await auto_live.run(args)
