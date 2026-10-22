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

from .storage import RecoveryRequired

POLICY = dict(symbol="SNDK",direction="SELL_ENTROPY",entry_net_bps="4",exit_residual_bps="2",
              order_usd="11",max_inventory_usd="11",max_unhedged_usd="11",max_loss_usd="0.25",
              entry_wait_seconds=3600,cost_buffer_bps="6.8",slippage_bps="1",max_entries=1,max_exits=4)
POLICY_HASH = hashlib.sha256(json.dumps(POLICY,sort_keys=True).encode()).hexdigest()


def policy_for(direction='SELL_ENTROPY'):
    if direction not in ('BUY_ENTROPY','SELL_ENTROPY'):raise RecoveryRequired('invalid real direction')
    return dict(POLICY,direction=direction)


def policy_hash(policy):
    return hashlib.sha256(json.dumps(policy,sort_keys=True).encode()).hexdigest()


class CycleJournal:
    def __init__(self,path,*,now=time.time):
        self.now=now
        self.db=sqlite3.connect(path,isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("CREATE TABLE IF NOT EXISTS cycle(id INTEGER PRIMARY KEY CHECK(id=1),payload TEXT NOT NULL);"
                              "CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY,observed REAL NOT NULL,kind TEXT NOT NULL);")

    def load(self):
        row=self.db.execute("SELECT payload FROM cycle WHERE id=1").fetchone()
        return json.loads(row[0]) if row else None

    def save(self,data,kind):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("INSERT INTO cycle VALUES(1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",(json.dumps(data,sort_keys=True),))
            self.db.execute("INSERT INTO audit(observed,kind) VALUES(?,?)",(self.now(),kind))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK");raise

    def close(self):self.db.close()


class SingleCycle:
    def __init__(self,journal,backend,*,now=time.time,direction='SELL_ENTROPY'):
        self.journal,self.backend,self.now=journal,backend,now
        self.policy=policy_for(direction);self.policy_hash=policy_hash(self.policy)
        self.lock=asyncio.Lock()

    def authorize(self,*,live_enabled=False):
        if live_enabled is not True:raise RecoveryRequired("explicit live session authorization required")
        if self.journal.load() is not None:raise RecoveryRequired("existing session; use recover, never reset budget")
        self.journal.save(dict(policy=self.policy,policy_hash=self.policy_hash,state="WAITING",started=self.now(),
            deadline=self.now()+3600,entry_used=False,entry_disabled=False,exit_count=0,reason=None),"SESSION_AUTHORIZED_ONCE")

    def recover(self):
        s=self.journal.load()
        if not s or s.get("policy_hash")!=self.policy_hash or s.get('policy')!=self.policy:raise RecoveryRequired("missing or changed policy")
        if s["state"] in ("DONE","EXPIRED"):return
        s.update(state="RECOVERY_REQUIRED",entry_disabled=True,reason="PROCESS_RESTART_NO_ENTRY_RESEND")
        self.journal.save(s,"PROCESS_RESTART_QUERY_ONLY_THEN_OWNED_REDUCTION")

    def stop(self,reason="OPERATOR_STOP"):
        s=self.journal.load();s.update(entry_disabled=True,reason=reason)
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
        view=await self.backend.inspect()
        s['observation']={k:view.get(k) for k in ('positions','positions_match','quotes_valid',
            'fees_complete','pnl_before_funding','evidence_errors')}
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
        if all(q==0 for q in positions.values()) and (s["entry_used"] or s["entry_disabled"] or self.now()>=s["deadline"]):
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
            if s["entry_used"] or s["entry_disabled"] or self.now()>=s["deadline"]:return s
            if entry-D("6.8")<D(4):return s
            # Commit lifetime budget before creating intent or invoking transport.
            s.update(entry_used=True,state="ENTRY_INTENT",reason=None)
            self.journal.save(s,"SINGLE_ENTRY_BUDGET_CONSUMED_BEFORE_SEND")
            op=await self.backend.prepare_open(view)
            s["entry_operation"]=op["id"]
            self.journal.save(s,"ENTRY_INTENT_LINKED")
            await self.backend.send(op["id"])
            s["state"]="MANAGING"
            self.journal.save(s,"ENTRY_DISPATCH_ATTEMPTED_QUERY_NEXT")
            return s
        if not s["entry_used"]:raise RecoveryRequired("unowned position")
        pnl=view.get("pnl_before_funding")
        pnl=D(str(pnl)) if pnl is not None else None
        loss=pnl is None or not pnl.is_finite() or pnl<=D("-.25")
        sign=1 if self.policy['direction']=='BUY_ENTROPY' else -1
        imbalanced=positions['entropy']+positions['lighter']!=0 or positions['entropy']*sign<0 or positions['lighter']*sign>0
        over_cap=any(abs(q)*D(str(view[v+('_ask' if q<0 else '_bid')]))>D(11) for v,q in positions.items())
        reducing=s["entry_disabled"] or loss or imbalanced or over_cap or exit_edge<=D(2) or self.now()>=s["deadline"]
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
