"""One authorization, one real SNDK entry; no per-order UI confirmation.

Controller is transport-independent. Quotes and positions must be supplied by
verified backend reads. Never turns local JSON into exchange completion proof.
"""
import asyncio
from decimal import Decimal as D
import hashlib
import json
import sqlite3
import time

from .storage import RecoveryRequired,ObservationUnavailable,PrepareNotSent

POLICY = dict(symbol="SNDK",direction="SELL_ENTROPY",entry_net_bps="4",exit_residual_bps="2",
              order_usd="11",max_inventory_usd="11",max_unhedged_usd="11",max_loss_usd="0.25",
              entry_wait_seconds=3600,cost_buffer_bps="6.8",slippage_bps="1",max_entries=1,max_exits=4)
POLICY_HASH = hashlib.sha256(json.dumps(POLICY,sort_keys=True).encode()).hexdigest()


def policy_for(direction='SELL_ENTROPY'):
    if direction not in ('BUY_ENTROPY','SELL_ENTROPY'):raise RecoveryRequired('invalid real direction')
    return dict(POLICY,direction=direction)


def policy_hash(policy):
    return hashlib.sha256(json.dumps(policy,sort_keys=True).encode()).hexdigest()


def normalize_policy(value):
    """Canonical frozen inputs; editable thresholds never lift the $11 hard cap."""
    if not isinstance(value,dict) or set(value)-set(POLICY)-{'cost_estimates','supervision','duration_explicit','auto_restart'} or set(POLICY)-set(value):
        raise RecoveryRequired('invalid real policy fields')
    p=dict(value);policy_for(p['direction'])
    if 'auto_restart' in p and (type(p['auto_restart']) is not bool or (p['auto_restart'] and p.get('supervision')!='ATTENDED_AWAKE')):raise RecoveryRequired('auto restart requires attended scope')
    if 'duration_explicit' in p and type(p['duration_explicit']) is not bool:raise RecoveryRequired('invalid duration choice')
    if 'supervision' in p and p['supervision']!='ATTENDED_AWAKE':raise RecoveryRequired('invalid supervision scope')
    if p['symbol']!='SNDK' or type(p['max_entries']) is not int or p['max_entries']!=1 or type(p['max_exits']) is not int or p['max_exits']!=4:
        raise RecoveryRequired('SNDK single-cycle policy required')
    bounds=dict(entry_net_bps=(0,10000),exit_residual_bps=(0,10000),order_usd=('.01',11),
        max_inventory_usd=('.01',11),max_unhedged_usd=('.01',11),max_loss_usd=('.01',11),
        cost_buffer_bps=(0,10000),slippage_bps=(0,5))
    try:
        for key,(low,high) in bounds.items():
            raw=p[key]
            if isinstance(raw,bool) or len(str(raw))>64:raise ValueError()
            number=D(str(raw))
            if not number.is_finite() or not D(low)<=number<=D(high):raise ValueError()
            p[key]=format(number.normalize(),'f')
        seconds=p['entry_wait_seconds']
        if type(seconds) is not int or not (seconds==0 or 60<=seconds<=86400):raise ValueError()
        if D(p['order_usd'])>min(D(p['max_inventory_usd']),D(p['max_unhedged_usd'])):raise ValueError()
        if D(p['exit_residual_bps'])>=D(p['entry_net_bps'])+D(p['cost_buffer_bps']):raise ValueError()
        if D(p['max_loss_usd'])>D(p['max_inventory_usd']):raise ValueError()
        if p.get('supervision')=='ATTENDED_AWAKE':
            if p['direction']!='SELL_ENTROPY' or seconds>3600 or D(p['max_loss_usd'])>D('.25'):raise ValueError()
        if 'cost_estimates' in p:
            estimates=p['cost_estimates']
            if not isinstance(estimates,dict) or set(estimates)!={'fee_entropy_bps','fee_lighter_bps','funding_buffer_bps'}:raise ValueError()
            parsed={}
            for key,raw in estimates.items():
                if isinstance(raw,bool) or len(str(raw))>64:raise ValueError()
                n=D(str(raw))
                if not n.is_finite() or not 0<=n<=1000:raise ValueError()
                parsed[key]=format(n.normalize(),'f')
            cost=2*(D(parsed['fee_entropy_bps'])+D(parsed['fee_lighter_bps']))+4*D(p['slippage_bps'])+D(parsed['funding_buffer_bps'])
            if cost!=D(p['cost_buffer_bps']):raise ValueError()
            p['cost_estimates']=parsed
    except Exception:
        if p.get('supervision')=='ATTENDED_AWAKE':
            raise RecoveryRequired('attended SNDK test requires SELL_ENTROPY, one entry, <=$11/leg, 0 (unlimited) or <=60min, loss trigger <=$0.25, valid finite parameters') from None
        raise RecoveryRequired('invalid real parameters: amounts <= $11, order <= inventory/unhedged, loss <= inventory, slip <=5bps, duration 0 (unlimited) or 1..1440min; finite values required') from None
    return p


