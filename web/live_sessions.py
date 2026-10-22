"""8770 control plane for isolated real workers; no signer lives in the web app."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
import uuid

from entropy_arb.auto_single_cycle import POLICY,policy_for,normalize_policy,policy_from_rules,policy_hash
from entropy_arb.live_execution import LIVE_ACK
from entropy_arb.live_transport import read_operator_env
from entropy_arb.ownership import OwnerLock
from entropy_arb.release_gate import require_manual_entry_evidence
from entropy_arb.workbench import SessionConflict

ROOT=Path(__file__).resolve().parents[1]


def readonly(path):
    db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=1)
    db.row_factory=sqlite3.Row
    return closing(db)


class LiveSessions:
    def __init__(self,directory,env_file=None,*,launcher=None,gate=None):
        self.directory=Path(directory).resolve();self.directory.mkdir(parents=True,exist_ok=True)
        self.env_file=Path(env_file).resolve() if env_file else None
        self.python=ROOT/'.venv-live/Scripts/python.exe'
        self.launcher=launcher or subprocess.Popen
        self.gate=gate
        self.lock=threading.RLock();self.children={}
        self.db=sqlite3.connect(self.directory/'control.sqlite',check_same_thread=False,isolation_level=None)
        self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,key TEXT UNIQUE NOT NULL,created REAL NOT NULL)')
        if 'policy' not in {r[1] for r in self.db.execute('PRAGMA table_info(sessions)')}:
            self.db.execute('ALTER TABLE sessions ADD COLUMN policy TEXT')

    def close(self):
        # Workers intentionally survive closing/restarting the dashboard.
        self.db.close()

    def readiness(self):
        if self.gate:return self.gate()
        if not self.env_file:return dict(ready=False,blockers=['LIVE_ENV_NOT_CONFIGURED'])
        if not self.python.exists():return dict(ready=False,blockers=['PINNED_RUNTIME_MISSING'])
        try:
            values=read_operator_env(self.env_file,secrets=False)
            current=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
            blockers=[]
            if values.get('ENTROPY_LIVE_TEST')!='YES':blockers.append('DEPLOYMENT_OPT_IN_REQUIRED')
            if values.get('ENTROPY_REVIEWED_COMMIT')!=current:blockers.append('REVIEWED_COMMIT_MISMATCH')
            if subprocess.check_output(['git','status','--porcelain'],cwd=ROOT,text=True).strip():blockers.append('EXECUTION_CHECKOUT_NOT_CLEAN')
            accounts=dict(entropy=values.get('ENTROPY_HL_ACCOUNT','').lower(),lighter=values.get('LIGHTER_ACCOUNT_INDEX',''))
            accounts['lighter']=str(int(accounts['lighter']))
            try:require_manual_entry_evidence(ROOT,accounts=accounts)
            except Exception:blockers.append('SOURCE_SOAK_RESUME_OR_ACCOUNT_EVIDENCE_REQUIRED')
            return dict(ready=not blockers,blockers=blockers)
        except Exception:return dict(ready=False,blockers=['PUBLIC_CONFIGURATION_UNAVAILABLE'])

    def _row(self,sid):
        row=self.db.execute('SELECT * FROM sessions WHERE id=?',(sid,)).fetchone()
        if not row:raise KeyError(sid)
        out=dict(row);out['policy']=json.loads(out['policy']) if out['policy'] else dict(POLICY)
        if out['policy']!=normalize_policy(out['policy']):raise SessionConflict('stored real policy mismatch')
        return out

    def _state(self,sid):return self.directory/self._row(sid)['id']

    def _running(self,sid):
        child=self.children.get(sid)
        if child is not None:return child.poll() is None
        lock=OwnerLock(dict(automatic_state=str(self._state(sid))))
        if not lock.acquire():return True
        lock.close();return False

    def report(self,sid):
        with self.lock:
            row=self._row(sid);state=self._state(sid);cycle=None;events=[];orders=[];fills=[]
            try:
                if (state/'cycle.sqlite').exists():
                    with readonly(state/'cycle.sqlite') as db:
                        r=db.execute('SELECT payload FROM cycle WHERE id=1').fetchone()
                        cycle=json.loads(r[0]) if r else None
                        if cycle and cycle.get('policy')!=row['policy']:raise ValueError('cycle policy mismatch')
                        events=[dict(r) for r in db.execute('SELECT observed,kind FROM audit ORDER BY seq DESC LIMIT 100')]
                if (state/'ledger.sqlite').exists():
                    with readonly(state/'ledger.sqlite') as db:
                        orders=[dict(r) for r in db.execute('SELECT id,operation_id,venue,market,qty,limit_px,is_buy,reduce_only,submit_state,outcome,filled FROM legs ORDER BY rowid')]
                        fills=[dict(r) for r in db.execute('SELECT leg_id,qty,price,fee FROM fills ORDER BY rowid')]
            except (sqlite3.Error,ValueError):
                return dict(id=sid,created=row['created'],state='EVIDENCE_UNAVAILABLE',mode='REAL_AUTOMATIC',policy=row['policy'],orders=[],fills=[],events=[],worker_running=self._running(sid))
            running=self._running(sid)
            terminal=cycle and cycle.get('state') in ('DONE','EXPIRED')
            status=cycle['state'] if terminal or running and cycle else 'STARTING' if running else 'RECOVERY_REQUIRED'
            return dict(id=sid,created=row['created'],state=status,mode='REAL_AUTOMATIC',policy=row['policy'],
                cycle=cycle,orders=orders,fills=fills,events=events,worker_running=running,
                stop_requested=(state/'STOP').exists(),settlement_verified=False,
                report_type='REAL_EXECUTION_EVIDENCE_NOT_SETTLEMENT',financial_complete=bool(terminal and cycle.get('financial_complete')))

    def snapshot(self):
        with self.lock:
            rows=list(self.db.execute('SELECT id FROM sessions ORDER BY created DESC'))
            sessions=[self.report(r['id']) for r in rows]
            return dict(policy=POLICY,readiness=self.readiness(),sessions=sessions,
                active=next((s for s in sessions if s['state'] not in ('DONE','EXPIRED') or s['worker_running']),None))

    def _launch(self,sid,*,resume=False):
        state=self._state(sid);state.mkdir(parents=True,exist_ok=True)
        args=[str(self.python),'-m','entropy_arb.auto_live','run','--env-file',str(self.env_file),
              '--state-dir',str(state),'--accept-real-orders',LIVE_ACK,'--direction',self._row(sid)['policy']['direction']]
        if resume:args.append('--resume')
        policy_path=state/'policy.json'
        temporary=state/'policy.tmp'
        temporary.write_text(json.dumps(self._row(sid)['policy'],sort_keys=True),encoding='utf-8')
        temporary.replace(policy_path)
        args.extend(['--policy-file',str(policy_path),'--policy-hash',policy_hash(self._row(sid)['policy'])])
        # No shell, no environment changes, no credentials in argv or UI.
        with (state/('worker-'+str(time.time_ns())+'.log')).open('ab') as log:
            self.children[sid]=self.launcher(args,cwd=ROOT,stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))

    def start(self,key,direction='SELL_ENTROPY',*,rules=None):
        policy=policy_from_rules(rules) if rules is not None else policy_for(direction)
        if not isinstance(key,str) or not 1<=len(key)<=128:raise ValueError('invalid idempotency key')
        with self.lock:
            previous=self.db.execute('SELECT id FROM sessions WHERE key=?',(key,)).fetchone()
            if previous:
                if self._row(previous['id'])['policy']!=policy:raise SessionConflict('idempotency key reused with different direction or parameters')
                return self.report(previous['id'])
            snapshot=self.snapshot()
            if snapshot['active']:raise SessionConflict('existing real session requires recovery; no new entry')
            if not snapshot['readiness']['ready']:raise SessionConflict('real entry gates closed: '+','.join(snapshot['readiness']['blockers']))
            sid=uuid.uuid4().hex
            # Receipt precedes launch. A crash here blocks/requires recovery; replay
            # must never create another worker or allocate another session budget.
            self.db.execute('INSERT INTO sessions(id,key,created,policy) VALUES(?,?,?,?)',(sid,key,time.time(),json.dumps(policy,sort_keys=True)))
            self._launch(sid)
            return self.report(sid)

    def stop(self,sid):
        with self.lock:
            state=self._state(sid);state.mkdir(parents=True,exist_ok=True)
            (state/'STOP').touch()
            return self.report(sid)

    def resume(self,sid):
        with self.lock:
            report=self.report(sid)
            if report['worker_running'] or report['state'] in ('DONE','EXPIRED'):return report
            if not (self._state(sid)/'cycle.sqlite').exists():
                raise SessionConflict('worker never authorized; inspect retained startup evidence, no budget reset')
            # --resume cannot re-open. It rechecks deployment/ownership and only
            # queries, cancels or reduces verified inventory. STOP remains intact.
            self._launch(sid,resume=True)
            return self.report(sid)
