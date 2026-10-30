from datetime import datetime,timezone
import hashlib
import json
import time
from pathlib import Path
import pytest

from entropy_arb.release_gate import evaluate,require_manual_entry_evidence
from entropy_arb.storage import RecoveryRequired


def artifacts(tmp_path,monkeypatch):
    monkeypatch.setattr('entropy_arb.release_gate.candidate_digest',lambda root:'current-source')
    root=tmp_path;directory=root/'.web';directory.mkdir()
    state=directory/'soak.state';state.mkdir();db=state/'sessions.sqlite';db.write_bytes(b'retained synthetic test ledger')
    now=time.time()
    iso=lambda t:datetime.fromtimestamp(t,timezone.utc).isoformat()
    soak=dict(candidate_sha256='current-source',running=False,passed=True,qualifies_as_minimum_soak=True,qualifies_as_1h_soak=True,qualifies_as_24h_soak=False,
              elapsed_sec=3600,requested_sec=3600,cycles=100,restarts=1,lost_ack_checks=1,
              real_orders_sent=0,accounts_loaded=False,started_utc=iso(now-3610),completed_utc=iso(now-10),
              state_dir=str(state),ledger_sha256=hashlib.sha256(db.read_bytes()).hexdigest())
    resume=dict(candidate_sha256='current-source',running=False,passed=True,real_windows_sleep_verified=True,
                clock_recovery_observed=True,books_invalidated=True,fake_orders=0,suspend_requested=False,
                real_orders_sent=0,accounts_loaded=False,power_events=[
                    dict(provider='Microsoft-Windows-Kernel-Power',id=42,utc=iso(now-30)),
                    dict(provider='Microsoft-Windows-Kernel-Power',id=107,utc=iso(now-10))])
    readonly=dict(candidate_sha256='current-source',observed_at=now,
                  sdk=dict(passed=True,platform='Windows',native_signer_loaded=True),
                  preflight=dict(flat=True,fee_policy=dict(allowed=True)),history=dict(
                      sampled_cumulative_fills_verified=True,history_stable_across_reads=True,
                      inactive_cursor_exhausted_twice=True,exposed_active_order_coverage_verified=True,active_orders=0))
    paths={}
    for name,row in dict(soak=soak,resume=resume,readonly=readonly).items():
        p=directory/(name+'.json');p.write_text(json.dumps(row));paths[name]=str(p)
    return root,paths,now


def test_valid_synthetic_evidence_only_qualifies_manual_entry(tmp_path,monkeypatch):
    root,paths,now=artifacts(tmp_path,monkeypatch)
    result=evaluate(root,paths,now=now)
    assert result['manual_entry_evidence_ready']
    assert not result['automatic_live_enabled'] and not result['fees_verified'] and not result['settlement_verified']
    assert result['minimum_soak_seconds']==3600


@pytest.mark.parametrize('field',['elapsed_sec','requested_sec','wall_clock'])
def test_3599_seconds_never_passes_one_hour_boundary(tmp_path,monkeypatch,field):
    root,paths,now=artifacts(tmp_path,monkeypatch)
    path=paths['soak'];row=json.loads(open(path).read())
    if field=='wall_clock':row['started_utc']=datetime.fromtimestamp(now-3609,timezone.utc).isoformat()
    else:row[field]=3599
    with open(path,'w') as out:json.dump(row,out)
    assert not evaluate(root,paths,now=now)['manual_entry_evidence_ready']


def auto_artifacts(tmp_path,monkeypatch):
    root,paths,now=artifacts(tmp_path,monkeypatch)
    tools=root/'tools';tools.mkdir();(tools/'auto_worker_fixture.py').write_bytes(b'fixture');(tools/'validate_auto_service.py').write_bytes(b'driver')
    soak=json.loads(open(paths['soak']).read());cases=[]
    for d in ('BUY_ENTROPY','SELL_ENTROPY'):
        for f in ('none','lost_ack','partial','crash','crash_before_submit','unknown','stale','stop','clock','read_retry'):
            cases.append(dict(direction=d,fault=f,passed=True,positions_flat=True,network_attempts=0))
    for f in ('none','lost_ack','partial','crash','crash_before_submit','unknown','stale','stop','clock','read_retry'):
        cases.append(dict(direction='SELL_ENTROPY',fault=f,passed=True,positions_flat=True,network_attempts=0,supervision='ATTENDED_AWAKE'))
    cases.append(dict(direction='SELL_ENTROPY',fault='none',passed=True,positions_flat=True,network_attempts=0,continuous_hold_sec=3600,worker_lifetime_sec=3601))
    for i,case in enumerate(cases):
        folder=Path(soak['state_dir'])/f'case-{i:05d}';folder.mkdir()
        hashes={}
        for name in ('exchange.sqlite','cycle.sqlite','ledger.sqlite','control.sqlite'):
            path=folder/name;path.write_bytes(b'synthetic retained bytes');hashes[name]=hashlib.sha256(path.read_bytes()).hexdigest()
        case['retained_ledgers']=hashes
    soak.update(mode='ISOLATED_AUTO_WORKER_SYNTHETIC_EXCHANGE',scenarios=cases,external_network_allowed=False,fixture_sha256=hashlib.sha256(b'fixturedriver').hexdigest())
    with open(paths['soak'],'w') as out:json.dump(soak,out)
    return root,paths,now


