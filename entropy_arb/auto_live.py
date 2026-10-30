"""Isolated real single-cycle runner. One startup authorization, no per-order prompt.

Default command is read-only status. Never imported by the record-only dashboard.
"""
import contextlib
import argparse
import asyncio
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR, ROUND_DOWN
import json
import logging
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from types import SimpleNamespace

import aiohttp

from .auto_single_cycle import POLICY, POLICY_HASH, CycleJournal, SingleCycle,policy_for,policy_hash,normalize_policy
from .continuity import ClockContinuity
from .live_check import run as command
from .live_execution import LIVE_ACK
from .live_transport import read_operator_env,ExchangeReadError
from .ownership import AccountLease,OwnerLock
from .paper_session import PaperSession
from .release_gate import require_manual_entry_evidence
from .session_books import SessionBooks
from .storage import RecoveryRequired,ObservationUnavailable,PrepareNotSent

ROOT=Path(__file__).resolve().parents[1]


class EntryPreparationError(RecoveryRequired):
    def __init__(self,stage,code):
        self.code='PREENTRY_'+stage+'_'+code
        super().__init__(self.code)


def empty_entry_ledger(state):
    # Missing/corrupt database is not evidence of absence.
    try:
        with contextlib.closing(sqlite3.connect((Path(state)/'ledger.sqlite').resolve().as_uri()+'?mode=ro',uri=True)) as db:
            return all(db.execute('SELECT count(*) FROM '+t).fetchone()[0]==0
                for t in ('operations','legs','commands','fills'))
    except sqlite3.Error:return False


def command_error_code(exc):
    # Never persist arbitrary SDK/HTTP exception messages or credential-bearing
    # arguments. Known local guard messages map to fixed reviewable codes.
    known={
        'unified collateral coverage incomplete; no guessed funds':'UNIFIED_COLLATERAL_INCOMPLETE',
        'unsupported HL account mode; no guessed collateral':'ACCOUNT_MODE_UNSUPPORTED',
        'invalid observation clock':'OBSERVATION_CLOCK_INVALID',
        'empty or crossed book':'BOOK_EMPTY_OR_CROSSED',
        'invalid book level':'BOOK_LEVEL_INVALID',
        'Lighter open order coverage incomplete':'OPEN_ORDER_COVERAGE_INCOMPLETE',
        'pending account orders':'ACCOUNT_ORDERS_PENDING',
        'Lighter account identity mismatch':'ACCOUNT_IDENTITY_MISMATCH',
        'SNDK unavailable':'MARKET_UNAVAILABLE',
        'approved price is more than 5bp from touch':'PREPARE_PRICE_MOVED',
        'insufficient depth inside approved limit':'PREPARE_DEPTH_UNAVAILABLE',
        'stale or outstanding account state':'ACCOUNT_STALE_OR_ORDERS',
        'insufficient conservative test collateral':'COLLATERAL_INSUFFICIENT',
        'order/fill evidence incomplete':'ORDER_FILL_EVIDENCE_INCOMPLETE',
        'dedicated flat SNDK accounts required':'ACCOUNTS_NOT_FLAT',
        'invalid account observation':'ACCOUNT_OBSERVATION_INVALID',
        'quote expired; intent retained unsent':'QUOTE_EXPIRED_INTENT_RETAINED',
        'clock interrupted before command':'CLOCK_OR_SCHEDULER_INTERRUPTION',
        'ambiguous SNDK catalog':'MARKET_IDENTITY_AMBIGUOUS',
    }
    if isinstance(exc,(ObservationUnavailable,PrepareNotSent)):return exc.code
    if isinstance(exc,EntryPreparationError):return exc.code
    if isinstance(exc,ExchangeReadError) and type(exc.status) is int:return 'READ_HTTP_'+str(exc.status)
    if type(exc) is RecoveryRequired and str(exc)=='unified collateral coverage incomplete; no guessed funds' and type(exc.__context__) is ValueError:
        detail={'domain changed':'UNIFIED_COLLATERAL_DOMAIN_CHANGED','stale':'UNIFIED_COLLATERAL_STALE'}
        if str(exc.__context__) in detail:return detail[str(exc.__context__)]
    if type(exc) is RecoveryRequired and str(exc) in known:return known[str(exc)]
    return 'COMMAND_ERROR_'+type(exc).__name__


