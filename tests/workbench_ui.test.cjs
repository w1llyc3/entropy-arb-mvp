// Execute the actual page script in an offline DOM harness; no browser or network.
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const script = fs.readFileSync(path.join(__dirname, '../web/workbench.js'), 'utf8');
const symbols = ['SNDK','ANTH','DRAM','OAI','NBIS','EWY','XIAOMI','IONQ','GPRO','TCNT'];
const tick = async () => {for (let i=0;i<8;i++) await new Promise(resolve=>setImmediate(resolve));};
class Element {
  constructor(id='') {this.id=id;this.value='';this.textContent='';this.disabled=false;this.children=[];this.handlers={};this.dataset={};this.clientWidth=800;}
  addEventListener(name,fn) {this.handlers[name]=fn;}
  replaceChildren() {this.children=[];}
  append(...children) {this.children.push(...children);if(this.id==='symbol' && !this.value) this.value=children[0].value;}
  getContext() {return new Proxy({}, {get:()=>()=>{}});}
  fire(name) {this.handlers[name]?.({preventDefault(){}});}
}
function basis(symbol, paired=true) {
  return {symbol,paired,points:[],summary:{basis_count:0,minutes:0,last_minute_ts:null,data_age_sec:null,p05_bps:null,p50_bps:null,p95_bps:null}};
}
function inventory(symbol) {
  return {symbol,legs:Object.fromEntries(['entropy','lighter'].map(v=>[v,{configured:false,status:'UNKNOWN'}]))};
}
async function setup() {
  const elements=new Map();
  const el=id=>{if(!elements.has(id))elements.set(id,new Element(id));return elements.get(id);};
  el('zone').value='Asia/Shanghai';el('symbol').value='SNDK';el('run_mode').value='OBSERVATION';el('direction').value='BUY_ENTROPY';
  const buttons=['start','pause','resume','end','reconcile-paper'].map(action=>{const b=new Element();b.dataset.action=action;return b;});
  const fixture={active:null,sessions:[],events:[]};
  const live={active:null,sessions:[],policy:{direction:'SELL_ENTROPY',entry_net_bps:'4',exit_residual_bps:'2',order_usd:'11',max_inventory_usd:'11',max_unhedged_usd:'11',entry_wait_seconds:3600,max_loss_usd:'.25',slippage_bps:'1'},readiness:{ready:false,blockers:['LIVE_ENV_NOT_CONFIGURED']}};
  live.draft={version:0,policy:null,policy_hash:null};let lastPreview=null;
  const requests=[];
  const overrides=new Map();
  const context=vm.createContext({
    document:{getElementById:el,createElement:()=>new Element(),querySelectorAll:()=>buttons},
    window:{devicePixelRatio:1,addEventListener(){}},
    setTimeout(){},setInterval(){},confirm:()=>true,crypto:{randomUUID:()=> 'offline-command-key'},
    ChartTime:{format:ts=>String(ts)},
    fetch:async (url,options)=>{
      requests.push({url,body:options?.body ? JSON.parse(options.body) : null});
      let value;
      if(overrides.has(url)) value=await overrides.get(url)();
      else if(url==='/api/assets')value={assets:symbols.map(symbol=>({symbol,label:symbol,state:'PAIRED'}))};
      else if(url==='/api/status')value=fixture;
      else if(url==='/api/live')value=live;
      else if(url==='/api/live/preview'){
        const r=JSON.parse(options.body).rules;
        value={policy:{direction:r.direction,entry_net_bps:r.entry_bps,exit_residual_bps:r.exit_bps,order_usd:r.order_usd,max_inventory_usd:r.max_inventory_usd,max_unhedged_usd:r.max_unhedged_usd,entry_wait_seconds:r.duration_minutes*60,max_loss_usd:r.max_loss_usd,slippage_bps:r.slippage_bps,cost_buffer_bps:2*(r.fee_entropy_bps+r.fee_lighter_bps)+4*r.slippage_bps+r.funding_buffer_bps}};
        if(r.supervision)value.policy.supervision=r.supervision;
        value.policy_hash=JSON.stringify(value.policy);lastPreview=value;
      }
      else if(url==='/api/live/draft'){live.draft={version:live.draft.version+1,policy:lastPreview.policy,policy_hash:lastPreview.policy_hash,updated:1};value=live.draft;}
      else if(url.startsWith('/api/basis?'))value=basis(new URL('http://test'+url).searchParams.get('symbol'));
      else if(url.startsWith('/api/inventory?'))value=inventory(new URL('http://test'+url).searchParams.get('symbol'));
      else throw Error('Unexpected endpoint '+url);
      return {ok:true,json:async()=>value};
    }
  });
  vm.runInContext(script,context);await tick();
  return {el,buttons,fixture,live,requests,overrides,context};
}
test('all ten choices loaded and delayed market response cannot overwrite new selection',async()=>{
  const {el,overrides}=await setup();
  assert.deepEqual(el('symbol').children.map(x=>x.value),symbols);
  let release;
  overrides.set('/api/basis?symbol=NBIS',()=>new Promise(resolve=>release=resolve));
  el('symbol').value='NBIS';el('symbol').fire('change');
  el('symbol').value='XIAOMI';el('symbol').fire('change');await tick();
  assert.match(el('chart-title').textContent,/XIAOMI/);
  release(basis('NBIS'));await tick();
  assert.match(el('chart-title').textContent,/XIAOMI/);
  assert.match(el('basis-summary').textContent,/XIAOMI/);
});
test('single-venue asset shows price-only legend with no basis metrics',async()=>{
  const {el,overrides}=await setup();
  overrides.set('/api/basis?symbol=IONQ',async()=>basis('IONQ',false));
  el('symbol').value='IONQ';el('symbol').fire('change');await tick();
  assert.match(el('chart-title').textContent,/仅 Entropy 价格/);
  assert.match(el('chart-note').textContent,/不生成价差/);
  assert.match(el('basis-summary').textContent,/单边分钟/);
  assert.doesNotMatch(el('basis-summary').textContent,/P05/);
});
test('viewing another asset disables active-session operations without retargeting',async()=>{
  const {el,buttons,fixture,context}=await setup();
  fixture.active={id:'session-nbis',state:'OBSERVING',rules_version:1,rules:{symbol:'NBIS',direction:'BUY_ENTROPY',entry_bps:10,exit_bps:2,order_usd:11,max_inventory_usd:22,duration_minutes:60}};
  await vm.runInContext('refresh()',context);
  assert.ok(buttons.every(b=>b.disabled));
  assert.match(el('session-summary').textContent,/切回该 Session 标的/);
  el('symbol').value='NBIS';el('symbol').fire('change');await tick();
  assert.equal(buttons.find(b=>b.dataset.action==='pause').disabled,false);
  assert.equal(fixture.active.rules.symbol,'NBIS');
});
test('delayed report cannot populate a different asset or enable its download',async()=>{
  const {el,overrides,context}=await setup();
  let release;
  overrides.set('/api/sessions/old/report',()=>new Promise(resolve=>release=resolve));
  const reading=vm.runInContext('loadReport("old")',context);
  el('symbol').value='TCNT';el('symbol').fire('change');await tick();
  release({session:{id:'old',rules:{symbol:'SNDK'}},status:'PRELIMINARY_OBSERVATION'});
  await reading;await tick();
  assert.equal(el('report').textContent,'');
  assert.equal(el('download').disabled,true);
});
test('paper draining controls and virtual PnL remain distinct from real inventory',async()=>{
  const {el,buttons,fixture,context}=await setup();
  fixture.active={id:'paper-sndk',mode:'PAPER_SIMULATION',state:'DRAINING',rules_version:1,rules:{symbol:'SNDK',direction:'BUY_ENTROPY',entry_bps:10,exit_bps:2,order_usd:11,max_inventory_usd:22,duration_minutes:60}};
  fixture.paper={status:'WAITING_FOR_FRESH_BOOKS',reason:'stale',positions:{entropy:'0.1',lighter:'-0.1'},recovery_required:false,inventory_held_sec:12,signal:null,fees_usd:'0.01',realized_pnl_before_funding_usd:null,orders:[],fill_edge_distribution:[]};
  fixture.real_account_reconciliation={status:'UNATTRIBUTED_CHANGE',account_position_delta:{entropy:'9',lighter:'0'}};
  await vm.runInContext('refresh()',context);
  assert.equal(buttons.find(b=>b.dataset.action==='start').disabled,true);
  assert.equal(buttons.find(b=>b.dataset.action==='reconcile-paper').disabled,false);
  assert.match(el('paper-inventory').textContent,/虚拟库存/);
  assert.doesNotMatch(el('paper-inventory').textContent,/9/);
  assert.match(el('paper-pnl').textContent,/暂不结算/);
  assert.match(el('attribution').textContent,/不自动认领/);
});

