"""Real worker process validation against a durable synthetic exchange only.

Never changes env, starts a production worker, touches 8766, or claims real fills.
Fresh output required. A short run is NOT 24h or actual Windows recovery proof.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from decimal import Decimal
from contextlib import closing

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from entropy_arb.auto_single_cycle import policy_from_rules
from entropy_arb.release_gate import candidate_digest,SOAK_MIN_SECONDS
from tools.auto_worker_fixture import Exchange,worker


def wait_until(predicate,timeout=20):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        value=predicate()
        if value:return value
        time.sleep(.05)
    raise AssertionError('validation condition timed out')


def retained_hashes(directory):
    result={}
    for path in sorted(directory.rglob('*.sqlite')):
        with closing(sqlite3.connect(path)) as db:db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        result[str(path.relative_to(directory))]=hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def scenario(directory,direction,fault,*,hold_seconds=0,heartbeat=None,observe_seconds=0,attended=False,unlimited=False,auto_restart=False):
    from fastapi.testclient import TestClient
    from web.workbench import create_app
    from web.live_sessions import LiveSessions
    directory.mkdir(parents=True,exist_ok=False)
    exchange=Exchange(directory/'exchange.sqlite',direction,fault)
    children=[]
    def launch(args,**kwargs):
        state=Path(args[args.index('--state-dir')+1])
        (state/'validation-only.json').write_text(json.dumps(dict(exchange=str(exchange.path.resolve()),mode='SYNTHETIC_ONLY')))
        argv=[sys.executable,str(Path(__file__).resolve()),'--child',str(state),
              '--exchange',str(exchange.path)]
        if '--resume' in args:argv.append('--resume-child')
        child=subprocess.Popen(argv,**kwargs);children.append(child);return child
    def factory(path,env):return LiveSessions(path,env_file=directory/'unused.env',launcher=launch,
        gate=lambda:dict(ready=True,blockers=[],synthetic_validation_only=True))
    rules=dict(symbol='SNDK',strategy='SPREAD',run_mode='REAL_AUTO',direction=direction,
        entry_bps=4,exit_bps=2,order_usd=11,max_inventory_usd=11,max_unhedged_usd=11,
        duration_explicit=True,duration_minutes=min(1440,max(60,int(hold_seconds/60)+1)) if hold_seconds else 1440 if observe_seconds else 60,fee_entropy_bps=.9,fee_lighter_bps=0,slippage_bps=1,funding_buffer_bps=1,max_loss_usd=.25)
    if attended:rules['supervision']='ATTENDED_AWAKE'
    if unlimited:rules['duration_minutes']=0
    if auto_restart:rules['auto_restart']=True
    sid=None
    try:
        with TestClient(create_app(state_dir=directory/'ui',data_root=directory/'no-market-data',live_factory=factory)) as client:
            draft=client.post('/api/live/draft',json=dict(key='validation-save',rules=rules,version=0))
            assert draft.status_code==200
            body=dict(key='validation-start',rules=rules,draft_version=1)
            started=client.post('/api/live/start',json=body);assert started.status_code==200,started.text
            sid=started.json()['id']
            for _ in range(5):assert client.post('/api/live/start',json=body).json()['id']==sid
            assert len(children)==1
            def report():return client.get('/api/live/'+sid+'/report').json()
            if fault=='crash_before_submit':
                wait_until(lambda:children[0].poll() is not None)
                assert children[0].returncode==80 and not exchange.orders()
                assert client.post('/api/live/'+sid+'/resume',json={}).status_code==200
            else:wait_until(lambda:len(exchange.orders())>=2)
            held=0
            windows=None
            if hold_seconds or observe_seconds:
                initial=wait_until(lambda:(r if (r:=report()).get('cycle',{}).get('state')=='MANAGING' else None))
                armed=time.time();began=time.monotonic()
                duration=observe_seconds or hold_seconds
                while time.monotonic()-began<duration:
                    r=report();held=time.monotonic()-began
                    clock=[e for e in r['events'] if e['kind']=='CLOCK_INTERRUPTION_BOOKS_INVALIDATED' and e['observed']>=armed]
                    if observe_seconds and clock:
                        from tools.observe_session_resume import power_events,observed_sleep
                        from datetime import datetime
                        rows=power_events(armed,time.time()+2)
                        wakes=[e for e in rows if (e.get('provider')=='Microsoft-Windows-Kernel-Power' and e.get('id')==107) or (e.get('provider')=='Microsoft-Windows-Power-Troubleshooter' and e.get('id')==1)]
                        correlated=any(abs(datetime.fromisoformat(w['utc'].replace('Z','+00:00')).timestamp()-e['observed'])<=20 for w in wakes for e in clock)
                        verified=bool(observed_sleep(rows) and correlated)
                        windows=dict(real_windows_sleep_verified=verified,power_events=rows,clock_recovery_observed=True,books_invalidated=True)
                        if not verified:return dict(passed=False,status='INCONCLUSIVE_GAP_WITHOUT_CORRELATED_POWER_EVENT',**windows)
                        break
                    if r['state']=='DONE':
                        # The bounded policy may expire at exactly 24h; this is
                        # allowed only after a full actual worker lifetime.
                        lifetime=r['cycle'].get('ended',0)-r['cycle']['started']
                        if observe_seconds or lifetime<hold_seconds:raise AssertionError('worker closed before requested observation interval')
                        break
                    assert r['worker_running'] and r['state']=='MANAGING'
                    assert len(exchange.orders())==2
                    obs=r['cycle']['observation']
                    if observe_seconds and time.time()-obs['observed_at']>=15:
                        # After actual wake, allow the worker its next query tick;
                        # stale evidence alone never passes the resume check.
                        wait_until(lambda:any(e['kind']=='CLOCK_INTERRUPTION_BOOKS_INVALIDATED' for e in report()['events']),timeout=10)
                        continue
                    assert obs['positions_match'] and time.time()-obs['observed_at']<15
                    if heartbeat:heartbeat(dict(status='WAITING_FOR_REAL_WINDOWS_EVENT' if observe_seconds else 'CONTINUOUS_WORKER_HOLD',held_sec=held,session=sid))
                    time.sleep(min(5,max(.05,duration-held)))
                held=time.monotonic()-began
                if observe_seconds and not windows:return dict(passed=False,status='INCONCLUSIVE_NO_REAL_POWER_EVENT',real_windows_sleep_verified=False)
            if fault=='crash':
                wait_until(lambda:children[0].poll() is not None)
                assert children[0].returncode==79
                assert len(exchange.orders())==2
                resumed=client.post('/api/live/'+sid+'/resume',json={});assert resumed.status_code==200
                assert len(children)==2
            elif fault=='unknown':
                wait_until(lambda:report()['cycle'] and report()['cycle'].get('entry_disabled'))
                assert len(exchange.orders())==2
            elif fault=='stale':
                exchange.set('phase','stale')
                wait_until(lambda:report()['cycle'] and report()['cycle'].get('reason')=='NO_FRESH_QUOTE_FOR_OWNED_POSITION')
                assert len(exchange.orders())==2
            elif fault=='stop':
                assert client.post('/api/live/'+sid+'/stop',json={}).status_code==200
            elif fault=='clock':
                exchange.set('phase','simulate-gap')
                wait_until(lambda:any(e['kind']=='CLOCK_INTERRUPTION_BOOKS_INVALIDATED' for e in report()['events']))
                assert report()['cycle']['entry_disabled']
            exchange.set('phase','close')
            final=wait_until(lambda:(r if (r:=report())['state']=='DONE' else None))
            wait_until(lambda:all(c.poll() is not None for c in children))
            assert all(c.returncode in (0,79,80) for c in children)
            orders=exchange.orders()
            expected_count=0 if fault=='crash_before_submit' else 2
            assert len([o for o in orders if not o['reduce_only']])==expected_count
            assert len(orders)==expected_count*2 and all(Decimal(exchange.get(v))==0 for v in ('entropy','lighter'))
            assert final['cycle']['entry_used'] and final['settlement_verified'] is False
            if fault=='read_retry':
                assert final['cycle']['read_failures']==4
                assert sum(e['kind']=='READ_RETRY_NO_ORDER' for e in final['events'])==4
                assert any(e['kind']=='READ_RECOVERED_FRESH_EVIDENCE' for e in final['events'])
            assert int(exchange.get('network_attempts'))==0
            expected=direction=='BUY_ENTROPY'
            if orders:assert bool(next(o for o in orders if o['venue']=='entropy' and not o['reduce_only'])['buy'])==expected
            assert client.post('/api/live/start',json=body).json()['id']==sid
            assert len(children)==(2 if fault in ('crash','crash_before_submit') else 1)
        return dict(direction=direction,fault=fault,passed=True,session=sid,supervision=rules.get('supervision','STANDARD'),unlimited=unlimited,auto_restart=auto_restart,
            child_processes=len(children),opening_submissions=expected_count,reduction_submissions=expected_count,
            positions_flat=True,network_attempts=0,continuous_hold_sec=held,
            worker_lifetime_sec=final['cycle']['ended']-final['cycle']['started'],
            windows=windows,retained_ledgers=retained_hashes(directory))
    finally:
        # Only the disposable Popen children created above, never port/PID scans.
        for child in children:
            if child.poll() is None:child.kill()
            child.wait(timeout=10)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path)
    p.add_argument('--seconds',type=float,default=SOAK_MIN_SECONDS)
    p.add_argument('--cycle-sec',type=float,default=10)
    p.add_argument('--observe-windows',action='store_true')
    p.add_argument('--faults-only',action='store_true',help='complete the fault matrix without an additional timed hold; never claims soak or sleep proof')
    p.add_argument('--child',type=Path,help=argparse.SUPPRESS)
    p.add_argument('--exchange',type=Path,help=argparse.SUPPRESS)
    p.add_argument('--resume-child',action='store_true',help=argparse.SUPPRESS)
    args=p.parse_args()
    if args.faults_only:
        if args.observe_windows or args.child:p.error('--faults-only cannot observe Windows or run a child')
        args.seconds=1
    if args.child:
        state=args.child.resolve()
        policy=json.loads((state/'policy.json').read_text())
        result=asyncio.run(worker(state,args.exchange.resolve(),policy,args.resume_child))
        print(json.dumps(result));return 0
    if not args.output or not 0<args.seconds<=90000 or args.cycle_sec<0:p.error('fresh --output, seconds in (0,90000], nonnegative --cycle-sec required')
    output=args.output.resolve();output.relative_to((ROOT/'.web/prelive-validation').resolve())
    if output.suffix!='.json':p.error('validation report must be a fresh .json file')
    state=output.with_suffix('.state');state.mkdir(parents=True,exist_ok=False)
    if output.exists():raise ValueError('evidence already exists; never overwrite a previous run')
    started=time.monotonic();wall=time.time();digest=candidate_digest(ROOT)
    fixture_hash=hashlib.sha256((ROOT/'tools/auto_worker_fixture.py').read_bytes()+(ROOT/'tools/validate_auto_service.py').read_bytes()).hexdigest()
    metadata=dict(mode='ISOLATED_AUTO_WORKER_SYNTHETIC_EXCHANGE',pid=os.getpid(),candidate_sha256=digest,
        fixture_sha256=fixture_hash,commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
        requested_sec=args.seconds,minimum_soak_seconds=SOAK_MIN_SECONDS,started_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(wall)),state_dir=str(state),
        validation_kind='FAULT_MATRIX' if args.faults_only else 'TIMED_VALIDATION',
        real_orders_sent=0,accounts_loaded=False,collector_touched=False,external_network_allowed=False,
        synthetic_accounts_loaded=True,real_accounts_loaded=False,
        real_windows_sleep_verified=False,automatic_live_enabled=False,gate_scope='synthetic gates only; not production readiness')
    results=[]
    def write(**fields):
        output.parent.mkdir(parents=True,exist_ok=True)
        payload=dict(metadata,qualifies_as_minimum_soak=False,qualifies_as_1h_soak=False,scenarios=results,elapsed_sec=time.monotonic()-started)
        payload.update(fields)
        temp=output.with_suffix('.tmp');temp.write_text(json.dumps(payload,indent=2),encoding='utf-8');temp.replace(output)
    write(running=True,passed=False,qualifies_as_24h_soak=False)
    error=None
    faults=('none','lost_ack','partial','crash','crash_before_submit','unknown','stale','stop','clock','read_retry')
    matrix=[(d,f,False,False,False) for f in faults for d in ('SELL_ENTROPY','BUY_ENTROPY')]+[('SELL_ENTROPY',f,True,u,False) for u in (False,True) for f in faults]+[('SELL_ENTROPY',f,True,True,True) for f in faults]
    continuous=None
    try:
        index=0
        while not args.observe_windows and (index<len(matrix) or (args.seconds<SOAK_MIN_SECONDS and time.monotonic()-started<args.seconds)):
            if candidate_digest(ROOT)!=digest:raise AssertionError('source changed during validation')
            d,f,attended,unlimited,auto_restart=matrix[index%len(matrix)]
            results.append(scenario(state/f'case-{index:05d}',d,f,attended=attended,unlimited=unlimited,auto_restart=auto_restart));index+=1
            write(running=True,passed=False,qualifies_as_24h_soak=False)
            if index>=len(matrix):time.sleep(max(0,min(args.cycle_sec,args.seconds-(time.monotonic()-started))))
        if args.observe_windows or args.seconds>=SOAK_MIN_SECONDS:
            def heartbeat(item):
                if candidate_digest(ROOT)!=digest:raise AssertionError('source changed during observation')
                if hashlib.sha256((ROOT/'tools/auto_worker_fixture.py').read_bytes()+(ROOT/'tools/validate_auto_service.py').read_bytes()).hexdigest()!=fixture_hash:raise AssertionError('validation harness changed')
                write(running=True,passed=False,qualifies_as_24h_soak=False,continuous_worker=item)
            continuous=scenario(state/f'case-{index:05d}','SELL_ENTROPY','none',
                hold_seconds=args.seconds if not args.observe_windows else 0,
                observe_seconds=args.seconds if args.observe_windows else 0,heartbeat=heartbeat)
            results.append(continuous)
            if not continuous['passed']:raise AssertionError(continuous['status'])
        for index,result in enumerate(results):
            for relative,expected in result['retained_ledgers'].items():
                assert hashlib.sha256((state/f'case-{index:05d}'/relative).read_bytes()).hexdigest()==expected
    except Exception as exc:error=dict(category=type(exc).__name__,message=str(exc),failed_case=len(results))
    elapsed=time.monotonic()-started
    write(running=False,passed=error is None,failure=error,
        qualifies_as_minimum_soak=error is None and not args.observe_windows and args.seconds>=SOAK_MIN_SECONDS and elapsed>=SOAK_MIN_SECONDS and bool(continuous and continuous['worker_lifetime_sec']>=SOAK_MIN_SECONDS and continuous['continuous_hold_sec']>=SOAK_MIN_SECONDS),
        qualifies_as_1h_soak=error is None and not args.observe_windows and args.seconds>=3600 and elapsed>=3600 and bool(continuous and continuous['worker_lifetime_sec']>=3600 and continuous['continuous_hold_sec']>=3600),
        qualifies_as_24h_soak=error is None and not args.observe_windows and args.seconds>=86400 and elapsed>=86400 and bool(continuous and continuous['worker_lifetime_sec']>=86400),
        observed_real_windows_resume=bool(continuous and continuous.get('windows') and continuous['windows']['real_windows_sleep_verified']),
        real_windows_sleep_verified=bool(continuous and continuous.get('windows') and continuous['windows']['real_windows_sleep_verified']),
        completed_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
    print(json.dumps(dict(output=str(output),passed=error is None,completed_scenarios=len(results),failure=error)))
    return 0 if error is None else 1


if __name__=='__main__':raise SystemExit(main())
