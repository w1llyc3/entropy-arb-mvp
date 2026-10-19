"""Synthetic fixtures only; never write the running workbench DB."""
import copy
import hashlib
import json
import sqlite3
from decimal import Decimal as D

import pytest

from tools.export_candidate_reports import (COMMON, CANDIDATES, canonical, classify,
    cost_buffer, cycles_and_inventory, deduplicate, evaluate, export, lifecycle,
    redact, signal_prices, simple_apr, snapshot_rows)

CID="SNDK_SELL_4_2_V1"


def fixture():
    rules=dict(COMMON,**CANDIDATES[CID],max_loss_usd=5)
    s=dict(id="s",rules=canonical(rules),state="ENDED",version=3,created=0,started=0,ended=864000)
    orders=[];fills=[]
    # Equal base quantities; adverse execution prices already include all slippage.
    for i,(venue,side,reduce,px) in enumerate([("entropy",0,0,"101"),("lighter",1,0,"100"),("entropy",1,1,"100.5"),("lighter",0,1,"100.5")]):
        orders.append(dict(id=str(i),session_id="s",batch="open" if i<2 else "close",venue=venue,symbol="SNDK",side=side,qty="1",limit_px=px,reduce_only=reduce,state="FILLED",truth_state="FILLED",created=100+i,edge_bps="10"))
        fills.append(dict(order_id=str(i),session_id="s",venue=venue,qty="1",price=px,fee="0.01",observed=100+i,confirmed=1))
    events=[dict(seq=1,session_id="s",kind="OBSERVATION_START",observed=0,payload="{}"),dict(seq=2,session_id="s",kind="OBSERVATION_END",observed=864000,payload="{}")]
    return dict(sessions=[s],events=events,paper_orders=orders,paper_fills=fills,paper_signals=[])


def calc(data):
    s=dict(data["sessions"][0]);s["rules"]=json.loads(s["rules"])
    return cycles_and_inventory(s,data["paper_orders"],data["paper_fills"],CID)


