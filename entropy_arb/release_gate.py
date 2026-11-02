"""Evidence gate for the *first manual SNDK entry*, never an automatic live gate.

Read-only, no env/keys/network. Re-evaluate source, artifacts and freshness;
never trust a standalone ready=true checkbox. Reductions/cancels retain their
independent identity/position/ack checks and are not trapped behind soak age.
"""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import time

SOAK_MIN_SECONDS=3600

FILES=('entropy_arb/auto_live.py','entropy_arb/auto_single_cycle.py',
       'entropy_arb/release_gate.py','entropy_arb/live_adapter.py','entropy_arb/live_check.py',
       'entropy_arb/live_execution.py','entropy_arb/live_transport.py','entropy_arb/storage.py',
       'entropy_arb/execution.py','entropy_arb/history_audit.py','entropy_arb/ownership.py',
       'entropy_arb/workbench.py','entropy_arb/paper_session.py','entropy_arb/session_reconciliation.py',
       'entropy_arb/session_books.py','entropy_arb/book.py','entropy_arb/feeds.py',
       'entropy_arb/continuity.py','web/workbench.py','web/live_sessions.py','web/live_runs.py',
       'web/workbench.js','web/workbench.html','requirements-live.txt',
       'entropy_arb/account_state.py','entropy_arb/execution_contract.py','entropy_arb/inventory_view.py',
       'requirements.txt','requirements-web.txt','tools/check_live_sdk.py','tools/build_prelive_report.py',
       'tools/soak_session.py','tools/observe_session_resume.py','tools/prelive_readonly.py',
       'tools/auto_worker_fixture.py','tools/validate_auto_service.py')


def candidate_digest(root):
    root=Path(root)
    return hashlib.sha256(b''.join(p.encode()+b'\0'+(root/p).read_bytes().replace(b'\r\n',b'\n') for p in FILES)).hexdigest()


def account_digest(accounts):
    return hashlib.sha256(json.dumps(accounts,sort_keys=True).encode()).hexdigest()


def read_artifact(root,path,suffix='.json'):
    path=Path(path).resolve();path.relative_to((Path(root)/'.web').resolve())
    if path.suffix!=suffix:raise ValueError('unexpected evidence artifact type')
    return path


def power_pair(events):
    parse=lambda r:datetime.fromisoformat(r['utc'].replace('Z','+00:00')).timestamp()
    sleeps=[r for r in events if r.get('provider')=='Microsoft-Windows-Kernel-Power' and r.get('id')==42]
    wakes=[r for r in events if (r.get('provider')=='Microsoft-Windows-Kernel-Power' and r.get('id')==107) or
           (r.get('provider')=='Microsoft-Windows-Power-Troubleshooter' and r.get('id')==1)]
    return any(parse(w)-parse(s)>=15 for s in sleeps for w in wakes)