def policy_from_rules(rules):
    allowed={'symbol','run_mode','strategy','direction','entry_bps','exit_bps','order_usd','max_inventory_usd',
        'max_unhedged_usd','duration_minutes','duration_explicit','auto_restart','fee_entropy_bps','fee_lighter_bps','slippage_bps','funding_buffer_bps','max_loss_usd','supervision'}
    if not isinstance(rules,dict) or set(rules)-allowed:raise RecoveryRequired('unknown real rule fields')
    if rules.get('symbol','SNDK')!='SNDK' or rules.get('strategy','SPREAD')!='SPREAD' or rules.get('run_mode','REAL_AUTO')!='REAL_AUTO':
        raise RecoveryRequired('real SNDK spread session required')
    p=policy_for(rules.get('direction','SELL_ENTROPY'))
    if 'supervision' in rules:p['supervision']=rules['supervision']
    if 'auto_restart' in rules:p['auto_restart']=rules['auto_restart']
    for src,dst in dict(entry_bps='entry_net_bps',exit_bps='exit_residual_bps',order_usd='order_usd',
        max_inventory_usd='max_inventory_usd',max_unhedged_usd='max_unhedged_usd',max_loss_usd='max_loss_usd',slippage_bps='slippage_bps').items():
        if src in rules:p[dst]=rules[src]
    try:
        minutes=rules.get('duration_minutes',0)
        if isinstance(minutes,bool) or D(str(minutes))!=D(str(minutes)).to_integral_value():raise ValueError()
        p['entry_wait_seconds']=int(minutes)*60
        explicit=rules.get('duration_explicit',False)
        if type(explicit) is not bool:raise ValueError()
        estimates={k:rules.get(k,v) for k,v in dict(fee_entropy_bps='.9',fee_lighter_bps='0',funding_buffer_bps='1').items()}
        if any(isinstance(v,bool) for v in estimates.values()):raise ValueError()
        p['cost_estimates']=estimates
        p['cost_buffer_bps']=str(2*(D(str(estimates['fee_entropy_bps']))+D(str(estimates['fee_lighter_bps'])))+4*D(str(p['slippage_bps']))+D(str(estimates['funding_buffer_bps'])))
    except Exception:raise RecoveryRequired('invalid real cost or duration inputs') from None
    p=normalize_policy(p)
    p['duration_explicit']=explicit and p['entry_wait_seconds']>0
    if not p['duration_explicit']:p['entry_wait_seconds']=0
    return p


def attended_policy(policy):
    """Only a canonical frozen, bounded policy can request the attended waiver."""
    return normalize_policy(policy).get('supervision')=='ATTENDED_AWAKE'


