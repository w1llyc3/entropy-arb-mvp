import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
import pytest
from test_live_sessions import manager
from entropy_arb.auto_single_cycle import policy_from_rules
from entropy_arb.workbench import SessionConflict

RULES={'supervision':'ATTENDED_AWAKE','auto_restart':True}

def authorize(service):return service.start('run-first',rules=RULES)['id']

def finish_unsent(service,sid,**changes):
    service.children[sid].poll=lambda:0
    state=service._state(sid);state.mkdir(exist_ok=True)
    policy=service._row(sid)['policy']
    cycle=dict(policy=policy,state='EXPIRED',entry_used=False,termination_reason='READ_RETRY_EXHAUSTED',
        observation=dict(positions_match=True,evidence_errors=[],positions={'entropy':'0','lighter':'0'},outstanding_orders=False))
    cycle.update(changes)
    with sqlite3.connect(state/'cycle.sqlite') as db:
        db.execute('CREATE TABLE IF NOT EXISTS cycle(id INTEGER PRIMARY KEY,payload TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY,observed REAL,kind TEXT)')
        db.execute('INSERT OR REPLACE INTO cycle VALUES(1,?)',(json.dumps(cycle),))
    db.close()
    with sqlite3.connect(state/'ledger.sqlite') as db:
        db.execute('CREATE TABLE IF NOT EXISTS operations(id TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS commands(id TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS legs(id TEXT,operation_id TEXT,venue TEXT,market TEXT,qty TEXT,limit_px TEXT,is_buy INT,reduce_only INT,submit_state TEXT,outcome TEXT,filled TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS fills(leg_id TEXT,qty TEXT,price TEXT,fee TEXT)')
    db.close()


def test_default_disabled_and_attended_required():
    assert not policy_from_rules({}).get('auto_restart')
    with pytest.raises(Exception):policy_from_rules({'auto_restart':True})


def test_cooldown_exactly_once_and_frozen_policy(tmp_path):
    s,launched=manager(tmp_path)
    try:
        sid=authorize(s);finish_unsent(s,sid);s.advance_run(100)
        assert s.run_snapshot()['next_at']==130
        s.advance_run(129);assert len(launched)==1
        with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(lambda _:s.advance_run(131),range(4)))
        r=s.run_snapshot();assert r['round']==2 and r['restarts']==1 and len(launched)==2
        assert s._row(r['current_sid'])['policy']==s._row(sid)['policy']
        assert s.run_report(r['id'])['order_records']==0
        with pytest.raises(SessionConflict):s.start('duplicate',rules=RULES)
    finally:s.close()


@pytest.mark.parametrize('failure',['sent','position','orders','unknown','operator','clock','unclassified','missing-ledger','completed'])
def test_unsafe_round_never_restarts(tmp_path,failure):
    s,launched=manager(tmp_path)
    try:
        sid=authorize(s);changes={}
        if failure=='sent':changes['entry_used']=True
        if failure=='completed':changes['state']='DONE'
        if failure in ('operator','clock','unclassified'):changes['termination_reason']=failure
        if failure in ('position','orders','unknown'):
            o=dict(positions_match=True,evidence_errors=[],positions={'entropy':'0','lighter':'0'},outstanding_orders=False)
            if failure=='position':o['positions']['entropy']='.1'
            if failure=='orders':o['outstanding_orders']=True
            if failure=='unknown':o['positions_match']=False
            changes['observation']=o
        finish_unsent(s,sid,**changes)
        if failure=='missing-ledger':(s._state(sid)/'ledger.sqlite').unlink()
        s.advance_run(100);s.advance_run(999)
        assert len(launched)==1 and not s.run_snapshot()['active']
    finally:s.close()


def test_stop_wins_during_slow_preflight(tmp_path):
    s,launched=manager(tmp_path);entered=threading.Event();release=threading.Event()
    try:
        sid=authorize(s);finish_unsent(s,sid);s.advance_run(100)
        def read():entered.set();assert release.wait(5);return None
        s._refresh_readonly=read
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(s.advance_run,131);assert entered.wait(5)
            s.stop(sid);release.set();future.result()
        assert len(launched)==1 and s.run_snapshot()['status']=='STOPPED'
    finally:release.set();s.close()