def validate_scope(operation,direction='SELL_ENTROPY',policy=None):
    """Run again inside send, before transaction signer construction."""
    p=normalize_policy(policy if policy is not None else policy_for(direction));direction=p['direction']
    cap=min(D(p[k]) for k in ('order_usd','max_inventory_usd','max_unhedged_usd'))
    if operation['intent']=='open':
        if len(operation['legs'])!=2 or {l['venue'] for l in operation['legs']}!={'entropy','lighter'}:
            raise RecoveryRequired('automatic SNDK pair required')
        quantities=[]
        for leg in operation['legs']:
            q,p=D(leg['qty']),D(leg['limit_px'])
            expected_buy=(leg['venue']=='entropy')==(direction=='BUY_ENTROPY')
            if leg['market']!='SNDK' or bool(leg['is_buy'])!=expected_buy or leg['reduce_only']:
                raise RecoveryRequired('automatic direction/symbol mismatch')
            if not q.is_finite() or not p.is_finite() or q<=0 or p<=0 or q*p>cap:
                raise RecoveryRequired(f'automatic ${cap} entry cap')
            quantities.append(q)
        if quantities[0]!=quantities[1]:raise RecoveryRequired('automatic matched quantity required')
    elif operation['intent']=='reduce':
        if any(l['market']!='SNDK' or not l['reduce_only'] for l in operation['legs']):
            raise RecoveryRequired('automatic exit must reduce owned SNDK')
    else:raise RecoveryRequired('unexpected automatic intent')


def validate_entry_market(operation,books,direction='SELL_ENTROPY',policy=None):
    if operation['intent']!='open':return
    p=normalize_policy(policy if policy is not None else policy_for(direction));direction=p['direction']
    sell,buy=('lighter','entropy') if direction=='BUY_ENTROPY' else ('entropy','lighter')
    bid=max(p for p,q in books[sell][0]);ask=min(p for p,q in books[buy][1])
    if (bid/ask-1)*10000<D(p['entry_net_bps'])+D(p['cost_buffer_bps']):raise RecoveryRequired('entry signal disappeared before send')
    slip=D(p['slippage_bps'])/10000
    for leg in operation['legs']:
        bid,ask=books[leg['venue']]
        best=min(p for p,q in ask) if leg['is_buy'] else max(p for p,q in bid)
        px=D(leg['limit_px'])
        if (leg['is_buy'] and px>best*(1+slip)) or (not leg['is_buy'] and px<best*(1-slip)):
            raise RecoveryRequired('entry price exceeds configured adverse limit')


def limits(view,reducing=False,direction='SELL_ENTROPY',policy=None):
    p=normalize_policy(policy if policy is not None else policy_for(direction));direction=p['direction']
    slip=D(p['slippage_bps'])/10000
    prices={}
    for venue in ('entropy','lighter'):
        # Owned position determines reduction side; never infer an external hedge.
        buy=(D(str(view['positions'][venue]))<0) if reducing else ((venue=='entropy')==(direction=='BUY_ENTROPY'))
        top=D(str(view[venue+('_ask' if buy else '_bid')]))
        px=top*(1+slip if buy else 1-slip)
        decimals=int(view['market_rules'][venue]['price_decimals'])
        if venue=='entropy':decimals=min(decimals,max(0,4-px.adjusted()))
        prices[venue]=px.quantize(D(1).scaleb(-decimals),rounding=ROUND_FLOOR if buy else ROUND_CEILING)
    return prices


