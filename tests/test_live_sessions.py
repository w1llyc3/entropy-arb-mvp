import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from entropy_arb.auto_single_cycle import CycleJournal,SingleCycle
from entropy_arb.workbench import SessionConflict
from web.live_sessions import LiveSessions
from web.workbench import create_app


def manager(tmp_path,*,ready=True):
    launched=[]
    def launch(args,**kw):
        launched.append((args,kw))
        return SimpleNamespace(poll=lambda:None)
    service=LiveSessions(tmp_path, tmp_path/'synthetic.env',launcher=launch,
        gate=lambda:dict(ready=ready,blockers=[] if ready else ['SYNTHETIC_CLOSED']))
    return service,launched


def test_concurrent_repeated_start_launches_exactly_once(tmp_path):
    service,launched=manager(tmp_path)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            reports=list(pool.map(lambda _:service.start('same-click'),range(20)))
        assert len({r['id'] for r in reports})==1 and len(launched)==1
        args,options=launched[0]
        assert args[1:4]==['-m','entropy_arb.auto_live','run']
        assert '--accept-real-orders' in args and not options.get('shell')
        with pytest.raises(SessionConflict):service.start('second-session')
        assert len(launched)==1
    finally:service.close()


def test_gates_closed_never_launch_and_status_never_authorizes(tmp_path):
    service,launched=manager(tmp_path,ready=False)
    try:
        assert not service.snapshot()['active']
        with pytest.raises(SessionConflict,match='closed'):service.start('one')
        assert not launched and not service.snapshot()['sessions']
    finally:service.close()


def test_start_receipt_survives_launch_failure_and_cannot_reset_budget(tmp_path):
    service,launched=manager(tmp_path)
    def fail(*a,**kw):raise OSError('synthetic start failure')
    service.launcher=fail
    try:
        with pytest.raises(OSError):service.start('same')
        assert service.start('same')['state']=='RECOVERY_REQUIRED'
        with pytest.raises(SessionConflict):service.start('another')
        assert not launched
    finally:service.close()


def test_stop_only_marks_owned_session_no_kill_no_collector(tmp_path):
    service,launched=manager(tmp_path)
    try:
        result=service.start('start');sid=result['id']
        service.stop(sid);service.stop(sid)
        assert (tmp_path/sid/'STOP').exists() and service.report(sid)['worker_running']
        assert len(launched)==1
        with pytest.raises(KeyError):service.stop('../8766')
    finally:service.close()


def test_dashboard_restart_does_not_launch_worker_or_reopen_session(tmp_path):
    service,launched=manager(tmp_path)
    sid=service.start('once')['id']
    journal=CycleJournal(tmp_path/sid/'cycle.sqlite')
    SingleCycle(journal,None,policy=service.report(sid)['policy']).authorize(live_enabled=True);journal.close()
    service.close()
    service,second=manager(tmp_path)
    try:
        assert service.snapshot()['active']['state']=='RECOVERY_REQUIRED'
        assert not second
        result=service.resume(sid)
        assert len(second)==1 and '--resume' in second[0][0]
        service.resume(sid);assert len(second)==1
        with pytest.raises(SessionConflict):service.start('fresh-budget')
    finally:service.close()


def test_default_workbench_cannot_load_credentials_or_spawn(tmp_path,monkeypatch):
    def forbidden(*a,**kw):pytest.fail('credential or process access')
    monkeypatch.setattr('web.live_sessions.read_operator_env',forbidden)
    monkeypatch.setattr('web.live_sessions.subprocess.Popen',forbidden)
    with TestClient(create_app(state_dir=tmp_path/'ui',data_root=tmp_path)) as client:
        status=client.get('/api/live').json()
        assert status['readiness']['blockers']==['LIVE_ENV_NOT_CONFIGURED']
        assert client.post('/api/live/start',json={'key':'one'}).status_code==409
        assert client.post('/api/live/start',json={'key':'one','symbol':'NBIS'}).status_code==400
        assert client.post('/api/live/start',json={'key':'one'},headers={'origin':'https://foreign.test'}).status_code==403
        assert client.get('/').status_code==200


def test_api_wires_real_worker_and_keeps_paper_separate(tmp_path):
    holders=[]
    def factory(path,env):
        service,launched=manager(path);holders.append((service,launched));return service
    with TestClient(create_app(state_dir=tmp_path/'ui',data_root=tmp_path,live_factory=factory)) as client:
        one=client.post('/api/live/start',json={'key':'live'});assert one.status_code==200
        sid=one.json()['id']
        assert client.post('/api/live/start',json={'key':'live'}).json()['id']==sid
        assert len(holders[0][1])==1
        assert client.post('/api/sessions',json={'key':'paper','rules':{}}).status_code==409
        assert client.post(f'/api/live/{sid}/stop',json={}).json()['stop_requested']
        assert client.get(f'/api/live/{sid}/report').json()['settlement_verified'] is False
        assert client.post(f'/api/live/{sid}/stop',json={'qty':'1'}).status_code==400
        assert client.get('/api/status').json()['active'] is None


def test_active_paper_session_blocks_real_start(tmp_path):
    holders=[]
    def factory(path,env):
        service,launched=manager(path);holders.append(launched);return service
    with TestClient(create_app(state_dir=tmp_path/'ui',data_root=tmp_path,live_factory=factory)) as client:
        assert client.post('/api/sessions',json={'key':'paper-create','rules':{}}).status_code==200
        assert client.post('/api/live/start',json={'key':'real'}).status_code==409
        assert not holders[0]


