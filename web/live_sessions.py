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
from entropy_arb.release_gate import entry_evidence
from entropy_arb.workbench import SessionConflict

from web.live_runs import LiveRuns

ROOT=Path(__file__).resolve().parents[1]


def readonly(path):
    db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=1)
    db.row_factory=sqlite3.Row
    return closing(db)


class LiveSessions(LiveRuns):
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
        if 'startup_readonly' not in {r[1] for r in self.db.execute('PRAGMA table_info(sessions)')}:
            self.db.execute('ALTER TABLE sessions ADD COLUMN startup_readonly TEXT')
        self.db.execute('CREATE TABLE IF NOT EXISTS draft(id INTEGER PRIMARY KEY CHECK(id=1),version INTEGER NOT NULL,policy TEXT NOT NULL,updated REAL NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS draft_commands(key TEXT PRIMARY KEY,payload TEXT NOT NULL,result TEXT NOT NULL)')

        self.init_runs()

    def close(self):
        # Workers intentionally survive closing/restarting the dashboard.
        with self.lock:self.closed=True
        self.shutdown.set()
        if self.supervisor:self.supervisor.join(timeout=95)
        self.db.close()

    def readiness(self,policy=None,readonly_path=None):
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
            evidence=None
            try:
                evidence=entry_evidence(ROOT,accounts=accounts,readonly_path=readonly_path,attended_policy=policy)
                blockers.extend(evidence['blockers'])
            except Exception:blockers.append('EVIDENCE_UNAVAILABLE')
            refreshable={'readonly_current_source','fresh_readonly_check','same_account_domain',
                'native_sdk','flat_accounts_and_zero_fee_policy','historical_execution_contract'}
            hard=[b for b in blockers if b not in refreshable]
            return dict(ready=not blockers,can_start_preflight=not hard,blockers=blockers,
                preflight_required=True,checks=evidence['checks'] if evidence else {},
                waived_checks=evidence['waived_checks'] if evidence else [],
                scope=evidence['test_mode'] if evidence else 'UNVERIFIED',reviewed_commit=current)
        except Exception:return dict(ready=False,blockers=['PUBLIC_CONFIGURATION_UNAVAILABLE'])

    def _refresh_readonly(self):
        if self.gate:return None  # injected offline validation gate only
        output=ROOT/'.web/prelive-validation'/('startup-'+uuid.uuid4().hex+'.json')
        state=output.with_suffix('.state')
        try:
            result=subprocess.run([str(self.python),str(ROOT/'tools/prelive_readonly.py'),
                '--env-file',str(self.env_file),'--output',str(output),'--state-dir',str(state)],
                cwd=ROOT,capture_output=True,timeout=90,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            if result.returncode or not output.exists():raise RuntimeError('read failed')
        except Exception:
            failure=output.with_name(output.stem+'-failure.json')
            failure.write_text(json.dumps(dict(ok=False,observed_at=time.time(),real_orders_sent=0,
                reason='STARTUP_READONLY_FAILED')),encoding='utf-8')
            raise SessionConflict('startup read-only check failed; no worker launched; retry after checking network') from None
        return output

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
                        columns={r[1] for r in db.execute('PRAGMA table_info(audit)')}
                        fields='observed,kind,detail' if 'detail' in columns else 'observed,kind'
                        events=[dict(r) for r in db.execute('SELECT '+fields+' FROM audit ORDER BY seq DESC LIMIT 100')]
                        for event in events:
                            if event.get('detail'):event['detail']=json.loads(event['detail'])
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
            draft=self.draft()
            return dict(run=self.run_snapshot(),policy=policy_from_rules({}),draft=draft,readiness=self.readiness(draft['policy']),sessions=sessions,
                active=next((s for s in sessions if s['state'] not in ('DONE','EXPIRED') or s['worker_running']),None))

    def draft(self):
        with self.lock:
            row=self.db.execute('SELECT version,policy,updated FROM draft WHERE id=1').fetchone()
            if not row:return dict(version=0,policy=None,policy_hash=None,updated=None)
            p=normalize_policy(json.loads(row['policy']))
            # Only new, explicitly selected finite drafts may retain an expiry.
            # Frozen session receipts and their hashes are never migrated.
            if not p.get('duration_explicit',False):
                p=dict(p,entry_wait_seconds=0,duration_explicit=False)
            return dict(version=row['version'],policy=p,policy_hash=policy_hash(p),updated=row['updated'])

    def save_draft(self,key,rules,version):
        policy=policy_from_rules(rules)
        if not isinstance(key,str) or not 1<=len(key)<=128 or type(version) is not int or version<0:
            raise ValueError('invalid draft command')
        payload=json.dumps(dict(policy=policy,version=version),sort_keys=True)
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                previous=self.db.execute('SELECT * FROM draft_commands WHERE key=?',(key,)).fetchone()
                if previous:
                    if previous['payload']!=payload:raise SessionConflict('draft key reused with different parameters')
                    result=json.loads(previous['result'])
                else:
                    if (self.run_snapshot() or {}).get('active'):raise SessionConflict('running task parameters are frozen')
                    if self.draft()['version']!=version:raise SessionConflict('draft changed in another window; refresh before saving')
                    for row in self.db.execute('SELECT id FROM sessions').fetchall():
                        report=self.report(row['id'])
                        if report['state'] not in ('DONE','EXPIRED') or report['worker_running']:
                            raise SessionConflict('running real session parameters are frozen')
                    result=dict(version=version+1,policy=policy,policy_hash=policy_hash(policy),updated=time.time())
                    self.db.execute('INSERT INTO draft VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version,policy=excluded.policy,updated=excluded.updated',
                        (result['version'],json.dumps(policy,sort_keys=True),result['updated']))
                    self.db.execute('INSERT INTO draft_commands VALUES(?,?,?)',(key,payload,json.dumps(result,sort_keys=True)))
                self.db.execute('COMMIT');return result
            except BaseException:
                self.db.execute('ROLLBACK');raise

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
        proof=self._row(sid).get('startup_readonly')
        if proof:args.extend(['--startup-readonly-path',proof])
        # No shell, no environment changes, no credentials in argv or UI.
        with (state/('worker-'+str(time.time_ns())+'.log')).open('ab') as log:
            self.children[sid]=self.launcher(args,cwd=ROOT,stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))

    def start(self,key,direction='SELL_ENTROPY',*,rules=None,draft_version=None):
        policy=policy_from_rules(rules) if rules is not None else policy_from_rules({'direction':direction})
        if not isinstance(key,str) or not 1<=len(key)<=128:raise ValueError('invalid idempotency key')
        with self.lock:
            previous=self.db.execute('SELECT id FROM sessions WHERE key=?',(key,)).fetchone()
            if previous:
                if self._row(previous['id'])['policy']!=policy:raise SessionConflict('idempotency key reused with different direction or parameters')
                return self.report(previous['id'])
            if draft_version is not None:
                draft=self.draft()
                if type(draft_version) is not int or draft_version<=0 or draft['version']!=draft_version or draft['policy']!=policy:
                    raise SessionConflict('save the current real parameters before starting; draft changed or not saved')
            snapshot=self.snapshot()
            if (snapshot.get('run') or {}).get('active'):raise SessionConflict('existing run requires stop or completion')
            if snapshot['active']:raise SessionConflict('existing real session requires recovery; no new entry')
            readiness=self.readiness(policy)
            if not readiness.get('can_start_preflight',readiness['ready']):raise SessionConflict('real entry gates closed: '+','.join(readiness['blockers']))
            proof=self._refresh_readonly()
            checked=self.readiness(policy,readonly_path=proof)
            if not checked['ready']:raise SessionConflict('startup read-only gates closed: '+','.join(checked['blockers']))
            sid=uuid.uuid4().hex
            # Receipt precedes launch. A crash here blocks/requires recovery; replay
            # must never create another worker or allocate another session budget.
            self.db.execute('BEGIN IMMEDIATE')
            try:
                self.db.execute('INSERT INTO sessions(id,key,created,policy,startup_readonly) VALUES(?,?,?,?,?)',
                    (sid,key,time.time(),json.dumps(policy,sort_keys=True),str(proof) if proof else None))
                if policy.get('auto_restart'):
                    rid=uuid.uuid4().hex
                    self.db.execute('INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?)',(rid,key,time.time(),json.dumps(policy,sort_keys=True),'RUNNING',sid,0,None,'RUN_AUTHORIZED',time.time()+policy['entry_wait_seconds'] if policy['entry_wait_seconds'] else None))
                    self.db.execute('INSERT INTO run_members VALUES(?,?,?)',(rid,sid,1))
                    self._run_update(rid,'RUNNING','RUN_AUTHORIZED')
                self.db.execute('COMMIT')
            except BaseException:self.db.execute('ROLLBACK');raise
            self._launch(sid)
            return self.report(sid)

    def stop(self,sid):
        with self.lock:
            run=self._run_for(sid)
            if run:
                self._run_update(run['id'],'STOPPED','OPERATOR_STOP')
                sid=run['current_sid']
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