class CycleJournal:
    def __init__(self,path,*,now=time.time):
        self.now=now
        self.db=sqlite3.connect(path,isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("CREATE TABLE IF NOT EXISTS cycle(id INTEGER PRIMARY KEY CHECK(id=1),payload TEXT NOT NULL);"
                              "CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY,observed REAL NOT NULL,kind TEXT NOT NULL);")
        if 'detail' not in {r[1] for r in self.db.execute('PRAGMA table_info(audit)')}:
            self.db.execute('ALTER TABLE audit ADD COLUMN detail TEXT')

    def load(self):
        row=self.db.execute("SELECT payload FROM cycle WHERE id=1").fetchone()
        return json.loads(row[0]) if row else None

    def save(self,data,kind):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("INSERT INTO cycle VALUES(1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",(json.dumps(data,sort_keys=True),))
            detail={k:data[k] for k in ('state','reason','stop_reason','last_read_error','read_failures','last_prepare_error','prepare_failures') if k in data}
            self.db.execute("INSERT INTO audit(observed,kind,detail) VALUES(?,?,?)",(self.now(),kind,json.dumps(detail,sort_keys=True)))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK");raise

    def close(self):self.db.close()


class SingleCycle:
    def __init__(self,journal,backend,*,now=time.time,direction='SELL_ENTROPY',policy=None):
        self.journal,self.backend,self.now=journal,backend,now
        self.policy=normalize_policy(policy if policy is not None else policy_for(direction));self.policy_hash=policy_hash(self.policy)
        self.lock=asyncio.Lock()

    def authorize(self,*,live_enabled=False):
        if live_enabled is not True:raise RecoveryRequired("explicit live session authorization required")
        if self.journal.load() is not None:raise RecoveryRequired("existing session; use recover, never reset budget")
        self.journal.save(dict(policy=self.policy,policy_hash=self.policy_hash,state="WAITING",started=self.now(),
            deadline=self.now()+self.policy['entry_wait_seconds'] if self.policy['entry_wait_seconds'] else None,entry_used=False,entry_disabled=False,exit_count=0,reason=None),"SESSION_AUTHORIZED_ONCE")

    def recover(self):
        s=self.journal.load()
        if not s or s.get("policy_hash")!=self.policy_hash or s.get('policy')!=self.policy:raise RecoveryRequired("missing or changed policy")
        if s["state"] in ("DONE","EXPIRED"):return
        s.update(state="RECOVERY_REQUIRED",entry_disabled=True,reason="PROCESS_RESTART_NO_ENTRY_RESEND")
        self.journal.save(s,"PROCESS_RESTART_QUERY_ONLY_THEN_OWNED_REDUCTION")

    def stop(self,reason="OPERATOR_STOP"):
        s=self.journal.load();s.update(entry_disabled=True,reason=reason)
        s.setdefault('stop_reason',reason)
        self.journal.save(s,"NEW_ENTRIES_DISABLED")

    def quote(self,view):
        if not view.get("quotes_valid"):raise RecoveryRequired("fresh synchronized depth required")
        eb,ea,lb,la=(D(str(view[k])) for k in ("entropy_bid","entropy_ask","lighter_bid","lighter_ask"))
        if not all(x.is_finite() and x>0 for x in (eb,ea,lb,la)) or eb>=ea or lb>=la:
            raise RecoveryRequired("invalid paired book")
        if self.policy['direction']=='BUY_ENTROPY':return (lb/ea-1)*10000,(la/eb-1)*10000
        return (eb/la-1)*10000,(ea/lb-1)*10000

    async def tick(self):
        async with self.lock:return await self._tick()

    async def _tick(self):
        s=self.journal.load()
        if not s:raise RecoveryRequired("session not authorized")
        if s.get('policy_hash')!=self.policy_hash or s.get('policy')!=self.policy:
            raise RecoveryRequired('session policy changed')
        if s["state"] in ("DONE","EXPIRED"):return s
        if (s["deadline"] is None)!=(self.policy["entry_wait_seconds"]==0):raise RecoveryRequired("deadline does not match frozen policy")
        def expired():return s["deadline"] is not None and self.now()>=s["deadline"]
        # The runner still checks STOP and continuity every second while waiting.
        # Do not extend the session deadline or use a cached account observation.
        if not s['entry_used'] and not s['entry_disabled'] and not expired() and self.now()<s.get('next_read_at',0):return s
        try:view=await self.backend.inspect()
        except ObservationUnavailable as exc:
            s['last_read_error']=exc.code
            s['last_read_failure_at']=self.now()
            s['read_failures']=s.get('read_failures',0)+1
            # Never reset a consumed entry budget, recovery/stop flag or deadline.
            if not s['entry_used'] and not s['entry_disabled'] and not expired() and s['state'] in ('WAITING','WAITING_EVIDENCE'):
                s['consecutive_read_failures']=s.get('consecutive_read_failures',0)+1
                if self.policy.get('auto_restart') and s['consecutive_read_failures']>=12:
                    s.update(state='RECOVERY_REQUIRED',entry_disabled=True,reason='READ_RETRY_EXHAUSTED',stop_reason='READ_RETRY_EXHAUSTED')
                    self.journal.save(s,'READ_RETRY_EXHAUSTED_QUERY_UNTIL_FLAT');return s
                s['next_read_at']=self.now()+min(30,2**min(5,s['consecutive_read_failures']-1))
                s.update(state='WAITING_EVIDENCE',reason=exc.code)
                self.journal.save(s,'READ_RETRY_NO_ORDER');return s
            s.update(state='RECOVERY_REQUIRED',entry_disabled=True,reason=exc.code)
            s.setdefault('stop_reason','ENTRY_DEADLINE_REACHED' if expired() else exc.code)
            self.journal.save(s,'READ_FAILURE_QUERY_ONLY');return s
        s['observation']={k:view.get(k) for k in ('positions','positions_match','quotes_valid',
            'fees_complete','pnl_before_funding','evidence_errors','outstanding_orders')}
        s['observation']['observed_at']=self.now()
        self.journal.save(s,'EXCHANGE_OBSERVATION')
        operations=view["operations"]
        # Entry budget is committed before intent creation. Existing operations
        # with an unused budget belong to another session, never adopt them.
        if operations and not s['entry_used']:
            s.update(state='RECOVERY_REQUIRED',entry_disabled=True,reason='UNOWNED_LEDGER_OPERATIONS')
            self.journal.save(s,'FOREIGN_SESSION_BLOCKED');return s
        if not view.get("positions_match") or view.get("evidence_errors"):
            s.update(state="RECOVERY_REQUIRED",entry_disabled=True,reason="UNVERIFIED_ORDER_OR_POSITION")
            self.journal.save(s,"EXCHANGE_EVIDENCE_BLOCKED");return s
        if s['state']=='WAITING_EVIDENCE' and not s['entry_disabled'] and not s['entry_used']:
            s.update(state='WAITING',reason=None)
            s.pop('next_read_at',None);s['consecutive_read_failures']=0
            self.journal.save(s,'READ_RECOVERED_FRESH_EVIDENCE')
        pending=[leg for op in operations for leg in op["legs"] if leg["outcome"] not in view["terminal_states"]]
        if pending:
            s.update(state="RECOVERY_REQUIRED",entry_disabled=True,reason="PENDING_OR_UNKNOWN_NO_NEW_ENTRY")
            self.journal.save(s,"PENDING_REQUIRES_QUERY_CANCEL")
            for op in operations:
                if op['state']=='INTENT_COMMITTED' and all(l['submit_state']=='PREPARED' for l in op['legs']):
                    await self.backend.abort(op['id'])
            for leg in pending:
                # Existing IDs only, durable cancellation key, no replacement.
                if leg["submit_state"]!="PREPARED":await self.backend.cancel(leg["id"])
            return s
        positions={v:D(str(view["positions"][v])) for v in ("entropy","lighter")}
        if not all(q.is_finite() for q in positions.values()):
            raise RecoveryRequired('nonfinite exchange position')
        if all(q==0 for q in positions.values()) and (s["entry_used"] or s["entry_disabled"] or expired()):
            s['termination_reason']=s.get('stop_reason') or s.get('reason') or ('ENTRY_DEADLINE_REACHED' if not s['entry_used'] else 'CYCLE_COMPLETED')
            s.update(state="DONE" if s["entry_used"] else "EXPIRED",financial_complete=bool(view.get("fees_complete")),
                     reason="FLAT_CONFIRMED_BY_EXCHANGE",ended=self.now())
            self.journal.save(s,"QUANTITY_FLAT_NOT_FINANCIAL_SETTLEMENT");return s
        try:entry,exit_edge=self.quote(view)
        except RecoveryRequired:
            if any(positions.values()):
                s.update(entry_disabled=True,reason="NO_FRESH_QUOTE_FOR_OWNED_POSITION",state="RECOVERY_REQUIRED")
                self.journal.save(s,"STALE_QUOTES_NO_BLIND_EXIT")
            return s
        if not any(positions.values()):
            if s["entry_used"] or s["entry_disabled"] or expired():return s
            if entry-D(self.policy['cost_buffer_bps'])<D(self.policy['entry_net_bps']):return s
            # Commit lifetime budget before creating intent or invoking transport.
            s.update(entry_used=True,state="ENTRY_INTENT",reason=None)
            self.journal.save(s,"SINGLE_ENTRY_BUDGET_CONSUMED_BEFORE_SEND")
            try:op=await self.backend.prepare_open(view)
            except PrepareNotSent as exc:
                # Backend proves no durable intent exists; send has not been called.
                # Restart/unknown/committed intents never take this path.
                s.update(entry_used=False,state='WAITING_EVIDENCE',reason=exc.code,
                    last_prepare_error=exc.code,prepare_failures=s.get('prepare_failures',0)+1)
                s['next_read_at']=self.now()+min(30,2**min(5,s['prepare_failures']-1))
                self.journal.save(s,'PREPARE_RETRY_CONFIRMED_NO_ORDER');return s
            s["entry_operation"]=op["id"]
            self.journal.save(s,"ENTRY_INTENT_LINKED")
            await self.backend.send(op["id"])
            s["state"]="MANAGING"
            self.journal.save(s,"ENTRY_DISPATCH_ATTEMPTED_QUERY_NEXT")
            return s
        if not s["entry_used"]:raise RecoveryRequired("unowned position")
        pnl=view.get("pnl_before_funding")
        pnl=D(str(pnl)) if pnl is not None else None
        loss=pnl is None or not pnl.is_finite() or pnl<=-D(self.policy['max_loss_usd'])
        sign=1 if self.policy['direction']=='BUY_ENTROPY' else -1
        imbalanced=positions['entropy']+positions['lighter']!=0 or positions['entropy']*sign<0 or positions['lighter']*sign>0
        over_cap=any(abs(q)*D(str(view[v+('_ask' if q<0 else '_bid')]))>D(self.policy['max_inventory_usd']) for v,q in positions.items())
        unhedged=abs(positions['entropy']+positions['lighter'])*max(D(str(view[v+'_ask'])) for v in positions)>D(self.policy['max_unhedged_usd'])
        reducing=s['entry_disabled'] or loss or imbalanced or over_cap or unhedged or exit_edge<=D(self.policy['exit_residual_bps']) or expired()
        if reducing:
            if s["exit_count"]>=4:
                s.update(state="RECOVERY_REQUIRED",entry_disabled=True,reason="EXIT_BUDGET_EXHAUSTED")
                self.journal.save(s,"MANUAL_RECOVERY_REQUIRED");return s
            s["exit_count"]+=1;s["entry_disabled"]=True;s["state"]="EXIT_INTENT"
            s["reason"]="PNL_UNVERIFIED_OR_LOSS" if loss else "REDUCE_OWNED_INVENTORY"
            self.journal.save(s,"EXIT_BUDGET_CONSUMED_BEFORE_SEND")
            op=await self.backend.prepare_close(view,s["exit_count"])
            self.journal.save(s,"REDUCE_ONLY_INTENT_CREATED")
            await self.backend.send(op["id"])
            s["state"]="DRAINING";self.journal.save(s,"EXIT_DISPATCH_ATTEMPTED_QUERY_NEXT")
        return s