test('real mode requires explicit startup, passing gates and SNDK selection',async()=>{
  const {el,live,context,requests}=await setup();
  assert.equal(el('live-start').disabled,true);
  assert.ok(requests.every(r=>r.body===null));
  live.readiness={ready:true,blockers:[]};await vm.runInContext('refresh()',context);
  assert.equal(el('live-start').disabled,true); // Passing gates never authorize.
  el('run_mode').value='REAL_AUTO';el('run_mode').fire('change');
  await tick();
  assert.equal(el('live-start').disabled,true); // Valid parameters must be saved first.
  assert.equal(el('create').disabled,false);
  await vm.runInContext('saveLiveDraft()',context);
  assert.equal(el('live-start').disabled,false);
  assert.equal(el('order_usd').disabled,false); // Real parameters are now editable before start.
  assert.equal(Number(el('max_inventory_usd').value),11);
  assert.equal(Number(el('max_loss_usd').value),.25);
  el('symbol').value='NBIS';el('symbol').fire('change');await tick();
  assert.equal(el('live-start').disabled,true);
});

test('real startup posts one session authorization without paper order parameters',async()=>{
  const {el,live,overrides,context,requests}=await setup();
  live.readiness={ready:true,blockers:[]};
  el('run_mode').value='REAL_AUTO';el('run_mode').fire('change');await tick();await vm.runInContext('refresh()',context);
  overrides.set('/api/live/start',async()=>({id:'real-one'}));
  await vm.runInContext('saveLiveDraft()',context);
  await vm.runInContext('liveCommand("start")',context);
  const writes=requests.filter(r=>r.url==='/api/live/start');
  assert.equal(writes.length,1);
  assert.equal(writes[0].body.key,'offline-command-key');
  assert.equal(writes[0].body.rules.direction,'BUY_ENTROPY');
  assert.equal(writes[0].body.rules.max_loss_usd,.25);
});