class RealBackend:
    def __init__(self,env_file,state,feed,lease,direction='SELL_ENTROPY',policy=None):
        self.env_file,self.state,self.feed,self.lease=env_file,state,feed,lease
        self.readonly_path=None
        self.policy=normalize_policy(policy if policy is not None else policy_for(direction));self.direction=self.policy['direction']

    async def call(self,name,**kwargs):
        if name in ('prepare','send') and getattr(self,'clock_guard',lambda:False)():raise RecoveryRequired('clock interrupted before command')
        args=SimpleNamespace(command=name,env_file=str(self.env_file),state_dir=str(self.state),
            authenticated_read=True,ack=LIVE_ACK,_account_lease=self.lease,_auto_scope=policy_hash(self.policy),_auto_direction=self.direction,
            _auto_readonly_path=self.readonly_path,_auto_policy=self.policy,**kwargs)
        return await command(args)

    async def inspect(self):
        try:view=await self.call('auto-inspect')
        except ExchangeReadError as exc:
            # Only retry classified failures of this query-only operation.
            # Auth, schema, account and submission errors remain fail-closed.
            if exc.status==429:raise ObservationUnavailable('READ_RATE_LIMITED') from None
            if exc.status in (408,500,502,503,504) or (exc.status is None and exc.category in (
                'TimeoutError','ServerTimeoutError','ConnectionTimeoutError','SocketTimeoutError',
                'ClientConnectorError','ClientConnectionResetError','ServerDisconnectedError')):
                raise ObservationUnavailable('READ_NETWORK_UNAVAILABLE') from None
            raise
        for op in view['operations']:validate_scope(op,policy=self.policy)
        if sum(op['intent']=='open' for op in view['operations'])>1 or len(view['operations'])>5:
            raise RecoveryRequired('unexpected automatic ledger budget')
        view['quotes_valid']=PaperSession.valid_books(self.feed.books,time.time())
        if view['outstanding_orders'] and all(l['outcome'] in view['terminal_states'] for o in view['operations'] for l in o['legs']):
            view['positions_match']=False
        if view['quotes_valid']:
            for venue,b in self.feed.books.items():
                view[venue+'_bid']=str(b.best_bid());view[venue+'_ask']=str(b.best_ask())
            marked=sum(D(view['positions'][v])*D(view[v+('_bid' if D(view['positions'][v])>=0 else '_ask')]) for v in ('entropy','lighter'))
            view['pnl_before_funding']=str(D(view['cash_flow'])+marked) if view['fees_complete'] else None
        return view

    async def prepare_open(self,view):
        self.prepare_stage='READONLY'
        try:return await self._prepare_open(view)
        except Exception as exc:
            code=command_error_code(exc)
            if isinstance(exc,ExchangeReadError):
                if exc.status==429:code='READ_RATE_LIMITED'
                elif exc.status in (408,500,502,503,504) or (exc.status is None and exc.category in ('TimeoutError','ServerTimeoutError','ConnectionTimeoutError','SocketTimeoutError','ClientConnectorError','ClientConnectionResetError','ServerDisconnectedError')):
                    code='READ_NETWORK_UNAVAILABLE'
            if code in ('PREPARE_PRICE_MOVED','PREPARE_DEPTH_UNAVAILABLE','OBSERVATION_WINDOW_TOO_WIDE','READ_RATE_LIMITED','READ_NETWORK_UNAVAILABLE') and empty_entry_ledger(self.state):
                raise PrepareNotSent(code) from None
            raise EntryPreparationError(self.prepare_stage,code) from None

    async def _prepare_open(self,view):
        # Refresh read-only account evidence automatically, before any entry intent.
        # Retain each artifact instead of overwriting previous failed observations.
        from tools.prelive_readonly import collect
        result=await collect(str(self.env_file),lease=self.lease,state_dir=self.state)
        path=self.state/('readonly-'+str(time.time_ns())+'.json')
        path.write_text(json.dumps(result,indent=2),encoding='utf-8')
        self.readonly_path=path
        self.prepare_stage='RELEASE_GATE'
        require_manual_entry_evidence(ROOT,accounts=self.lease.accounts,readonly_path=path,attended_policy=self.policy)
        self.prepare_stage='SIZING'
        prices=limits(view,policy=self.policy)
        decimals=min(int(r['size_decimals']) for r in view['market_rules'].values())
        q=(D(self.policy['order_usd'])/max(prices.values())).quantize(D(1).scaleb(-decimals),rounding=ROUND_DOWN)
        if q<=0:raise RecoveryRequired('$11 cannot meet common quantity grid')
        self.prepare_stage='INTENT_VALIDATION'
        op=(await self.call('prepare',key='auto-single-entry-v1',qty=str(q),buy='entropy' if self.direction=='BUY_ENTROPY' else 'lighter',
            price_entropy=str(prices['entropy']),price_lighter=str(prices['lighter'])))['operation']
        validate_scope(op,policy=self.policy);return op

    async def prepare_close(self,view,number):
        if not PaperSession.valid_books(self.feed.books,time.time()):raise RecoveryRequired('exit quote expired')
        prices=limits(view,reducing=True,policy=self.policy)
        return (await self.call('prepare-close',key='auto-owned-reduce-'+str(number),
            price_entropy=str(prices['entropy']),price_lighter=str(prices['lighter'])))['operation']

    async def send(self,operation):
        if not PaperSession.valid_books(self.feed.books,time.time()):raise RecoveryRequired('quote expired; intent retained unsent')
        return await self.call('send',operation=operation)

    async def cancel(self,leg):
        return await self.call('cancel',leg=leg,key='auto-cancel-'+leg)

    async def abort(self,operation):
        return await self.call('abort-plan',operation=operation)