def evaluate(root,paths,*,now=None,accounts=None,manual_awake_only=False,attended_policy=None):
    attended=False
    if attended_policy is not None:
        from .auto_single_cycle import attended_policy as validate_attended
        attended=validate_attended(attended_policy)
    now=time.time() if now is None else now
    digest=candidate_digest(root);checks={};data={}
    for kind in ('soak','resume','readonly'):
        try:
            row=json.loads(read_artifact(root,paths[kind]).read_text(encoding='utf-8-sig'))
            same=row.get('candidate_sha256')==digest
            checks[kind+'_current_source']=same
            data[kind]=row
        except Exception:
            checks[kind+'_current_source']=False
            data[kind]={}
    soak=data['soak'];resume=data['resume'];reads=data['readonly']
    auto_soak=soak.get('mode')=='ISOLATED_AUTO_WORKER_SYNTHETIC_EXCHANGE'
    qualified=any(soak.get(k) is True for k in ('qualifies_as_minimum_soak','qualifies_as_1h_soak','qualifies_as_24h_soak'))
    fault_coverage=soak.get('cycles',0)>=100 and soak.get('restarts',0)>0 and soak.get('lost_ack_checks',0)>0
    if auto_soak:
        cases=soak.get('scenarios',[])
        if not isinstance(cases,list) or not all(isinstance(s,dict) for s in cases):cases=[]
        expected={(d,f) for d in ('BUY_ENTROPY','SELL_ENTROPY') for f in ('none','lost_ack','partial','crash','crash_before_submit','unknown','stale','stop','clock','read_retry')}
        covered={(s.get('direction'),s.get('fault')) for s in cases if s.get('passed') is True and s.get('positions_flat') is True and s.get('network_attempts')==0}
        fault_coverage=bool(expected<=covered and cases and all(s.get('passed') is True for s in cases)
            and soak.get('external_network_allowed') is False)
    checks['runtime_fault_validation']=bool(soak.get('passed') is True and soak.get('running') is False and fault_coverage
        and soak.get('real_orders_sent')==0 and soak.get('accounts_loaded') is False)
    continuous=not auto_soak or bool(cases and cases[-1].get('worker_lifetime_sec',0)>=SOAK_MIN_SECONDS
        and cases[-1].get('continuous_hold_sec',0)>=SOAK_MIN_SECONDS)
    checks['session_soak_min_duration']=bool(checks['runtime_fault_validation'] and continuous
        and qualified and soak.get('elapsed_sec',0)>=SOAK_MIN_SECONDS and soak.get('requested_sec',0)>=SOAK_MIN_SECONDS)
    if attended:
        expected_faults={'none','lost_ack','partial','crash','crash_before_submit','unknown','stale','stop','clock','read_retry'}
        checked_faults={s.get('fault') for s in soak.get('scenarios',[]) if isinstance(s,dict)
            and s.get('supervision')=='ATTENDED_AWAKE' and s.get('direction')=='SELL_ENTROPY'
            and s.get('passed') is True and s.get('positions_flat') is True and s.get('network_attempts')==0}
        checks['attended_fault_coverage']=bool(auto_soak and expected_faults<=checked_faults)
        if attended_policy['entry_wait_seconds']==0:
            unlimited_faults={s.get('fault') for s in soak.get('scenarios',[]) if isinstance(s,dict)
                and s.get('supervision')=='ATTENDED_AWAKE' and s.get('direction')=='SELL_ENTROPY'
                and s.get('unlimited') is True and s.get('passed') is True
                and s.get('positions_flat') is True and s.get('network_attempts')==0}
            checks['unlimited_fault_coverage']=bool(auto_soak and expected_faults<=unlimited_faults)
        if attended_policy.get('auto_restart'):
            restart_faults={s.get('fault') for s in soak.get('scenarios',[]) if isinstance(s,dict)
                and s.get('supervision')=='ATTENDED_AWAKE' and s.get('direction')=='SELL_ENTROPY'
                and s.get('auto_restart') is True and s.get('passed') is True
                and s.get('positions_flat') is True and s.get('network_attempts')==0}
            checks['restart_fault_coverage']=bool(auto_soak and expected_faults<=restart_faults)
    checks['validation_timestamps']=False
    try:
        began=datetime.fromisoformat(soak['started_utc'].replace('Z','+00:00')).timestamp()
        ended=datetime.fromisoformat(soak['completed_utc'].replace('Z','+00:00')).timestamp()
        checks['validation_timestamps']=began<=ended<=now
        checks['soak_wall_clock_min_duration']=SOAK_MIN_SECONDS<=ended-began and began<=ended<=now
        if auto_soak:
            checks['soak_retained_ledger']=bool(soak['scenarios'])
            for i,case in enumerate(soak['scenarios']):
                hashes=case['retained_ledgers']
                if len(hashes)<4:raise ValueError('missing process/exchange ledgers')
                for relative,expected_hash in hashes.items():
                    case_dir=Path(soak['state_dir'])/f'case-{i:05d}'
                    db=read_artifact(root,case_dir/relative,'.sqlite')
                    db.relative_to(case_dir.resolve())
                    checks['soak_retained_ledger'] &= hashlib.sha256(db.read_bytes()).hexdigest()==expected_hash
            fixture=hashlib.sha256((Path(root)/'tools/auto_worker_fixture.py').read_bytes()+(Path(root)/'tools/validate_auto_service.py').read_bytes()).hexdigest()
            checks['soak_retained_ledger'] &= fixture==soak.get('fixture_sha256')
        else:
            db=read_artifact(root,Path(soak['state_dir'])/'sessions.sqlite','.sqlite')
            checks['soak_retained_ledger']=hashlib.sha256(db.read_bytes()).hexdigest()==soak['ledger_sha256']
    except Exception:
        checks['soak_wall_clock_min_duration']=False;checks['soak_retained_ledger']=False
    try:
        checks['real_windows_resume']=bool(resume.get('passed') is True and resume.get('running') is False
            and resume.get('real_windows_sleep_verified') is True and resume.get('clock_recovery_observed') is True
            and resume.get('books_invalidated') is True and resume.get('fake_orders')==0
            and resume.get('suspend_requested') is False and resume.get('real_orders_sent')==0
            and resume.get('accounts_loaded') is False and power_pair(resume.get('power_events',[])))
    except Exception:checks['real_windows_resume']=False
    checks['fresh_readonly_check']=0<=now-reads.get('observed_at',0)<=60
    if accounts is not None:checks['same_account_domain']=reads.get('account_domain')==account_digest(accounts)
    preflight=reads.get('preflight',{});history=reads.get('history',{});sdk=reads.get('sdk',{})
    checks['native_sdk']=sdk.get('passed') is True and sdk.get('platform')=='Windows' and sdk.get('native_signer_loaded') is True
    checks['flat_accounts_and_zero_fee_policy']=preflight.get('flat') is True and preflight.get('fee_policy',{}).get('allowed') is True
    checks['historical_execution_contract']=bool(history.get('sampled_cumulative_fills_verified') is True
        and history.get('history_stable_across_reads') is True and history.get('inactive_cursor_exhausted_twice') is True
        and history.get('exposed_active_order_coverage_verified') is True and history.get('active_orders')==0)
    # Explicit, frozen attended single-cycle policy is a separate scoped waiver.
    # Standard/unattended callers retain the physical recovery requirement.
    waived=['resume_current_source','real_windows_resume'] if manual_awake_only or attended else []
    # User-authorized bounded, attended testing uses completed fault validation,
    # not an elapsed-time release delay. Keep duration results truthful and keep
    # standard/unattended evidence requirements unchanged.
    if manual_awake_only or attended:
        waived+=['session_soak_min_duration','soak_wall_clock_min_duration']
    blockers=[name for name,passed in checks.items() if not passed and name not in waived]
    return dict(manual_entry_evidence_ready=not blockers,automatic_live_enabled=False,
                minimum_soak_seconds=0 if manual_awake_only or attended else SOAK_MIN_SECONDS,
                validation_policy='FAULT_MATRIX' if manual_awake_only or attended else 'FAULT_MATRIX_AND_SOAK',
                checks=checks,blockers=blockers,candidate_sha256=digest,
                test_mode='ATTENDED_AWAKE_SINGLE_CYCLE' if attended else 'MANUAL_AWAKE_ONLY' if manual_awake_only else 'STANDARD',waived_checks=waived,
                real_windows_resume_verified=checks['real_windows_resume'],
                fees_verified=history.get('sampled_fee_fields_complete') is True,
                settlement_verified=False,scope='one reviewed attended SNDK cycle; no unattended authorization' if attended else 'one reviewed manual SNDK entry only; financial/settlement evidence may remain pending')


def entry_evidence(root,*,accounts,readonly_path=None,manual_awake_only=False,attended_policy=None):
    path=Path(root)/'.web/prelive-validation/release.json'
    envelope=json.loads(path.read_text(encoding='utf-8'))
    paths=dict(envelope['artifacts'])
    if readonly_path is not None:paths['readonly']=str(readonly_path)
    return evaluate(root,paths,accounts=accounts,manual_awake_only=manual_awake_only,attended_policy=attended_policy)


def require_manual_entry_evidence(root,*,accounts,readonly_path=None,manual_awake_only=False,attended_policy=None):
    from .storage import RecoveryRequired
    try:
        result=entry_evidence(root,accounts=accounts,readonly_path=readonly_path,manual_awake_only=manual_awake_only,attended_policy=attended_policy)
    except Exception:
        raise RecoveryRequired('manual entry validation evidence missing or invalid') from None
    if not result['manual_entry_evidence_ready']:
        raise RecoveryRequired('manual entry validation gates closed: '+','.join(result['blockers']))
    return result