def fixture_database(path, data=None):
    """Self-contained synthetic v2 ledger; no runtime imports or migrations."""
    path.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path)
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
      CREATE TABLE sessions(id TEXT PRIMARY KEY,rules TEXT,state TEXT,version INTEGER,created REAL,started REAL,ended REAL);
      CREATE TABLE events(seq INTEGER PRIMARY KEY,session_id TEXT,kind TEXT,observed REAL,payload TEXT);
      CREATE TABLE paper_orders(id TEXT PRIMARY KEY,session_id TEXT,batch TEXT,venue TEXT,symbol TEXT,side INTEGER,qty TEXT,limit_px TEXT,reduce_only INTEGER,state TEXT,truth_state TEXT,created REAL,edge_bps TEXT);
      CREATE TABLE paper_fills(order_id TEXT PRIMARY KEY,session_id TEXT,venue TEXT,qty TEXT,price TEXT,fee TEXT,observed REAL,confirmed INTEGER);
      CREATE TABLE paper_signals(session_id TEXT PRIMARY KEY,payload TEXT);
      PRAGMA user_version=2;
    ''')
    for table,rows in (fixture() if data is None else data).items():
        for row in rows:
            keys=list(row)
            db.execute('INSERT INTO '+table+'('+','.join(keys)+') VALUES('+','.join('?' for _ in keys)+')',[row[k] for k in keys])
    db.commit()
    return db


def test_cost_mapping():
    assert cost_buffer(COMMON)==D("6.8")
    assert D(4)+cost_buffer(COMMON)==D("10.8")
    assert D(6)+cost_buffer(COMMON)==D("12.8")


@pytest.mark.parametrize("direction,entry,exit",[("BUY_ENTROPY",D(102)/101,D(103)/100),("SELL_ENTROPY",D(100)/103,D(101)/102)])
def test_direction_and_reverse_quotes(direction,entry,exit):
    got=signal_prices(direction,100,101,102,103)
    assert got==((entry-1)*10000,(exit-1)*10000)


def test_costs_not_doubled_and_funding_missing():
    data=fixture();c=calc(data)
    assert c["pnl"]==D("0.96")  # Price pnl1-fees.04, no extra slip/funding buffer.
    tables,_,_=evaluate(data,capital=30,observed_at=864000)
    s=tables["candidate_summary"][0]
    assert s["pnl_before_funding_usd"]=="0.96"
    assert s.get("pnl_after_funding_usd") is None
    assert s.get("apr_after_funding") is None
    assert s["funding_status"]=="MISSING"
    assert tables["funding"][0].get("amount_usd") is None


def test_missing_capital_never_uses_notional():
    t,_,_=evaluate(fixture(),observed_at=864000)
    s=t["candidate_summary"][0]
    assert s["allocated_capital_usd"] is None
    assert s["apr_before_funding"] is None
    assert t["capital_schedule"][0]["source"]=="CAPITAL_UNSPECIFIED"


def test_simple_apr_uses_calendar_seconds():
    assert simple_apr(D(".06"),30,0,10*86400)==D(".073")
    assert simple_apr(1,None,0,60) is None
    assert simple_apr(1,30,0,0) is None


def test_pause_weekend_not_compressed():
    data=fixture();s=data["sessions"][0]
    events=[dict(seq=1,kind="OBSERVATION_PAUSE",observed=60),dict(seq=2,kind="OBSERVATION_RESUME",observed=86400*3)]
    paused,active=lifecycle(s,events,864000)
    assert paused==86400*3-60
    assert paused+active==864000
    t,_,_=evaluate(data,observed_at=864000)
    assert t["candidate_summary"][0]["observation_days"]==10


def test_open_pair_net_zero_is_not_flat_and_no_annualization():
    data=fixture();data["paper_orders"]=data["paper_orders"][:2];data["paper_fills"]=data["paper_fills"][:2]
    c=calc(data)
    assert sum(map(D,c["positions"].values()))==0
    assert not c["flat"] and c["pnl"] is None
    assert c["cycles"][0]["status"]=="OPEN"
    t,_,_=evaluate(data,capital=30)
    assert t["candidate_summary"][0]["apr_before_funding"] is None
    assert t["candidate_summary"][0]["incomplete_cycles"]==1


def test_unknown_and_unconfirmed_truth_never_becomes_revenue():
    data=fixture();data["paper_orders"][0]["state"]="UNKNOWN";data["paper_fills"][0]["confirmed"]=0
    c=calc(data)
    assert c["unknown"] and c["pnl"] is None
    t,_,_=evaluate(data)
    assert t["fills"][0]["source"]=="UNCONFIRMED_FAKE_EXCHANGE_TRUTH"


def test_draining_does_not_end_at_planned_deadline():
    data=fixture();data["sessions"][0].update(state="DRAINING",ended=None)
    data["paper_orders"]=data["paper_orders"][:2];data["paper_fills"]=data["paper_fills"][:2]
    data["events"].append(dict(seq=3,session_id="s",kind="DURATION_REACHED_PAPER_DRAINING",observed=3600,payload="{}"))
    t,_,_=evaluate(data,observed_at=5000)
    s=t["sessions"][0]
    assert s["planned_end_epoch"]==3600 and s["ended_epoch"] is None
    assert s["draining_epoch"]==3600 and not s["flat"]


def test_partial_fill_and_explicit_zero_to_zero_cycle():
    data=fixture()
    for o in data["paper_orders"]:o["state"]="CANCELED"
    for f in data["paper_fills"]:f["qty"]="0.5"
    c=calc(data)
    assert c["flat"] and len(c["cycles"])==1
    assert c["pnl"]==D(".46")
    assert c["cycles"][0]["entropy_price_pnl_usd"]=="0.25"


def test_duplicates_and_cumulative_validation():
    data=fixture();data["paper_fills"].append(copy.deepcopy(data["paper_fills"][0]))
    assert calc(data)["pnl"]==D(".96")
    data["paper_fills"][-1]["price"]="99"
    with pytest.raises(ValueError,match="conflicting duplicate"):calc(data)
    data=fixture();data["paper_fills"][0]["qty"]=".5"
    with pytest.raises(ValueError,match="cumulative"):calc(data)


def test_evidence_separation_and_rules_mismatch():
    data=fixture();r=json.loads(data["sessions"][0]["rules"]);r["entry_bps"]=10
    data["sessions"][0]["rules"]=canonical(r)
    t,rules,_=evaluate(data)
    assert rules[0]["match_status"]=="RULE_MISMATCH"
    assert len(t["orders"])==4 and t["candidate_summary"][0]["status"]=="NOT_RUN"
    r["run_mode"]="OBSERVATION";data["sessions"][0]["rules"]=canonical(r)
    with pytest.raises(ValueError,match="observation session"):evaluate(data)
    data["paper_orders"]=[];data["paper_fills"]=[]
    t,_,_=evaluate(data)
    assert not t["equity_curve"] and not t["fills"]


def test_missing_session_is_unknown_not_zero():
    t,_,_=evaluate(None)
    assert len(t["candidate_summary"])==3
    for s in t["candidate_summary"]:
        assert s["status"]=="NOT_RUN" and s.get("complete_round_trips") is None
        assert s.get("pnl_before_funding_usd") is None


def test_window_boundary_stops_pnl_not_inventory_export():
    t,_,_=evaluate(fixture(),start=101,end=500000,capital=30,observed_at=864000)
    assert len(t["fills"])==4
    s=t["candidate_summary"][0]
    assert s["pnl_before_funding_usd"] is None
    assert "WINDOW_CLIPPED" in s["missing_reasons"]


def test_single_big_win_exclusion_same_window_and_no_fake_drawdown():
    t,_,_=evaluate(fixture(),capital=30,observed_at=864000)
    s=t["candidate_summary"][0]
    assert s["pnl_excluding_largest_win_usd"]=="0.00"
    assert D(s["apr_excluding_largest_win_before_funding"])==0
    assert s.get("max_drawdown_usd") is None


def test_reproducible_metrics_and_redaction():
    a=evaluate(fixture(),observed_at=864000);b=evaluate(fixture(),observed_at=864000)
    assert canonical(a)==canonical(b)
    assert redact(dict(account="abc",token="abc",message="0x"+"a"*40))==dict(account="[REDACTED]",token="[REDACTED]",message="[REDACTED]")


def test_sqlite_wal_backup_no_source_mutation(tmp_path):
    path=tmp_path/"space in path"/"sessions.sqlite"
    db=fixture_database(path)
    before=path.read_bytes();before_wal=path.with_name(path.name+'-wal').read_bytes()
    before_rows=db.execute('select count(*) from sessions').fetchone()[0]
    data,meta=snapshot_rows(path)
    assert len(data["sessions"])==1 and meta["schema_version"]==2
    assert path.read_bytes()==before
    assert path.with_name(path.name+'-wal').read_bytes()==before_wal
    assert db.execute('select count(*) from sessions').fetchone()[0]==before_rows
    db.close()


def test_no_live_imports_or_environment_access():
    import ast
    from pathlib import Path
    import tools.export_candidate_reports as module
    source=Path(module.__file__).read_text(encoding="utf-8")
    tree=ast.parse(source)
    imports=[n.module for n in ast.walk(tree) if isinstance(n,ast.ImportFrom)]
    assert not any(x and ("entropy_arb" in x or "live" in x) for x in imports)
    assert ".env" not in source and "getenv(" not in source and "os.environ" not in source


def test_package_nonempty_fixture_schema_and_hashes(tmp_path,monkeypatch):
    import zipfile
    from pathlib import Path
    import tools.export_candidate_reports as m
    repo=tmp_path/'standalone source';repo.mkdir()
    # Use an actual synthetic SQLite backup, no fake Git version or snapshot mock.
    db=fixture_database(repo/'.web/session-workbench/sessions.sqlite')
    run=m.export(repo,tmp_path/"space output",capital=30)
    db.close()
    manifest=json.loads((run/"manifest.json").read_text(encoding="utf-8"))
    for name,info in manifest["files"].items():
        assert hashlib.sha256((run/name).read_bytes()).hexdigest()==info["sha256"]
    assert manifest["files"]["round_trips.csv"]["rows"]==1
    assert manifest['runtime_version']['git_status']=='GIT_UNAVAILABLE'
    assert manifest['runtime_version']['head'] is None
    with zipfile.ZipFile(str(run)+".zip") as z:
        assert z.testzip() is None
        assert all(not n.endswith(".sqlite") and ".env" not in n for n in z.namelist())


def test_losing_cycle_retained_not_just_profitable():
    data=fixture();data["paper_fills"][2]["price"]="103"
    t,_,_=evaluate(data,capital=30,observed_at=864000)
    assert D(t["candidate_summary"][0]["pnl_before_funding_usd"])<0
    assert t["candidate_summary"][0]["complete_round_trips"]==1


def test_no_trade_closed_paper_zero_only_with_actual_session():
    data=fixture();data["paper_orders"]=[];data["paper_fills"]=[]
    t,_,_=evaluate(data,capital=30,observed_at=864000)
    assert t["candidate_summary"][0]["pnl_before_funding_usd"]=="0"
    assert D(t["candidate_summary"][0]["apr_before_funding"])==0
    assert t["candidate_summary"][0].get("apr_after_funding") is None


def test_one_leg_abort_not_counted_as_arbitrage_round_trip():
    data=fixture()
    data["paper_orders"]=[data["paper_orders"][0],data["paper_orders"][2]]
    data["paper_fills"]=[data["paper_fills"][0],data["paper_fills"][2]]
    c=calc(data)
    assert c["flat"] and c["cycles"][0]["status"]=="ABORTED_FLAT"
    t,_,_=evaluate(data)
    assert t["candidate_summary"][0]["complete_round_trips"]==0
    assert t["candidate_summary"][0]["pnl_before_funding_usd"] is not None


def test_explicit_state_dir_reads_that_database_not_empty_default(tmp_path):
    from tools.export_candidate_reports import select_database
    repo=tmp_path/'repo with spaces';repo.mkdir()
    empty=fixture_database(repo/'.web/session-workbench/sessions.sqlite',data={})
    actual=fixture_database(repo/'custom state/sessions.sqlite')
    a=export(repo,tmp_path/'output',state_dir='custom state')
    b=export(repo,tmp_path/'output',db_path='custom state/sessions.sqlite')
    for run in (a,b):
        m=json.loads((run/'manifest.json').read_text(encoding='utf-8'))
        assert m['source']['table_rows']['sessions']==1
        assert m['source']['path']==str((repo/'custom state/sessions.sqlite').resolve())
    with pytest.raises(ValueError,match='mutually exclusive'):
        select_database(repo,state_dir='custom',db_path='db.sqlite')
    actual.close();empty.close()


def test_no_automatic_newest_or_multidatabase_merge(tmp_path):
    repo=tmp_path/'repo';repo.mkdir()
    default=fixture_database(repo/'.web/session-workbench/sessions.sqlite',data={})
    newer=fixture_database(repo/'newer/sessions.sqlite')
    run=export(repo,tmp_path/'output')
    m=json.loads((run/'manifest.json').read_text(encoding='utf-8'))
    assert m['source']['selection']=='DEFAULT_STATE_DIR'
    assert m['source']['table_rows']['sessions']==0
    newer.close();default.close()


def test_missing_explicit_database_not_claimed_empty_or_created(tmp_path):
    repo=tmp_path/'repo';repo.mkdir()
    missing=repo/'not found/db.sqlite'
    run=export(repo,tmp_path/'output',db_path=missing)
    import csv
    with (run/'candidate_summary.csv').open(encoding='utf-8-sig',newline='') as f:
        rows=list(csv.DictReader(f))
    assert all(r['status']=='INSUFFICIENT_EVIDENCE' for r in rows)
    assert not missing.exists()


def test_git_command_unavailable_preserves_hashes(tmp_path,monkeypatch):
    from tools.export_candidate_reports import version_evidence
    import tools.export_candidate_reports as m
    (tmp_path/'code.py').write_text('pass',encoding='utf-8')
    def missing(*args,**kwargs):raise FileNotFoundError('git not installed')
    monkeypatch.setattr(m.subprocess,'check_output',missing)
    v=version_evidence(tmp_path,['code.py'])
    assert v['head'] is None and v['git_status']=='GIT_UNAVAILABLE'
    assert v['source_sha256']['code.py']==hashlib.sha256(b'pass').hexdigest()