test('edited real thresholds are previewed, submitted and editable until startup',async()=>{
  const {el,live,overrides,context,requests}=await setup();
  live.readiness={ready:true,blockers:[]};
  el('run_mode').value='REAL_AUTO';el('run_mode').fire('change');await tick();
  el('entry_bps').value='8';el('max_loss_usd').value='.15';el('duration_minutes').value='20';
  el('entry_bps').fire('input');await tick();
  assert.equal(el('entry_bps').disabled,false);
  assert.match(el('live-policy').textContent,/≥8 bps/);
  assert.match(el('live-policy').textContent,/20 分钟/);
  overrides.set('/api/live/start',async()=>({id:'real'}));
  await vm.runInContext('saveLiveDraft()',context);
  await vm.runInContext('liveCommand("start")',context);
  const r=requests.find(x=>x.url==='/api/live/start').body.rules;
  assert.equal(r.entry_bps,8);assert.equal(r.max_loss_usd,.15);assert.equal(r.duration_minutes,20);
});

test('real draft saves with closed trading gates and hides PAPER controls',async()=>{
  const {el,context,requests}=await setup();
  el('run_mode').value='REAL_AUTO';el('run_mode').fire('change');await tick();
  assert.equal(el('create').disabled,false);
  assert.equal(el('create').textContent,'保存实盘参数');
  assert.equal(el('paper-panel').hidden,true);
  assert.equal(el('paper-controls').hidden,true);
  assert.equal(el('live-panel').hidden,false);
  await vm.runInContext('saveLiveDraft()',context);
  assert.match(el('live-draft-status').textContent,/已保存/);
  assert.equal(el('live-start').disabled,true);
  assert.equal(requests.filter(r=>r.url==='/api/live/start').length,0);
});

