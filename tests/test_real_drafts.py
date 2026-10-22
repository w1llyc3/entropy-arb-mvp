from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from entropy_arb.workbench import SessionConflict
from web.workbench import create_app
from test_live_sessions import manager
from test_real_parameters import rules


def test_draft_persists_without_readiness_or_worker_access(tmp_path):
    service,launched=manager(tmp_path,ready=False)
    service.gate=lambda:pytest.fail('saving must not evaluate deployment or credentials')
    saved=service.save_draft('save-one',rules(entry_bps=8,max_loss_usd=.15),0)
    assert saved['version']==1 and not launched
    service.close()
    service,launched=manager(tmp_path,ready=False)
    try:
        assert service.draft()==saved
        assert service.snapshot()['sessions']==[] and not launched
    finally:service.close()


def test_concurrent_replayed_save_commits_one_version(tmp_path):
    service,launched=manager(tmp_path,ready=False)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(lambda _:service.save_draft('same-save',rules(),0),range(20)))
        assert all(r==results[0] for r in results)
        assert service.draft()['version']==1 and not launched
        with pytest.raises(SessionConflict):service.save_draft('same-save',rules(entry_bps=8),0)
        with pytest.raises(SessionConflict):service.save_draft('stale-save',rules(entry_bps=8),0)
        assert service.draft()['version']==1
    finally:service.close()


def test_start_checks_saved_version_and_freezes_running_draft(tmp_path):
    service,launched=manager(tmp_path)
    try:
        service.save_draft('first-save',rules(),0)
        service.save_draft('second-save',rules(entry_bps=8),1)
        with pytest.raises(SessionConflict):service.start('old-start',rules=rules(),draft_version=1)
        result=service.start('new-start',rules=rules(entry_bps=8),draft_version=2)
        assert result['policy']['entry_net_bps']=='8' and len(launched)==1
        with pytest.raises(SessionConflict):service.save_draft('third-save',rules(entry_bps=9),2)
        assert service.draft()['version']==2
    finally:service.close()


def test_api_can_save_with_closed_gate_and_get_same_draft_after_reload(tmp_path):
    launched=[]
    def factory(path,env):
        service,children=manager(path,ready=False);launched.append(children);return service
    options=dict(state_dir=tmp_path/'ui',data_root=tmp_path,live_factory=factory)
    with TestClient(create_app(**options)) as client:
        payload=dict(key='save-real',rules=rules(entry_bps=8),version=0)
        response=client.post('/api/live/draft',json=payload)
        assert response.status_code==200
        assert client.post('/api/live/draft',json=payload).json()==response.json()
        assert client.get('/api/live').json()['draft']==response.json()
        assert client.post('/api/live/start',json=dict(key='start-real',rules=payload['rules'],draft_version=1)).status_code==409
        assert not launched[0]
    with TestClient(create_app(**options)) as client:
        data=client.get('/api/live').json()
        assert data['draft']['policy']['entry_net_bps']=='8' and data['sessions']==[]
        assert not launched[1]