def test_new_auto_worker_one_hour_evidence_is_recognized(tmp_path,monkeypatch):
    root,paths,now=auto_artifacts(tmp_path,monkeypatch)
    assert evaluate(root,paths,now=now)['manual_entry_evidence_ready']


@pytest.mark.parametrize('fault',['short-hold','missing-scenario','tampered-ledger','wrong-harness'])
def test_auto_evidence_still_needs_complete_fault_matrix_and_retained_ledgers(tmp_path,monkeypatch,fault):
    root,paths,now=auto_artifacts(tmp_path,monkeypatch)
    row=json.loads(open(paths['soak']).read())
    if fault=='short-hold':row['scenarios'][-1]['continuous_hold_sec']=3599
    if fault=='missing-scenario':row['scenarios'].pop(0)
    if fault=='tampered-ledger':(Path(row['state_dir'])/'case-00000/ledger.sqlite').write_bytes(b'changed')
    if fault=='wrong-harness':row['fixture_sha256']='wrong'
    with open(paths['soak'],'w') as out:json.dump(row,out)
    assert not evaluate(root,paths,now=now)['manual_entry_evidence_ready']


@pytest.mark.parametrize('fault',['short-soak','running','old-source','stale-read','no-power-events','wrong-ledger'])
def test_incomplete_stale_or_unrelated_evidence_cannot_open_gate(tmp_path,monkeypatch,fault):
    root,paths,now=artifacts(tmp_path,monkeypatch)
    kind='resume' if fault=='no-power-events' else 'readonly' if fault=='stale-read' else 'soak'
    path=paths[kind];row=json.loads(open(path).read())
    if fault=='short-soak':row['elapsed_sec']=1
    if fault=='running':row['running']=True
    if fault=='old-source':row['candidate_sha256']='previous-code'
    if fault=='stale-read':row['observed_at']=now-61
    if fault=='no-power-events':row['power_events']=[]
    if fault=='wrong-ledger':row['ledger_sha256']='wrong'
    with open(path,'w') as out:json.dump(row,out)
    assert not evaluate(root,paths,now=now)['manual_entry_evidence_ready']


def test_ready_flag_alone_cannot_bypass_artifact_recheck(tmp_path,monkeypatch):
    root,paths,now=artifacts(tmp_path,monkeypatch)
    out=root/'.web/prelive-validation';out.mkdir()
    (out/'release.json').write_text(json.dumps(dict(manual_entry_evidence_ready=True,artifacts={})))
    with pytest.raises(RecoveryRequired):require_manual_entry_evidence(root,accounts=dict(entropy='synthetic',lighter='10'))


def test_different_accounts_cannot_reuse_readonly_validation(tmp_path,monkeypatch):
    root,paths,now=artifacts(tmp_path,monkeypatch)
    result=evaluate(root,paths,now=now,accounts=dict(entropy='different',lighter='11'))
    assert not result['manual_entry_evidence_ready'] and not result['checks']['same_account_domain']


def test_windows_checkout_line_endings_do_not_change_functional_candidate(tmp_path,monkeypatch):
    from entropy_arb.release_gate import candidate_digest
    monkeypatch.setattr('entropy_arb.release_gate.FILES',('sample.py',))
    file=tmp_path/'sample.py';file.write_bytes(b'pass\n')
    digest=candidate_digest(tmp_path)
    file.write_bytes(b'pass\r\n')
    assert candidate_digest(tmp_path)==digest
    file.write_bytes(b'raise RuntimeError\r\n')
    assert candidate_digest(tmp_path)!=digest


def test_awake_only_waives_sleep_but_does_not_claim_sleep_verified(tmp_path,monkeypatch):
    root,paths,now=artifacts(tmp_path,monkeypatch)
    paths['resume']=str(root/'absent.json')
    assert not evaluate(root,paths,now=now)['manual_entry_evidence_ready']
    result=evaluate(root,paths,now=now,manual_awake_only=True)
    assert result['manual_entry_evidence_ready'] and not result['real_windows_resume_verified']
    assert result['test_mode']=='MANUAL_AWAKE_ONLY' and not result['automatic_live_enabled']
    assert set(result['waived_checks'])=={'resume_current_source','real_windows_resume','session_soak_min_duration','soak_wall_clock_min_duration'}


def test_attended_scope_cannot_leak_into_standard(tmp_path,monkeypatch):
    from entropy_arb.auto_single_cycle import policy_from_rules
    root,paths,now=auto_artifacts(tmp_path,monkeypatch)
    paths['resume']=str(root/'absent.json')
    p=policy_from_rules({'supervision':'ATTENDED_AWAKE','duration_minutes':60,'duration_explicit':True})
    result=evaluate(root,paths,now=now,attended_policy=p)
    assert result['manual_entry_evidence_ready']
    assert result['test_mode']=='ATTENDED_AWAKE_SINGLE_CYCLE'
    assert not result['real_windows_resume_verified'] and not result['automatic_live_enabled']
    assert not evaluate(root,paths,now=now)['manual_entry_evidence_ready']
    assert not evaluate(root,paths,now=now+61,attended_policy=p)['manual_entry_evidence_ready']
    assert not evaluate(root,paths,now=now,attended_policy=p,accounts={'entropy':'other','lighter':'9'})['manual_entry_evidence_ready']


