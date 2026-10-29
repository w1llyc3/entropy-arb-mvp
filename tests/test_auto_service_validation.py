import asyncio
import json
from decimal import Decimal

import pytest

from tools.auto_worker_fixture import Exchange,worker
from tools.validate_auto_service import scenario


def test_synthetic_exchange_survives_reopen_and_refuses_duplicate_submission(tmp_path):
    path=tmp_path/'exchange.sqlite';e=Exchange(path,'SELL_ENTROPY')
    e.place('entropy','synthetic-id','.1','100',False,False)
    reopened=Exchange(path)
    assert Decimal(reopened.get('entropy'))==Decimal('-.1')
    with pytest.raises(AssertionError,match='duplicate'):reopened.place('entropy','synthetic-id','.1','100',False,False)
    with pytest.raises(AssertionError,match='exceeds'):reopened.place('entropy','too-large','.2','100',True,True)
    assert len(reopened.orders())==1


def test_fixture_refuses_unmarked_state_before_any_env_or_network(tmp_path):
    with pytest.raises(FileNotFoundError):asyncio.run(worker(tmp_path,tmp_path/'exchange.sqlite',{}))
    assert not (tmp_path/'exchange.sqlite').exists()
    (tmp_path/'validation-only.json').write_text(json.dumps(dict(mode='WRONG')))
    with pytest.raises(AssertionError,match='marker'):asyncio.run(worker(tmp_path,tmp_path/'exchange.sqlite',{}))


def test_real_child_holds_inventory_and_reduces_with_retained_ledgers(tmp_path):
    heartbeats=[]
    result=scenario(tmp_path/'hold','BUY_ENTROPY','none',hold_seconds=1,heartbeat=heartbeats.append)
    assert result['passed'] and result['positions_flat'] and result['network_attempts']==0
    assert result['worker_lifetime_sec']>=1 and result['continuous_hold_sec']>=1 and heartbeats
    assert len(result['retained_ledgers'])>=4


def test_no_real_sleep_is_inconclusive_never_passed(tmp_path):
    result=scenario(tmp_path/'observe','SELL_ENTROPY','none',observe_seconds=1)
    assert result['passed'] is False and result['real_windows_sleep_verified'] is False
    assert result['status']=='INCONCLUSIVE_NO_REAL_POWER_EVENT'


def test_attended_scope_runs_actual_child_with_owned_exit(tmp_path):
    result=scenario(tmp_path/'attended','SELL_ENTROPY','lost_ack',attended=True)
    assert result['passed'] and result['positions_flat']
    assert result['supervision']=='ATTENDED_AWAKE' and result['opening_submissions']==2
    assert result['network_attempts']==0


def test_attended_child_recovers_four_failed_reads_then_completes_one_pair(tmp_path):
    result=scenario(tmp_path/'slow-read','SELL_ENTROPY','read_retry',attended=True)
    assert result['passed'] and result['positions_flat']
    assert result['opening_submissions']==2 and result['reduction_submissions']==2
    assert result['network_attempts']==0