test('real inventory and fees stay distinct, stale snapshot is labeled',async()=>{
  const {el,live,context}=await setup();
  live.active={id:'real-one',state:'MANAGING',policy:{direction:'SELL_ENTROPY'},created:1,worker_running:true,orders:[],fills:[],events:[],
    cycle:{observation:{positions:{entropy:'-.01',lighter:'.01'},positions_match:true,evidence_errors:[],observed_at:1,pnl_before_funding:'0.002'}}};
  live.sessions=[live.active];await vm.runInContext('refresh()',context);
  assert.match(el('live-inventory').textContent,/-.01/);
  assert.match(el('live-inventory').textContent,/已过期/);
  assert.match(el('live-pnl').textContent,/非最终结算/);
  assert.equal(el('live-start').disabled,true);
  assert.equal(el('live-stop').disabled,false);
  assert.equal(el('create').disabled,true);
});

test('attended startup refreshes stale accounts and requires explicit confirmation',async()=>{
  const {el,live,overrides,context,requests}=await setup();
  live.readiness={ready:false,can_start_preflight:true,blockers:['fresh_readonly_check'],scope:'ATTENDED_AWAKE_SINGLE_CYCLE'};
  el('run_mode').value='REAL_AUTO';el('run_mode').fire('change');await tick();
  el('direction').value='SELL_ENTROPY';el('attended').checked=true;el('attended').fire('change');await tick();
  await vm.runInContext('saveLiveDraft()',context);
  assert.equal(el('live-start').disabled,false);
  assert.match(el('live-readiness').textContent,/只读核验/);
  assert.equal(live.draft.policy.supervision,'ATTENDED_AWAKE');
  context.confirm=()=>false;
  await vm.runInContext('liveCommand("start")',context);
  assert.equal(requests.filter(r=>r.url==='/api/live/start').length,0);
  context.confirm=()=>true;
  overrides.set('/api/live/start',async()=>({id:'attended'}));
  await vm.runInContext('liveCommand("start")',context);
  const sent=requests.filter(r=>r.url==='/api/live/start');
  assert.equal(sent.length,1);assert.equal(sent[0].body.rules.supervision,'ATTENDED_AWAKE');
});

test('read retry and terminal cause are visible without authorizing another session',async()=>{
  const {el,live,context,requests}=await setup();
  live.active={id:'read-wait',state:'WAITING_EVIDENCE',policy:{direction:'SELL_ENTROPY'},worker_running:true,orders:[],fills:[],events:[{observed:1,kind:'READ_RETRY_NO_ORDER',detail:{reason:'OBSERVATION_WINDOW_TOO_WIDE'}}],cycle:{state:'WAITING_EVIDENCE',reason:'OBSERVATION_WINDOW_TOO_WIDE'}};
  live.sessions=[live.active];await vm.runInContext('refresh()',context);
  assert.match(el('live-status').textContent,/等待账户核验/);
  assert.match(el('live-events').textContent,/账户观测超过 5 秒/);
  assert.equal(el('live-start').disabled,true);
  live.active.state='EXPIRED';live.active.cycle={state:'EXPIRED',reason:'FLAT_CONFIRMED_BY_EXCHANGE',termination_reason:'OPERATOR_STOP'};
  live.active.worker_running=false;live.active=null;
  await vm.runInContext('refresh()',context);
  assert.match(el('live-status').textContent,/用户请求停止/);
  assert.equal(requests.filter(r=>r.url==='/api/live/start').length,0);
});