@pytest.mark.parametrize('scope',['attended','manual'])
@pytest.mark.parametrize('fault',[None,'running','failed','missing-case','bad-ledger','old-source','bad-time','missing-read-retry'])
def test_bounded_fault_validation_without_timed_hold_keeps_required_evidence(tmp_path,monkeypatch,scope,fault):
    from entropy_arb.auto_single_cycle import policy_from_rules
    root,paths,now=auto_artifacts(tmp_path,monkeypatch)
    p=Path(paths['soak']);row=json.loads(p.read_text())
    row['scenarios'].pop()  # No continuous-hold case, only completed fault cases.
    row.update(elapsed_sec=120,requested_sec=1,qualifies_as_minimum_soak=False,qualifies_as_1h_soak=False,
        started_utc=datetime.fromtimestamp(now-130,timezone.utc).isoformat())
    if fault=='running':row['running']=True
    if fault=='failed':row['passed']=False
    if fault=='missing-case':row['scenarios'][0]['passed']=False
    if fault=='bad-ledger':(Path(row['state_dir'])/'case-00000/ledger.sqlite').write_bytes(b'changed')
    if fault=='old-source':row['candidate_sha256']='old'
    if fault=='bad-time':row['completed_utc']=datetime.fromtimestamp(now+1,timezone.utc).isoformat()
    if fault=='missing-read-retry':
        for case in row['scenarios']:
            if case['fault']=='read_retry':case['fault']='none'
    p.write_text(json.dumps(row))
    kwargs={'attended_policy':policy_from_rules({'supervision':'ATTENDED_AWAKE','duration_minutes':60,'duration_explicit':True})} if scope=='attended' else {'manual_awake_only':True}
    result=evaluate(root,paths,now=now,**kwargs)
    assert result['manual_entry_evidence_ready'] is (fault is None)
    assert result['minimum_soak_seconds']==0 and result['validation_policy']=='FAULT_MATRIX'
    assert not result['checks']['session_soak_min_duration'] and not result['automatic_live_enabled']
    assert not evaluate(root,paths,now=now)['manual_entry_evidence_ready']


@pytest.mark.parametrize('change',[{'direction':'BUY_ENTROPY'},{'entry_wait_seconds':3601},
    {'max_loss_usd':'.26'},{'max_entries':2},{'order_usd':'11.01'},{'supervision':True}])
def test_attended_scope_rejects_expansion_before_any_waiver(tmp_path,monkeypatch,change):
    from entropy_arb.auto_single_cycle import policy_from_rules
    root,paths,now=artifacts(tmp_path,monkeypatch)
    p=policy_from_rules({'supervision':'ATTENDED_AWAKE','duration_minutes':60,'duration_explicit':True});p.update(change)
    with pytest.raises(RecoveryRequired):evaluate(root,paths,now=now,attended_policy=p)


@pytest.mark.parametrize('fault',['stale-read','wrong-account','failed-validation','bad-ledger','wrong-source'])
def test_awake_only_keeps_all_other_gates(tmp_path,monkeypatch,fault):
    root,paths,now=artifacts(tmp_path,monkeypatch)
    kwargs={}
    if fault=='stale-read':now+=100
    if fault=='wrong-account':kwargs['accounts']={'entropy':'other','lighter':'9'}
    if fault in ('failed-validation','bad-ledger','wrong-source'):
        p=Path(paths['soak']);row=json.loads(p.read_text())
        if fault=='failed-validation':row['passed']=False
        if fault=='bad-ledger':row['ledger_sha256']='bad'
        if fault=='wrong-source':row['candidate_sha256']='bad'
        p.write_text(json.dumps(row))
    assert not evaluate(root,paths,now=now,manual_awake_only=True,**kwargs)['manual_entry_evidence_ready']

def test_unlimited_attended_requires_its_own_completed_fault_coverage(tmp_path,monkeypatch):
    from entropy_arb.auto_single_cycle import policy_from_rules
    root,paths,now=auto_artifacts(tmp_path,monkeypatch)
    policy=policy_from_rules({'supervision':'ATTENDED_AWAKE','duration_minutes':0})
    assert 'unlimited_fault_coverage' in evaluate(root,paths,now=now,attended_policy=policy)['blockers']
    path=Path(paths['soak']);row=json.loads(path.read_text())
    for case in row['scenarios']:
        if case.get('supervision')=='ATTENDED_AWAKE':case['unlimited']=True
    path.write_text(json.dumps(row))
    assert evaluate(root,paths,now=now,attended_policy=policy)['manual_entry_evidence_ready']
