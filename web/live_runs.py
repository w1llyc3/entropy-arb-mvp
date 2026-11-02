"""Durable, opt-in retries of proven unsent sessions. No order transport here."""
import json
import threading
import time
import uuid
from pathlib import Path
from contextlib import closing
import sqlite3

from entropy_arb.auto_live import empty_entry_ledger
from entropy_arb.workbench import SessionConflict
from entropy_arb.continuity import ClockContinuity

OPEN_RUNS=('RUNNING','COOLDOWN','CHECKING')
DELAYS=(30,60,120,240,300)

class LiveRuns:
    def init_runs(self):
        self.run_clock=ClockContinuity();self.run_clock.observe()
        self.closed=False;self.shutdown=threading.Event();self.supervisor=None
        self.db.execute("CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,key TEXT UNIQUE,created REAL,policy TEXT,status TEXT,current_sid TEXT,restarts INTEGER,next_at REAL,reason TEXT)")
        if 'deadline' not in {r[1] for r in self.db.execute('PRAGMA table_info(runs)')}:self.db.execute('ALTER TABLE runs ADD COLUMN deadline REAL')
        self.db.execute("CREATE TABLE IF NOT EXISTS run_members(run_id TEXT,sid TEXT UNIQUE,ordinal INTEGER,PRIMARY KEY(run_id,ordinal))")
        self.db.execute("CREATE TABLE IF NOT EXISTS run_events(seq INTEGER PRIMARY KEY,run_id TEXT,observed REAL,kind TEXT)")
        # Authorization never survives a control-process restart.
        self.db.execute("UPDATE runs SET status='ATTENTION',next_at=NULL,reason='CONTROL_RESTART_REVIEW_REQUIRED' WHERE status IN ('RUNNING','COOLDOWN','CHECKING')")

    def _run_update(self,rid,status,reason,next_at=None):
        self.db.execute('UPDATE runs SET status=?,reason=?,next_at=? WHERE id=?',(status,reason,next_at,rid))
        self.db.execute('INSERT INTO run_events(run_id,observed,kind) VALUES(?,?,?)',(rid,time.time(),reason))

    def run_snapshot(self,rid=None):
        with self.lock:
            row=self.db.execute('SELECT * FROM runs WHERE id=?',(rid,)).fetchone() if rid else self.db.execute('SELECT * FROM runs ORDER BY created DESC LIMIT 1').fetchone()
            if not row:return None
            r=dict(row);r['policy']=json.loads(r['policy']);r['max_restarts']=5
            r['members']=[v[0] for v in self.db.execute('SELECT sid FROM run_members WHERE run_id=? ORDER BY ordinal',(r['id'],))]
            r['round']=len(r['members']);r['active']=r['status'] in OPEN_RUNS
            r['events']=[dict(v) for v in self.db.execute('SELECT observed,kind FROM run_events WHERE run_id=? ORDER BY seq DESC LIMIT 50',(r['id'],))]
            return r

    def run_report(self,rid):
        with self.lock:
            r=self.run_snapshot(rid)
            if not r:raise KeyError(rid)
            rounds=[self.report(s) for s in r['members']]
            # Prior rounds are proven empty before each launch. Only the last
            # round can own fills; never add repeated account snapshots as PnL.
            last=rounds[-1] if rounds else {}
            mark=(last.get('cycle') or {}).get('observation') or {}
            estimate=mark.get('pnl_before_funding') if mark.get('fees_complete') else None
            return dict(run=r,sessions=rounds,order_records=sum(len(s['orders']) for s in rounds),
                fill_records=sum(len(s['fills']) for s in rounds),pnl_before_funding_estimate=estimate,estimate_observed_at=mark.get('observed_at'),settlement_verified=False,
                budget_scope='ONE_ENTRY_ACROSS_RUN; PRIOR_ROUNDS_MUST_HAVE_EMPTY_LEDGERS')

    def _run_for(self,sid):
        return self.db.execute('SELECT r.* FROM runs r JOIN run_members m ON r.id=m.run_id WHERE m.sid=?',(sid,)).fetchone()

    def _empty_round(self,sid):
        s=self.report(sid);c=s.get('cycle') or {};o=c.get('observation') or {}
        if s['worker_running'] or s.get('stop_requested') or c.get('entry_used') is not False:return False
        if s['state']!='EXPIRED' or c.get('termination_reason')!='READ_RETRY_EXHAUSTED':return False
        if not o.get('positions_match') or o.get('evidence_errors') or o.get('outstanding_orders') is not False:return False
        try:
            from decimal import Decimal
            if any(Decimal(o['positions'][v])!=0 for v in ('entropy','lighter')):return False
        except Exception:return False
        return empty_entry_ledger(self._state(sid))

    def _same_run_evidence(self,rid,proof):
        if self.gate:return True  # isolated synthetic gate only
        try:
            first=self.db.execute('SELECT sid FROM run_members WHERE run_id=? ORDER BY ordinal LIMIT 1',(rid,)).fetchone()[0]
            original=json.loads(Path(self._row(first)['startup_readonly']).read_text(encoding='utf-8'))
            current=json.loads(Path(proof).read_text(encoding='utf-8'))
            return all(isinstance(original.get(k),str) and len(original[k])==64 and original[k]==current.get(k)
                for k in ('account_domain','candidate_sha256'))
        except Exception:return False

    def _all_empty(self,rid):
        members=[r[0] for r in self.db.execute('SELECT sid FROM run_members WHERE run_id=?',(rid,))]
        return bool(members) and all(self._empty_round(s) for s in members)

    def interrupt_runs(self,reason='CLOCK_OR_SCHEDULER_INTERRUPTION'):
        with self.lock:
            for row in self.db.execute("SELECT * FROM runs WHERE status IN ('RUNNING','COOLDOWN','CHECKING')").fetchall():
                self._run_update(row['id'],'ATTENTION',reason)
                state=self._state(row['current_sid']);state.mkdir(parents=True,exist_ok=True);(state/'STOP').touch()

    def check_run_clock(self):
        with self.lock:
            if self.run_clock.observe():self.interrupt_runs()

    def start_supervisor(self):
        if self.supervisor:return
        def loop():
            while not self.shutdown.wait(1):
                try:self.advance_run()
                except Exception:
                    self.interrupt_runs('SUPERVISOR_ERROR_REVIEW_REQUIRED')
        self.supervisor=threading.Thread(target=loop,name='unsent-session-restart',daemon=True);self.supervisor.start()

    def advance_run(self,now=None):
        now=time.time() if now is None else now
        with self.lock:
            if self.closed:return
            self.check_run_clock()
            row=self.db.execute("SELECT * FROM runs WHERE status IN ('RUNNING','COOLDOWN','CHECKING') ORDER BY created LIMIT 1").fetchone()
            if not row:return
            r=dict(row);rid=r['id'];s=self.report(r['current_sid'])
            if r.get('deadline') is not None and now>=r['deadline']:
                self._run_update(rid,'STOPPED','RUN_DEADLINE_REACHED');(self._state(r['current_sid'])/'STOP').touch();return
            if r['status']=='CHECKING':return  # Only one claim can refresh/launch.
            if r['status']=='RUNNING':
                if s['worker_running']:return
                if s['state']=='DONE':self._run_update(rid,'COMPLETED','ONE_CYCLE_FINISHED_NO_REENTRY');return
                if not self._all_empty(rid):self._run_update(rid,'ATTENTION','RESTART_NOT_PROVEN_SAFE');return
                if r['restarts']>=5:self._run_update(rid,'ATTENTION','RESTART_LIMIT_REACHED');return
                self._run_update(rid,'COOLDOWN','UNSENT_RETRY_COOLDOWN',now+DELAYS[r['restarts']]);return
            if now<r['next_at']:return
            if not self._all_empty(rid):self._run_update(rid,'ATTENTION','RESTART_NOT_PROVEN_SAFE');return
            # Count every attempt, including failed account checks. Never reset budgets.
            self.db.execute('UPDATE runs SET restarts=restarts+1 WHERE id=?',(rid,))
            self._run_update(rid,'CHECKING','RESTART_ACCOUNT_CHECK')
            policy=json.loads(r['policy'])
        # Stop is allowed while the slow read-only subprocess is in progress.
        try:
            gates=self.readiness(policy)
            if not gates.get('can_start_preflight',gates['ready']):raise SessionConflict('gates')
            proof=self._refresh_readonly()
            checked=self.readiness(policy,readonly_path=proof)
            if not checked['ready']:raise SessionConflict('account gates')
        except Exception:
            with self.lock:
                row=self.db.execute('SELECT status FROM runs WHERE id=?',(rid,)).fetchone()
                if not self.closed and row['status']=='CHECKING':self._run_update(rid,'ATTENTION','RESTART_PREFLIGHT_FAILED')
            return
        with self.lock:
            self.check_run_clock()
            row=self.db.execute('SELECT * FROM runs WHERE id=?',(rid,)).fetchone()
            if self.closed or row['status']!='CHECKING':return
            if row['deadline'] is not None and time.time()>=row['deadline']:
                self._run_update(rid,'STOPPED','RUN_DEADLINE_REACHED');return
            if not self._all_empty(rid):self._run_update(rid,'ATTENTION','RESTART_NOT_PROVEN_SAFE');return
            if not self._same_run_evidence(rid,proof):self._run_update(rid,'ATTENTION','RUN_IDENTITY_CHANGED');return
            # Re-evaluate deployment/source/account evidence at the final launch boundary.
            if not self.readiness(policy,readonly_path=proof)['ready']:
                self._run_update(rid,'ATTENTION','RESTART_FINAL_GATE_FAILED');return
            sid=uuid.uuid4().hex;ordinal=self.db.execute('SELECT count(*) FROM run_members WHERE run_id=?',(rid,)).fetchone()[0]+1
            self.db.execute('BEGIN IMMEDIATE')
            try:
                self.db.execute('INSERT INTO sessions(id,key,created,policy,startup_readonly) VALUES(?,?,?,?,?)',
                    (sid,'run-'+rid+'-'+str(ordinal),time.time(),json.dumps(policy,sort_keys=True),str(proof) if proof else None))
                self.db.execute('INSERT INTO run_members VALUES(?,?,?)',(rid,sid,ordinal))
                self.db.execute('UPDATE runs SET current_sid=? WHERE id=?',(sid,rid))
                self._run_update(rid,'RUNNING','RESTART_RECEIPT_COMMITTED')
                self.db.execute('COMMIT')
            except BaseException:self.db.execute('ROLLBACK');raise
            try:self._launch(sid)
            except Exception:self._run_update(rid,'ATTENTION','RESTART_LAUNCH_FAILED')