async def run(args):
    state=Path(args.state_dir).resolve()
    if args.command=='status':
        path=state/'cycle.sqlite'
        if not path.exists():return dict(mode='OFF',real_orders_sent_by_this_command=0)
        db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
        try:row=db.execute('SELECT payload FROM cycle WHERE id=1').fetchone()
        finally:db.close()
        return dict(session=json.loads(row[0]) if row else None,real_orders_sent_by_this_command=0)
    if args.accept_real_orders!=LIVE_ACK:raise RecoveryRequired('one-time real session authorization required')
    policy=policy_for(getattr(args,'direction','SELL_ENTROPY'))
    if getattr(args,'policy_file',None):
        path=Path(args.policy_file).resolve()
        if path!=state/'policy.json':raise RecoveryRequired('policy must belong to isolated session directory')
        policy=normalize_policy(json.loads(path.read_text(encoding='utf-8')))
        if getattr(args,'policy_hash',None)!=policy_hash(policy):raise RecoveryRequired('session policy file changed after authorization')
    if state in ((ROOT/'.web').resolve(),(ROOT/'.web/session-workbench').resolve(),(ROOT/'.web/manual-live-test').resolve()):
        raise RecoveryRequired('automatic runner requires isolated state directory')
    public=read_operator_env(args.env_file,secrets=False)
    accounts=dict(entropy=public.get('ENTROPY_HL_ACCOUNT','').lower(),lighter=public.get('LIGHTER_ACCOUNT_INDEX',''))
    if not re.fullmatch('0x[0-9a-f]{40}',accounts['entropy']) or not accounts['lighter'].isdigit():
        raise RecoveryRequired('invalid public account configuration')
    accounts['lighter']=str(int(accounts['lighter']))
    current=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    if public.get('ENTROPY_LIVE_TEST')!='YES' or public.get('ENTROPY_REVIEWED_COMMIT')!=current:
        raise RecoveryRequired('deployment opt-in and reviewed code commit required')
    if subprocess.check_output(['git','status','--porcelain'],cwd=ROOT,text=True).strip():
        raise RecoveryRequired('reviewed execution checkout must be clean')
    # Same conservative runtime evidence, plus this module's separate single-
    # cycle authorization. Never treats manual evidence as unlimited auto release.
    # Recovery may reduce verified owned inventory even after entry evidence ages.
    if not args.resume:require_manual_entry_evidence(ROOT,accounts=accounts,
        readonly_path=getattr(args,'startup_readonly_path',None),attended_policy=policy)
    lease=AccountLease(accounts);owner=OwnerLock(dict(automatic_state=str(state)))
    if not owner.acquire():raise RecoveryRequired('automatic state already owned')
    journal=None;feed=None;clock_task=None
    try:
        if not lease.acquire():raise RecoveryRequired('another executor owns these accounts')
        state.mkdir(parents=True,exist_ok=True)
        journal=CycleJournal(state/'cycle.sqlite')
        feed=SessionBooks()
        direction=getattr(args,'direction','SELL_ENTROPY')
        backend=RealBackend(args.env_file,state,feed,lease,policy=policy)
        controller=SingleCycle(journal,backend,policy=policy)
        if args.resume:controller.recover()
        else:controller.authorize(live_enabled=True)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7),trust_env=True) as http:
            await feed.select('SNDK',http)
            continuity=ClockContinuity()
            interrupted=False
            def clock_guard():
                nonlocal interrupted
                if continuity.observe():interrupted=True
                return interrupted
            backend.clock_guard=clock_guard
            async def monitor_clock():
                while True:
                    clock_guard()
                    await asyncio.sleep(1)
            clock_task=asyncio.create_task(monitor_clock())
            while True:
                if clock_guard():
                    controller.stop('CLOCK_OR_SCHEDULER_INTERRUPTION')
                    for b in feed.books.values():b.clear()
                    journal.save(journal.load(),'CLOCK_INTERRUPTION_BOOKS_INVALIDATED')
                    interrupted=False
                if (state/'STOP').exists():controller.stop()
                try:result=await controller.tick()
                except Exception as exc:
                    controller.stop(command_error_code(exc))
                    result=journal.load()
                if result['state'] in ('DONE','EXPIRED'):return dict(session=result,automatic_reentry=False)
                await asyncio.sleep(1)
    finally:
        if clock_task:
            clock_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):await clock_task
        if feed:await feed.close()
        if journal:journal.close()
        lease.close();owner.close()


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--env-file',type=Path,default=ROOT/'.env.live')
    p.add_argument('--state-dir',type=Path,default=ROOT/'.web/auto-single-cycle')
    p.add_argument('--accept-real-orders',default='')
    p.add_argument('--resume',action='store_true')
    p.add_argument('--direction',choices=['BUY_ENTROPY','SELL_ENTROPY'],default='SELL_ENTROPY')
    p.add_argument('--policy-file',type=Path)
    p.add_argument('--policy-hash')
    p.add_argument('--startup-readonly-path',type=Path)
    p.add_argument('command',choices=['status','run'],default='status',nargs='?')
    args=p.parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:print(json.dumps(asyncio.run(run(args)),default=str));return 0
    except Exception as exc:
        # SDK/network exceptions may contain secrets: never print their text.
        print(json.dumps(dict(ok=False,category=type(exc).__name__,message='automatic runner blocked; no blind retry')));return 1


if __name__=='__main__':raise SystemExit(main())