test('real waiting cards override empty PAPER state and show verified zero positions',async()=>{
  const {el,live,context,requests}=await setup();
  live.active={id:'live-waiting',state:'WAITING',worker_running:true,policy:{direction:'SELL_ENTROPY'},orders:[],fills:[],events:[],cycle:{entry_used:false,observation:{positions:{entropy:'0',lighter:'0'},positions_match:true,evidence_errors:[],observed_at:Date.now()/1000}}};
  live.sessions=[live.active];await vm.runInContext('refresh()',context);
  assert.equal(el('state').textContent,'等待开仓条件');
  assert.match(el('session-id').textContent,/SNDK · 实盘/);
  assert.equal(el('execution-inventory').textContent,'已核验空仓');
  assert.equal(el('execution-fills').textContent,'尚未下单');
  assert.equal(el('execution-state').textContent,'条件满足可开仓');
  await vm.runInContext('refresh()',context);
  assert.equal(el('state').textContent,'等待开仓条件');
  assert.equal(requests.filter(r=>r.url==='/api/live/start').length,0);
});

test('partial quantity fills without finance evidence are not displayed as no fills',async()=>{
  const {el,live,context}=await setup();
  live.active={id:'partial-fill',state:'RECOVERY_REQUIRED',worker_running:true,policy:{direction:'SELL_ENTROPY'},orders:[{id:'leg',venue:'entropy',filled:'.01'}],fills:[],events:[],cycle:{entry_used:true,entry_disabled:true,reason:'PENDING_OR_UNKNOWN_NO_NEW_ENTRY',observation:{positions:{entropy:'-.01',lighter:'0'},positions_match:true,evidence_errors:[],observed_at:Date.now()/1000}}};
  await vm.runInContext('refresh()',context);
  assert.equal(el('state').textContent,'异常待核验');
  assert.equal(el('execution-fills').textContent,'已成交 · 财务待核验');
  assert.match(el('execution-fills-detail').textContent,/1 条订单记录/);
  assert.equal(el('execution-state').textContent,'禁止新开仓');
  assert.equal(el('execution-inventory').textContent,'已核验持仓');
});

test('stale or mismatched inventory never shows verified flat; stopped worker never shows running',async()=>{
  const {el,live,context}=await setup();
  live.active={id:'stale',state:'MANAGING',worker_running:false,policy:{direction:'SELL_ENTROPY'},orders:[],fills:[],events:[],cycle:{entry_used:true,observation:{positions:{entropy:'0',lighter:'0'},positions_match:true,observed_at:1}}};
  await vm.runInContext('refresh()',context);
  assert.equal(el('state').textContent,'待恢复 / 后台未运行');
  assert.match(el('execution-inventory').textContent,/已过期/);
  live.active.cycle.observation.observed_at=Date.now()/1000;
  live.active.cycle.observation.evidence_errors=['unverified'];
  await vm.runInContext('refresh()',context);
  assert.doesNotMatch(el('execution-inventory').textContent,/已核验空仓/);
});

test('live API failure clears last healthy status cards without implying flat or stopped',async()=>{
  const {el,live,context,overrides}=await setup();
  live.active={id:'running',state:'WAITING',worker_running:true,policy:{direction:'SELL_ENTROPY'},orders:[],fills:[],events:[],cycle:{entry_used:false}};
  await vm.runInContext('refresh()',context);
  overrides.set('/api/live',()=>{throw Error('offline');});
  await vm.runInContext('refresh()',context);
  for(const id of ['state','execution-inventory','execution-fills','execution-state'])assert.equal(el(id).textContent,'状态未知');
  assert.match(el('execution-detail').textContent,/可能仍在执行/);
});

