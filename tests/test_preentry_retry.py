import asyncio
import sqlite3
from types import SimpleNamespace
import pytest
from entropy_arb.auto_live import RealBackend,empty_entry_ledger,EntryPreparationError,command_error_code
from entropy_arb.storage import RecoveryRequired,PrepareNotSent
from entropy_arb.continuity import ClockContinuity


def test_empty_ledger_proof_fails_closed(tmp_path):
    assert not empty_entry_ledger(tmp_path)
    db=sqlite3.connect(tmp_path/'ledger.sqlite')
    for t in ('operations','legs','commands','fills'):db.execute('CREATE TABLE '+t+'(id TEXT)')
    db.commit();assert empty_entry_ledger(tmp_path)
    db.execute("INSERT INTO commands VALUES('claimed')");db.commit()
    assert not empty_entry_ledger(tmp_path);db.close()


@pytest.mark.parametrize('has_intent',[False,True])
def test_prepare_retry_requires_empty_ledger(tmp_path,has_intent):
    db=sqlite3.connect(tmp_path/'ledger.sqlite')
    for t in ('operations','legs','commands','fills'):db.execute('CREATE TABLE '+t+'(id TEXT)')
    if has_intent:db.execute("INSERT INTO operations VALUES('intent')")
    db.commit();db.close()
    b=RealBackend(tmp_path/'unused',tmp_path,None,SimpleNamespace(accounts={}))
    async def fail(view):raise RecoveryRequired('insufficient depth inside approved limit')
    b._prepare_open=fail
    with pytest.raises(EntryPreparationError if has_intent else PrepareNotSent):asyncio.run(b.prepare_open({}))


def test_unknown_error_logs_stage_not_secret(tmp_path):
    b=RealBackend(tmp_path/'unused',tmp_path,None,SimpleNamespace(accounts={}))
    async def fail(view):raise RecoveryRequired('secret credentials must not appear')
    b._prepare_open=fail
    with pytest.raises(EntryPreparationError) as e:asyncio.run(b.prepare_open({}))
    assert command_error_code(e.value)=='PREENTRY_READONLY_COMMAND_ERROR_RecoveryRequired'
    assert 'secret' not in str(e.value)


def test_independent_clock_samples_allow_long_io_but_detect_stall():
    t=[0.];c=ClockContinuity(wall=lambda:t[0],monotonic=lambda:t[0])
    assert c.observe() is None
    for _ in range(30):
        t[0]+=1;assert c.observe() is None
    t[0]+=20;assert c.observe()=='scheduler gap or resume'
    t[0]-=5;assert c.observe()=='clock discontinuity'


@pytest.mark.parametrize('status,category,expected',[(None,'ClientPayloadError','READ_NETWORK_UNAVAILABLE'),(429,'HTTP','READ_RATE_LIMITED'),(403,'HTTP','READ_AUTH_DENIED'),(None,'JSONDecodeError','READ_RESPONSE_INVALID'),(None,'secret-token','READ_UNCLASSIFIED')])
def test_read_error_safe_classification(status,category,expected):
    from entropy_arb.live_transport import ExchangeReadError,read_error_code
    assert read_error_code(ExchangeReadError('/private?secret',status,category))==expected


@pytest.mark.parametrize('reason,code',[
    ('account mode changed','UNIFIED_ACCOUNT_MODE_CHANGED'),
    ('dex catalog changed','UNIFIED_DEX_CATALOG_CHANGED'),
    ('collateral token changed','UNIFIED_COLLATERAL_TOKEN_CHANGED'),
])
def test_funding_identity_change_never_becomes_safe_preentry_retry(tmp_path,reason,code):
    b=RealBackend(tmp_path/'unused',tmp_path,None,SimpleNamespace(accounts={}))
    async def fail(view):
        try:raise ValueError(reason)
        except ValueError:raise RecoveryRequired('unified collateral coverage incomplete; no guessed funds') from None
    b._prepare_open=fail
    with pytest.raises(EntryPreparationError) as e:asyncio.run(b.prepare_open({}))
    assert command_error_code(e.value)=='PREENTRY_READONLY_'+code