def test_five_attempts_maximum_and_no_budget_reset(tmp_path):
    s,launched=manager(tmp_path)
    try:
        sid=authorize(s)
        for i in range(5):
            finish_unsent(s,sid);s.advance_run(10000*i)
            r=s.run_snapshot();s.advance_run(r['next_at']+1);sid=s.run_snapshot()['current_sid']
        finish_unsent(s,sid);s.advance_run(100000)
        assert s.run_snapshot()['reason']=='RESTART_LIMIT_REACHED' and len(launched)==6
    finally:s.close()


def test_process_restart_never_reauthorizes_task(tmp_path):
    s,launched=manager(tmp_path);sid=authorize(s);finish_unsent(s,sid);s.advance_run(100);s.close()
    s,launched=manager(tmp_path)
    try:
        assert s.run_snapshot()['reason']=='CONTROL_RESTART_REVIEW_REQUIRED'
        s.advance_run(1000);assert not launched
    finally:s.close()


def test_existing_intent_blocks_even_if_cycle_says_unsent(tmp_path):
    s,launched=manager(tmp_path)
    try:
        sid=authorize(s);finish_unsent(s,sid)
        with sqlite3.connect(s._state(sid)/'ledger.sqlite') as db:db.execute("INSERT INTO operations VALUES('unlinked-intent')")
        s.advance_run(100);assert s.run_snapshot()['status']=='ATTENTION' and len(launched)==1
    finally:s.close()


def test_failed_refresh_or_changed_gate_cannot_launch(tmp_path):
    s,launched=manager(tmp_path)
    try:
        sid=authorize(s);finish_unsent(s,sid);s.advance_run(100)
        s.gate=lambda:dict(ready=False,blockers=['changed'])
        s.advance_run(131);assert s.run_snapshot()['reason']=='RESTART_PREFLIGHT_FAILED'
        assert len(launched)==1
    finally:s.close()


def test_finite_task_deadline_not_reset_by_round(tmp_path):
    s,launched=manager(tmp_path)
    try:
        sid=s.start('finite',rules=dict(RULES,duration_explicit=True,duration_minutes=1))['id']
        finish_unsent(s,sid);r=s.run_snapshot();s.advance_run(r['deadline']+1)
        assert s.run_snapshot()['reason']=='RUN_DEADLINE_REACHED' and len(launched)==1
    finally:s.close()


def test_clock_gap_before_launch_cancels_claim(tmp_path):
    from entropy_arb.continuity import ClockContinuity
    s,launched=manager(tmp_path)
    try:
        sid=authorize(s);finish_unsent(s,sid);s.advance_run(100)
        t=[0.];s.run_clock=ClockContinuity(wall=lambda:t[0],monotonic=lambda:t[0]);s.run_clock.observe()
        def read():t[0]=30;return None
        s._refresh_readonly=read;s.advance_run(131)
        assert len(launched)==1 and s.run_snapshot()['reason']=='CLOCK_OR_SCHEDULER_INTERRUPTION'
    finally:s.close()


@pytest.mark.parametrize('change',[None,'account_domain','candidate_sha256','missing'])
def test_restart_identity_bound_to_initial_authorization(tmp_path,change):
    s,launched=manager(tmp_path)
    try:
        sid=authorize(s);rid=s.run_snapshot()['id']
        original={'account_domain':'a'*64,'candidate_sha256':'b'*64}
        first=tmp_path/'first.json';first.write_text(json.dumps(original))
        second=tmp_path/'second.json';current=dict(original)
        if change=='missing':current.pop('account_domain')
        elif change:current[change]='c'*64
        second.write_text(json.dumps(current))
        s.db.execute('UPDATE sessions SET startup_readonly=? WHERE id=?',(str(first),sid))
        s.gate=None
        assert s._same_run_evidence(rid,second) is (change is None)
    finally:s.close()