test('terminal real session stays visible in real mode but does not overwrite PAPER mode',async()=>{
  const {el,live,context}=await setup();
  live.sessions=[{id:'ended',state:'EXPIRED',worker_running:false,policy:{direction:'SELL_ENTROPY'},orders:[],fills:[],events:[],cycle:{entry_used:false}}];
  el('run_mode').value='REAL_AUTO';
  await vm.runInContext('refresh()',context);
  assert.equal(el('state').textContent,'本轮已停止');
  el('run_mode').value='OBSERVATION';el('run_mode').fire('change');await tick();
  assert.equal(el('state').textContent,'未运行');
  assert.equal(el('execution-state').textContent,'观察 / 模拟');
});

test('unlimited real duration is explicit, saved as zero, and never starts execution',async()=>{
  const {el,context,requests}=await setup();
  el('run_mode').value='REAL_AUTO';el('run_mode').fire('change');await tick();
  el('duration_minutes').value='0';el('duration_minutes').fire('input');await tick();
  assert.equal(el('duration_minutes').min,'0');
  assert.match(el('duration-label').textContent,/0 = 不限时/);
  assert.match(el('live-policy').textContent,/不限时单轮/);
  await vm.runInContext('saveLiveDraft()',context);
  const saved=requests.find(r=>r.url==='/api/live/draft');assert.equal(saved.body.rules.duration_minutes,0);
  assert.equal(requests.filter(r=>r.url==='/api/live/start').length,0);
  el('run_mode').value='OBSERVATION';el('run_mode').fire('change');await tick();
  assert.equal(el('duration_minutes').min,'1');
});

test('legacy finite draft becomes unlimited; only duration input opts into expiry',async()=>{
  const {el,live,context,requests}=await setup();
  live.draft={version:27,policy:{...live.policy},policy_hash:'legacy'};
  el('run_mode').value='REAL_AUTO';el('run_mode').fire('change');await tick();
  assert.equal(el('duration_minutes').value,'0');
  el('duration_minutes').value='20';el('duration_minutes').fire('input');await tick();
  let r=requests.filter(x=>x.url==='/api/live/preview').at(-1).body.rules;
  assert.equal(r.duration_explicit,true);assert.equal(r.duration_minutes,20);
  el('run_mode').value='PAPER';el('run_mode').fire('change');
  el('run_mode').value='REAL_AUTO';el('run_mode').fire('change');await tick();
  assert.equal(el('duration_minutes').value,'20');
  assert.equal(vm.runInContext('formRules().duration_explicit',context),true);
  assert.equal(requests.some(x=>x.url==='/api/live/start'),false);
});


test('auto restart defaults off, requires opt-in, and cooling task can be stopped',async()=>{
  const {el,live,context,requests}=await setup();
  el('run_mode').value='REAL_AUTO';el('run_mode').fire('change');await tick();
  assert.equal(vm.runInContext('formRules().auto_restart',context),undefined);
  el('auto-restart').checked=true;el('auto-restart').fire('change');await tick();
  assert.equal(vm.runInContext('formRules().auto_restart',context),true);
  live.run={id:'task',active:true,status:'COOLDOWN',current_sid:'child',round:1,restarts:0,reason:'UNSENT_RETRY_COOLDOWN',policy:{...live.policy,auto_restart:true}};
  live.sessions=[{id:'child',state:'EXPIRED',policy:live.run.policy,orders:[],fills:[],events:[]}];
  await vm.runInContext('loadLive()',context);vm.runInContext('controls()',context);
  assert.equal(el('live-start').disabled,true);
  assert.equal(el('live-stop').disabled,false);
  assert.equal(el('auto-restart').disabled,true);
  assert.match(el('live-run-status').textContent,/冷却/);
  assert.equal(requests.some(r=>r.url==='/api/live/start'),false);
});