def test_direction_is_frozen_in_receipt_worker_and_idempotence(tmp_path):
    service,launched=manager(tmp_path)
    try:
        report=service.start('buy-once','BUY_ENTROPY')
        assert report['policy']['direction']=='BUY_ENTROPY'
        args=launched[0][0];assert args[args.index('--direction')+1]=='BUY_ENTROPY'
        assert service.start('buy-once','BUY_ENTROPY')['id']==report['id']
        with pytest.raises(SessionConflict,match='different direction'):service.start('buy-once','SELL_ENTROPY')
        assert len(launched)==1
    finally:service.close()


def test_direction_api_rejects_invalid_or_extra_parameters(tmp_path):
    launches=[]
    def factory(path,env):
        service,launched=manager(path);launches.append(launched);return service
    with TestClient(create_app(state_dir=tmp_path/'ui',data_root=tmp_path,live_factory=factory)) as client:
        assert client.post('/api/live/start',json=dict(key='test',direction='OTHER')).status_code==400
        assert client.post('/api/live/start',json=dict(key='test',direction='BUY_ENTROPY',order_usd=100)).status_code==400
        response=client.post('/api/live/start',json=dict(key='test',direction='BUY_ENTROPY'))
        assert response.status_code==200 and response.json()['policy']['direction']=='BUY_ENTROPY'
        assert len(launches[0])==1


def test_stale_read_permits_only_refresh_before_single_launch(tmp_path,monkeypatch):
    service,launched=manager(tmp_path)
    refreshed=[];proof=tmp_path/'fresh.json'
    def readiness(policy=None,readonly_path=None):
        return dict(ready=readonly_path==proof,can_start_preflight=True,blockers=[] if readonly_path==proof else ['fresh_readonly_check'])
    monkeypatch.setattr(service,'readiness',readiness)
    monkeypatch.setattr(service,'_refresh_readonly',lambda:(refreshed.append(1),proof)[1])
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            reports=list(pool.map(lambda _:service.start('same',rules={'supervision':'ATTENDED_AWAKE'}),range(8)))
        assert len(refreshed)==1 and len(launched)==1
        assert len({r['id'] for r in reports})==1
        args=launched[0][0]
        assert args[args.index('--startup-readonly-path')+1]==str(proof)
        assert reports[0]['policy']['supervision']=='ATTENDED_AWAKE'
        with pytest.raises(SessionConflict):service.start('same')
    finally:service.close()


@pytest.mark.parametrize('failure',['network','stale','position','code_changed'])
def test_preflight_failure_never_allocates_session_or_launches(tmp_path,monkeypatch,failure):
    service,launched=manager(tmp_path);reads=[]
    def readiness(policy=None,readonly_path=None):
        return dict(ready=False,can_start_preflight=True,blockers=[failure])
    def refresh():
        reads.append(1)
        if failure=='network':raise SessionConflict('read failed')
        return tmp_path/'proof.json'
    monkeypatch.setattr(service,'readiness',readiness)
    monkeypatch.setattr(service,'_refresh_readonly',refresh)
    try:
        with pytest.raises(SessionConflict):service.start('one')
        assert reads==[1] and not launched
        assert service.db.execute('SELECT count(*) FROM sessions').fetchone()[0]==0
    finally:service.close()


def test_readiness_defers_account_reads_but_not_runtime_evidence(tmp_path,monkeypatch):
    import web.live_sessions as module
    service,launched=manager(tmp_path);service.gate=None;service.python=tmp_path/'python';service.python.touch()
    monkeypatch.setattr(module,'read_operator_env',lambda *a,**k:{'ENTROPY_LIVE_TEST':'YES','ENTROPY_REVIEWED_COMMIT':'head','ENTROPY_HL_ACCOUNT':'synthetic','LIGHTER_ACCOUNT_INDEX':'7'})
    monkeypatch.setattr(module.subprocess,'check_output',lambda args,**kw:'head' if 'rev-parse' in args else '')
    blockers=['fresh_readonly_check','readonly_current_source']
    def evidence(*a,**k):return dict(blockers=list(blockers),checks={},waived_checks=[],test_mode='STANDARD')
    monkeypatch.setattr(module,'entry_evidence',evidence)
    try:
        ready=service.readiness();assert not ready['ready'] and ready['can_start_preflight']
        blockers.append('soak_current_source')
        assert not service.readiness()['can_start_preflight']
        blockers[:]=['real_windows_resume']
        assert not service.readiness()['can_start_preflight']
        assert not launched
    finally:service.close()


def test_legacy_draft_migrates_without_rewriting_frozen_or_stored_policy(tmp_path):
    from entropy_arb.auto_single_cycle import policy_for
    service,launched=manager(tmp_path)
    try:
        legacy=json.dumps(policy_for(),sort_keys=True)
        service.db.execute('INSERT INTO draft VALUES(1,1,?,1)',(legacy,))
        assert service.draft()['policy']['entry_wait_seconds']==0
        assert service.db.execute('SELECT policy FROM draft').fetchone()[0]==legacy
        explicit=service.save_draft('explicit',{'duration_minutes':20,'duration_explicit':True},1)
        assert explicit['policy']['entry_wait_seconds']==1200
        assert service.draft()['policy']['duration_explicit'] is True
        assert not launched
    finally:service.close()
