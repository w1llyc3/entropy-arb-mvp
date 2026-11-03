"use strict";
const el = id => document.getElementById(id);
const states = {DRAFT:"规则已保存",OBSERVING:"运行中",PAUSED:"已暂停新开仓",DRAINING:"模拟收尾中",RECOVERY_REQUIRED:"待核验后继续",ENDED:"已结束"};
const labels = {RULES_SAVED:"规则已保存",OBSERVATION_START:"开始观察",OBSERVATION_PAUSE:"暂停观察",OBSERVATION_RESUME:"继续观察",OBSERVATION_END:"结束观察并生成报告",PROCESS_RESTART_OBSERVATION_INTERRUPTED:"进程重启，观察已中断，等待确认",DURATION_REACHED_OBSERVATION_PAUSED:"达到时长，观察已暂停"};
let active = null, busy = false, market = null, report = null, assets = [], marketRequest = 0, reportRequest = 0;
// A failed response keeps its key so retrying an uncertain create is idempotent.
let pending = null;
let liveData=null,liveBusy=false,liveKey=null,liveKeyDirection=null;
let livePreview=null,previewRequest=0,previousMode='OBSERVATION',paperDraft=null,realDraft=null;
let draftPending=null, durationExplicit=false;
const activeRun=()=>liveData?.run?.active===true;
const liveBusySession=()=>!!liveData?.active || activeRun();
const savedLive=()=>!!liveData?.draft?.policy_hash && liveData.draft.policy_hash===livePreview?.policy_hash;
const numericFields=['entry_bps','exit_bps','order_usd','max_inventory_usd','max_unhedged_usd','duration_minutes','fee_entropy_bps','fee_lighter_bps','slippage_bps','funding_buffer_bps','max_loss_usd'];
function formRules(){const r={symbol:selectedSymbol(),run_mode:el('run_mode').value,strategy:el('strategy').value,direction:el('direction').value};for(const k of numericFields)r[k]=Number(el(k).value);if(realMode()){r.duration_explicit=durationExplicit;if(el('auto-restart').checked)r.auto_restart=true;}if(realMode() && el('attended').checked)r.supervision='ATTENDED_AWAKE';return r;}
function fillRules(r){el('auto-restart').checked=r.auto_restart===true;durationExplicit=r.duration_explicit===true;el('attended').checked=r.supervision==='ATTENDED_AWAKE';for(const k of [...numericFields,'direction','strategy'])if(r[k]!=null)el(k).value=String(r[k]);}
function policyRules(p,frozen=false){return {auto_restart:p.auto_restart===true,supervision:p.supervision,direction:p.direction,strategy:'SPREAD',entry_bps:p.entry_net_bps,exit_bps:p.exit_residual_bps,order_usd:p.order_usd,max_inventory_usd:p.max_inventory_usd,max_unhedged_usd:p.max_unhedged_usd,duration_minutes:(frozen || p.duration_explicit===true)?p.entry_wait_seconds/60:0,duration_explicit:p.duration_explicit===true,max_loss_usd:p.max_loss_usd,slippage_bps:p.slippage_bps,fee_entropy_bps:p.cost_estimates?.fee_entropy_bps??'.9',fee_lighter_bps:p.cost_estimates?.fee_lighter_bps??'0',funding_buffer_bps:p.cost_estimates?.funding_buffer_bps??'1'};}
const canPreflight=()=>{const r=liveData?.readiness;return r?.can_start_preflight??r?.ready;};
const liveReason=code=>({RUN_IDENTITY_CHANGED:'账户或代码与最初授权不一致，禁止自动重开',RUN_DEADLINE_REACHED:'运行任务已到你设置的时限',RUN_AUTHORIZED:'运行任务已授权',RESTART_RECEIPT_COMMITTED:'新一轮已登记并启动',RESTART_FINAL_GATE_FAILED:'启动前最终核验未通过',RESTART_LAUNCH_FAILED:'执行进程启动失败，需人工处理',SUPERVISOR_ERROR_REVIEW_REQUIRED:'任务控制异常，需人工处理',READ_AUTH_DENIED:'查询认证或权限失败，需人工处理',READ_RESPONSE_INVALID:'交易所响应格式异常，需人工处理',READ_UNCLASSIFIED:'未分类查询异常，需人工处理',READ_RETRY_EXHAUSTED:'连续查询重试达到12次，停止本轮并等待确认空仓',RESTART_NOT_PROVEN_SAFE:'未满足无订单、零仓位及零挂单的重开要求',RESTART_PREFLIGHT_FAILED:'重开前账户或部署核验失败，需人工处理',UNSENT_RETRY_COOLDOWN:'已确认本轮未发送订单，冷却后重新核验',RESTART_ACCOUNT_CHECK:'正在重新核验账户',ONE_CYCLE_FINISHED_NO_REENTRY:'本次单轮已结束，不再自动重开',RESTART_LIMIT_REACHED:'已达5次重开上限',CONTROL_RESTART_REVIEW_REQUIRED:'工作台重启，重开授权已停用',PREPARE_PRICE_MOVED:'开仓准备期间价格变化；确认未创建订单，等待新机会',PREPARE_DEPTH_UNAVAILABLE:'限价内深度不足；确认未创建订单，等待新机会',COLLATERAL_INSUFFICIENT:'可用保证金不足',ACCOUNT_STALE_OR_ORDERS:'账户快照过期或存在挂单',ORDER_FILL_EVIDENCE_INCOMPLETE:'订单或成交证据不完整',ACCOUNTS_NOT_FLAT:'账户不是空仓',QUOTE_EXPIRED_INTENT_RETAINED:'报价过期；保留未发送意图，需核验',OBSERVATION_WINDOW_TOO_WIDE:'账户观测超过 5 秒，等待重新核验',READ_NETWORK_UNAVAILABLE:'查询网络暂不可用，等待重新核验',READ_RATE_LIMITED:'交易所查询限流，退避后重新核验',UNIFIED_COLLATERAL_INCOMPLETE:'统一账户保证金覆盖未核验完整，禁止下单',UNIFIED_COLLATERAL_DOMAIN_CHANGED:'资金查询期间账户模式或 DEX 配置发生变化，禁止下单',UNIFIED_ACCOUNT_MODE_CHANGED:'资金查询期间账户模式变化，禁止下单',UNIFIED_DEX_CATALOG_CHANGED:'资金查询期间 DEX 名称或顺序变化，禁止下单',UNIFIED_COLLATERAL_TOKEN_CHANGED:'资金查询期间 DEX 抵押币种变化，禁止下单',UNIFIED_COLLATERAL_STALE:'统一账户保证金快照过期，禁止下单',READ_HTTP_429:'交易所限流，本次操作已阻断',ACCOUNT_MODE_UNSUPPORTED:'账户模式不支持，禁止下单',OBSERVATION_CLOCK_INVALID:'账户观测时钟异常',BOOK_EMPTY_OR_CROSSED:'盘口为空或交叉',BOOK_LEVEL_INVALID:'盘口档位无效',OPEN_ORDER_COVERAGE_INCOMPLETE:'挂单查询覆盖不完整',ACCOUNT_ORDERS_PENDING:'账户存在待处理订单',ACCOUNT_IDENTITY_MISMATCH:'账户身份不一致',MARKET_UNAVAILABLE:'市场不可用',MARKET_IDENTITY_AMBIGUOUS:'市场身份无法唯一确认',ENTRY_DEADLINE_REACHED:'等待开仓期限已到',OPERATOR_STOP:'用户请求停止',CLOCK_OR_SCHEDULER_INTERRUPTION:'时钟或调度中断，禁止新开仓',CYCLE_COMPLETED:'本轮处理完成'}[code]||code);
const realMode=()=>el('run_mode').value==='REAL_AUTO';
const zone = () => el("zone").value;
const selectedSymbol = () => el("symbol").value;
const sessionSymbol = session => session.rules.symbol || "SNDK";
const fmt = ts => ts == null ? "—" : ChartTime.format(ts, zone(), true);
async function api(path, body) {
  const response = await fetch(path, body === undefined ? {cache:"no-store"} : {
    method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || "请求失败");
  return data;
}
function controls() {
  const state = active?.state;
  const allowed = {start:["DRAFT"],pause:["OBSERVING"],resume:["PAUSED","RECOVERY_REQUIRED"],end:["DRAFT","OBSERVING","PAUSED","RECOVERY_REQUIRED","DRAINING"],"reconcile-paper":["OBSERVING","PAUSED","RECOVERY_REQUIRED","DRAINING"]};
  document.querySelectorAll("[data-action]").forEach(b => b.disabled = busy || realMode() || liveBusySession() || (active && sessionSymbol(active) !== selectedSymbol()) || (b.dataset.action === "reconcile-paper" && active?.mode !== "PAPER_SIMULATION") || !allowed[b.dataset.action].includes(state));
  el('create').textContent=realMode()?'保存实盘参数':'保存 Session';
  el('duration_minutes').min=realMode()?'0':'1';
  el('duration-label').textContent=realMode()?'Session 时长（分钟；0 = 不限时单轮）':'Session 时长（分钟，含暂停）';
  el("create").disabled = busy || liveBusy || liveBusySession() || !assets.length || (realMode()?(!livePreview || selectedSymbol()!=='SNDK'):!!active);
  el('live-panel').hidden=!realMode() && !liveData?.active;
  for(const id of ['paper-controls','paper-panel','paper-distribution-panel','paper-attribution-panel','paper-events-panel','paper-report-panel'])el(id).hidden=realMode();
  for(const name of ['strategy','direction',...numericFields]) el(name).disabled=liveBusy || (realMode() && liveBusySession());
  if(realMode() && liveBusySession())fillRules(policyRules(liveData.active?.policy || liveData.run.policy,true));
  for(const name of ['order_usd','max_inventory_usd','max_unhedged_usd'])el(name).max=realMode()?'11':'25';
  el('slippage_bps').max=realMode()?'5':'1000';el('max_loss_usd').max=realMode()?'11':'25';
  const direction=realMode() && liveData?.active ? liveData.active.policy.direction : el('direction').value;
  el('live-direction').textContent=`${liveData?.active?'本轮已冻结':'待启动方向'}：${direction==='BUY_ENTROPY'?'买 Entropy / 卖 Lighter':'卖 Entropy / 买 Lighter'}。实盘按校验通过的整组参数执行，启动后冻结。`;
  el('live-start').disabled=liveBusy || !realMode() || !savedLive() || selectedSymbol()!=='SNDK' || !!active || liveBusySession() || !canPreflight();
  el('attended').disabled=liveBusy || liveBusySession() || !realMode();
  el('live-start').textContent=liveBusy?'正在核验账户…':'核验账户并启动实盘单轮';
  el('live-stop').textContent=activeRun()?'停止整个任务并请求平仓':'停止并请求平仓';
  el('live-draft-status').textContent=liveData?.active?'实盘 Session 已启动，参数已冻结':savedLive()?`实盘参数已保存 · v${liveData.draft.version} · ${fmt(liveData.draft.updated)}；保存不等于启动下单。`:liveData?.draft?.version?'表单与已保存参数不同，请保存本次修改。':'实盘参数尚未保存；请点击左侧「保存实盘参数」。';
  el('live-stop').disabled=liveBusy || !liveBusySession();
  el('auto-restart').disabled=liveBusy || liveBusySession() || !realMode();
  el('live-resume').disabled=liveBusy || !liveData?.active || liveData.active.worker_running || !liveData.active.cycle;
}
async function loadReport(id) {
  const request=++reportRequest,symbol=selectedSymbol();
  try {
    const result=await api(`/api/sessions/${id}/report`);
    if(request !== reportRequest || symbol !== selectedSymbol() || sessionSymbol(result.session) !== symbol) return;
    report=result;
    el("report-note").textContent = result.status === "PAPER_SIMULATION_REPORT" ? "模拟报告 · 费用和盈亏仅属于虚拟账本，未计真实资金费；不代表真实账户收益。" : "观察报告 · 仓位、成交、费用及结算尚未核验；不代表一次真实交易 Session 已完成。";
    el("report").textContent = JSON.stringify(report,null,2);
    el("download").disabled = false;
  } catch (error) { if(request === reportRequest && symbol === selectedSymbol()) el("error").textContent = error.message; }
}
async function refresh() {
  const data = await api("/api/status"); const previous=active;active = data.active;
  el("session-summary").textContent = active ? `${sessionSymbol(active)} · ${active.rules.direction === "BUY_ENTROPY" ? "买 Entropy / 卖 Lighter" : "卖 Entropy / 买 Lighter"} · 开仓 ${active.rules.entry_bps} bps / 平仓 ${active.rules.exit_bps} bps · 单次 $${active.rules.order_usd} · 库存上限 $${active.rules.max_inventory_usd} / 腿 · ${active.rules.duration_minutes} 分钟（含暂停）${sessionSymbol(active) !== selectedSymbol() ? "。当前浏览其他资产；请切回该 Session 标的后操作。" : ""}` : "先保存规则，再开始观察。";
  el("events").replaceChildren();
  for (const event of data.events.slice().reverse()) {
    const row = document.createElement("div");row.className="event";
    const time = document.createElement("time");time.textContent=fmt(event.observed);
    const text = document.createElement("span");text.textContent=labels[event.kind] || event.kind;
    row.append(time,text);el("events").append(row);
  }
  if (!data.events.length) el("events").textContent="暂无活动 Session 事件；可在历史报告中查看。";
  el("history").replaceChildren();
  for (const session of data.sessions.filter(s => sessionSymbol(s) === selectedSymbol())) {
    const button = document.createElement("button");
    button.textContent=`${sessionSymbol(session)} · ${fmt(session.created)} · ${states[session.state]}`;
    button.addEventListener("click",() => loadReport(session.id));el("history").append(button);
  }
  renderPaper(data);
  await loadLive();
  if(!active && previous?.mode === "PAPER_SIMULATION" && sessionSymbol(previous) === selectedSymbol() && !(report?.session.id === previous.id && report.session.state === "ENDED")) loadReport(previous.id);
  controls();
}
function renderPaper(data) {
  const paper=active && sessionSymbol(active)===selectedSymbol() && active.mode === "PAPER_SIMULATION" ? data.paper : null;
  el("paper-state").textContent=paper ? `模拟状态：${paper.status} · ${paper.reason}` : "所选资产尚无活动盘口模拟";
  el("paper-inventory").textContent=paper ? `虚拟库存 · Entropy ${paper.positions.entropy ?? "未知"} / Lighter ${paper.positions.lighter ?? "未知"} · 持有 ${Math.round(paper.inventory_held_sec)} 秒 · 待确认：${paper.recovery_required ? "是，先查询模拟订单" : "否"}` : "模拟仓位：—";
  const signal=paper?.signal;
  el("paper-signal").textContent=signal ? `开仓净价差 ${Number(signal.entry_net_bps).toFixed(2)} bps · 平仓剩余价差 ${Number(signal.exit_residual_bps).toFixed(2)} bps · 信号时间 ${fmt(signal.observed_at)}（可能已过期，执行前重新检查）` : "盘口信号：待新鲜双边盘口";
  el("paper-pnl").textContent=paper ? `模拟手续费 $${Number(paper.fees_usd).toFixed(4)} · 已平仓净收益（未计资金费）${paper.realized_pnl_before_funding_usd == null ? "持仓或未核验，暂不结算" : "$"+Number(paper.realized_pnl_before_funding_usd).toFixed(4)}` : "模拟费用 / 盈亏：—";
  el("paper-orders").textContent=paper ? paper.orders.slice(-12).map(o=>`${o.venue} · ${o.reduce_only ? "减仓" : "开仓"} · ${o.side ? "买" : "卖"} ${o.qty} · ${o.state} · ${o.id.slice(0,8)}`).join("\n") : "";
  el("paper-distribution").textContent=paper?.fill_edge_distribution.length ? paper.fill_edge_distribution.map(b=>`${b.intent === "reduce" ? "减仓" : "开仓"} ${b.lower_bps} ~ ${b.upper_bps} bps：${b.fill_count} 笔虚拟成交 / $${Number(b.notional_usd).toFixed(2)}`).join("；") : "暂无模拟成交。真实成交尚未接入，绝不混用。";
  const evidence=active && sessionSymbol(active)===selectedSymbol() ? data.real_account_reconciliation : null;
  el("attribution").textContent=evidence ? `${evidence.status} · 归属尚未完成；${evidence.account_position_delta ? "账户数量变化 "+JSON.stringify(evidence.account_position_delta)+"，不自动认领" : "等待本 Session 开始后的双边新鲜基线"}` : "尚无所选资产的 Session 基线";
}
async function command(path, payload) {
  if (busy) return;
  busy = true;controls();el("error").textContent="";
  const signature = JSON.stringify({path,payload});
  if (!pending || pending.signature !== signature) pending={signature,key:crypto.randomUUID()};
  try {
    const result = await api(path,{...payload,key:pending.key});pending=null;
    if (result.state === "ENDED") await loadReport(result.id);
    await refresh();
  } catch (error) { el("error").textContent=error.message; await refresh().catch(() => {}); }
  finally { busy=false;controls(); }
}
el("rules-form").addEventListener("submit",event => {
  event.preventDefault();if(realMode()){saveLiveDraft();return;}const rules=formRules();
  command("/api/sessions",{rules});
});
document.querySelectorAll("[data-action]").forEach(button => button.addEventListener("click",() => {
  if (active) command(`/api/sessions/${active.id}/${button.dataset.action}`,{version:active.version});
}));
el("download").addEventListener("click",() => {
  if (!report) return;const url=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
  const a=document.createElement("a");a.href=url;a.download=`session-${sessionSymbol(report.session)}-${report.session.id}.json`;a.click();setTimeout(() => URL.revokeObjectURL(url),1000);
});
function draw() {
  const canvas=el("basis"),ctx=canvas.getContext("2d"),width=canvas.clientWidth,height=240,dpr=window.devicePixelRatio || 1;
  canvas.width=width*dpr;canvas.height=height*dpr;ctx.scale(dpr,dpr);ctx.clearRect(0,0,width,height);
  const paired=market?.paired !== false;
  const points=(market?.points || []).filter(p => Number.isFinite(p.entropy_usd) && (!paired || (Number.isFinite(p.hedge_usd) && Number.isFinite(p.basis_bps))));
  ctx.font="11px system-ui";
  if (points.length<2) {ctx.fillStyle="#91a3af";ctx.fillText("尚无足够的有效分钟数据",20,100);return;}
  const prices=points.flatMap(p => paired ? [p.entropy_usd,p.hedge_usd] : [p.entropy_usd]);
  const low=Math.min(...prices),high=Math.max(...prices),pad=Math.max((high-low)*.08,high*.0001);
  const first=points[0].minute_ts,last=points.at(-1).minute_ts,left=58,right=width-52,top=22,bottom=196;
  const x=ts => left+(ts-first)/(last-first || 1)*(right-left);
  const priceY=v => top+(high+pad-v)/(high-low+2*pad)*(bottom-top);
  const bps=points.map(p => p.basis_bps),bLow=paired ? Math.min(0,...bps)-1 : 0,bHigh=paired ? Math.max(0,...bps)+1 : 1;
  const basisY=v => top+(bHigh-v)/(bHigh-bLow)*(bottom-top);
  ctx.fillStyle="#91a3af";ctx.fillText("USD",4,12);
  if(paired){ctx.textAlign="right";ctx.fillText("bps",width-4,12);ctx.textAlign="left";}
  const segments=[];let segment=[];
  for(const point of points){if(segment.length && point.minute_ts-segment.at(-1).minute_ts>120){segments.push(segment);segment=[];}segment.push(point);}if(segment.length)segments.push(segment);
  if(paired){
    // Clip the same polygons at zero so sign changes never borrow the wrong color.
    for(const positive of [true,false]){
      ctx.save();const zero=basisY(0);ctx.beginPath();ctx.rect(left,positive ? top : zero,right-left,positive ? zero-top : bottom-zero);ctx.clip();ctx.fillStyle=positive ? "rgba(99,223,189,.20)" : "rgba(242,128,125,.22)";
      for(const part of segments){ctx.beginPath();ctx.moveTo(x(part[0].minute_ts),zero);for(const p of part)ctx.lineTo(x(p.minute_ts),basisY(p.basis_bps));ctx.lineTo(x(part.at(-1).minute_ts),zero);ctx.closePath();ctx.fill();}ctx.restore();
    }
    ctx.strokeStyle="#526269";ctx.setLineDash([3,4]);ctx.beginPath();ctx.moveTo(left,basisY(0));ctx.lineTo(right,basisY(0));ctx.stroke();ctx.setLineDash([]);
  }
  ctx.strokeStyle="#26333d";ctx.fillStyle="#91a3af";
  for(let i=0;i<=4;i++){const value=low-pad+(high-low+2*pad)*i/4,yy=priceY(value);ctx.beginPath();ctx.moveTo(left,yy);ctx.lineTo(right,yy);ctx.stroke();ctx.fillText(value.toFixed(high<10 ? 3 : 2),2,yy+4);if(paired){ctx.textAlign="right";ctx.fillText((bHigh-(yy-top)/(bottom-top)*(bHigh-bLow)).toFixed(1),width-2,yy+4);ctx.textAlign="left";}}
  for(const [field,color] of (paired ? [["entropy_usd","#6da8fa"],["hedge_usd","#63dfbd"]] : [["entropy_usd","#6da8fa"]])){
    ctx.strokeStyle=color;ctx.lineWidth=1.5;ctx.beginPath();for(const part of segments){ctx.moveTo(x(part[0].minute_ts),priceY(part[0][field]));for(const p of part.slice(1))ctx.lineTo(x(p.minute_ts),priceY(p[field]));}ctx.stroke();
  }
  ctx.fillStyle="#91a3af";ctx.fillText(ChartTime.format(first,zone()),left,225);ctx.textAlign="right";ctx.fillText(ChartTime.format(last,zone()),right,225);ctx.textAlign="left";
}
async function loadMarket() {
  const symbol=selectedSymbol(),request=++marketRequest;
  try {const result=await api(`/api/basis?symbol=${encodeURIComponent(symbol)}`);
    if(request !== marketRequest || symbol !== selectedSymbol()) return;
    market=result;const s=market.summary;
    el("chart-title").textContent=`${symbol} · 最近 24 小时 · ${market.paired ? "价格与原始价差" : "仅 Entropy 价格（USD）"}`;
    el("chart-legend").textContent=market.paired ? "蓝线 Entropy · 绿线 Lighter · 左轴 USD / 右轴 bps · 绿 / 红面积：正 / 负价差" : "蓝线 Entropy · 左轴 USD · 无配对市场，不生成价差";
    el("chart-note").textContent=market.paired ? "（Entropy 中间价 / Lighter 中间价 − 1）× 10000；未扣成本，不能代表可成交净收益。超过两分钟不连线。" : "未取得配对数据，只显示 Entropy 价格；不生成价差或套利收益。超过两分钟不连线。";
    el("basis-summary").textContent=`${symbol} · ${market.paired ? s.basis_count+" 根配对分钟 · P05 / 中位 / P95："+[s.p05_bps,s.p50_bps,s.p95_bps].map(v => v == null ? "—" : v.toFixed(2)).join(" / ")+" bps" : s.minutes+" 根单边分钟"} · 最新 ${fmt(s.last_minute_ts)} · 数据距今 ${s.data_age_sec == null ? "未知" : Math.round(s.data_age_sec)+" 秒"}`;draw();
  } catch(error){if(request !== marketRequest) return;market=null;draw();el("basis-summary").textContent="行情历史读取失败；不会作为执行依据。";}
}
async function loadAssets() {
  try {
    const result=await api("/api/assets");assets=result.assets;
    el("symbol").replaceChildren();
    for(const asset of assets){const option=document.createElement("option");option.value=asset.symbol;option.textContent=`${asset.label} · ${asset.symbol}`;el("symbol").append(option);}
    el("symbol").disabled=false;updateAsset();await Promise.all([loadMarket(),loadInventory()]);controls();
  } catch(error){el("asset-status").textContent="资产目录读取失败；无法创建 Session。";}
}
function updateAsset() {
  const asset=assets.find(a => a.symbol === selectedSymbol());
  el("asset-heading").textContent=`ENTROPY / LIGHTER · ${selectedSymbol()}`;
  const names={PAIRED:"已发现双边市场",ENTROPY_ONLY:"仅 Entropy 市场",UNAVAILABLE:"市场不可用",NOT_CHECKED:"市场待核验"};
  el("asset-status").textContent=`${asset ? names[asset.state] || "市场待核验" : "目录未加载"} · ${realMode()?'真实自动执行候选（仅 SNDK）；启动权限以后台门槛为准。':'观察 / 模拟模式；不发送真实订单。'}`;
}
async function loadInventory() {
  const symbol=selectedSymbol();
  try {
    const data=await api(`/api/inventory?symbol=${encodeURIComponent(symbol)}`);
    if(symbol !== selectedSymbol()) return;
    for(const venue of ["entropy","lighter"]){
      const row=data.legs[venue],name=venue === "entropy" ? "Entropy" : "Lighter";
      el("inventory-"+venue).textContent=`${name} · ${symbol}：${row.status === "FRESH" ? "仓位数量 "+row.position_qty+" · 挂单 "+(row.open_orders_verified ? row.open_order_count : "未核验")+" · 查询于 "+fmt(row.observed_at) : row.configured ? "数据不可用或过期，仓位未知" : "未配置公开账户"}`;
    }
  } catch(error){if(symbol === selectedSymbol()) for(const venue of ["entropy","lighter"]) el("inventory-"+venue).textContent="账户查询状态不可用，仓位未知";}
}
async function loadLive() {
  try {
    liveData=await api('/api/live');
    if(realMode() && previousMode!=='REAL_AUTO')modeChanged();
    const current=liveData.active || liveData.sessions[0];
    const task=liveData.run?.members?.includes(current?.id)||activeRun()?liveData.run:null,taskNames={RUNNING:'运行中',COOLDOWN:'冷却中',CHECKING:'重新核验',ATTENTION:'需要人工处理',STOPPED:'已停止',COMPLETED:'已结束'};
    el('live-run-status').textContent=task?`运行任务 ${task.id.slice(0,8)} · ${taskNames[task.status]||task.status} · 第${task.round}轮 · 重开尝试 ${task.restarts}/5${task.next_at?' · '+Math.max(0,Math.ceil(task.next_at-Date.now()/1000))+'秒后重新核验':''} · ${liveReason(task.reason)}。预算跨轮保留；完整记录见下载报告。`:'自动重开默认关闭；需要你勾选、保存并启动授权。';
    const names={LIVE_ENV_NOT_CONFIGURED:'后台尚未配置实盘服务',PINNED_RUNTIME_MISSING:'缺少固定版本执行环境',DEPLOYMENT_OPT_IN_REQUIRED:'实盘部署开关未授权',REVIEWED_COMMIT_MISMATCH:'代码版本待审核',EXECUTION_CHECKOUT_NOT_CLEAN:'执行目录有未提交文件',SOURCE_SOAK_RESUME_OR_ACCOUNT_EVIDENCE_REQUIRED:'当前代码的故障验证 / 适用恢复检查 / 账户核验未通过',PUBLIC_CONFIGURATION_UNAVAILABLE:'公开账户配置不可用'};
    Object.assign(names,{restart_fault_coverage:'自动重开范围故障验证尚未通过',EVIDENCE_UNAVAILABLE:'验证报告不可用',attended_fault_coverage:'有人值守范围的故障测试证据尚未通过',unlimited_fault_coverage:'不限时单轮的故障验证尚未通过',soak_current_source:'执行验证报告不对应当前代码',session_soak_min_duration:'长稳尚未完成或未通过',soak_wall_clock_min_duration:'长稳持续时间未通过',runtime_fault_validation:'执行故障验证尚未完成或未通过',validation_timestamps:'验证报告时间无效',soak_retained_ledger:'执行验证保留账本校验失败',resume_current_source:'Windows 恢复报告不对应当前代码',real_windows_resume:'Windows 恢复尚未验证',readonly_current_source:'账户检查需刷新',fresh_readonly_check:'账户检查已过期',same_account_domain:'账户匹配需重新核验',native_sdk:'执行环境需核验',flat_accounts_and_zero_fee_policy:'仓位、挂单或费率检查需核验',historical_execution_contract:'历史成交查询需核验'});
    el('live-readiness').textContent=canPreflight()?'可以开始只读核验；点击启动后会先查账户，通过后才启动执行进程。'+(liveData.readiness.scope==='ATTENDED_AWAKE_SINGLE_CYCLE'?' 本轮限定有人值守、保持唤醒；Windows 恢复仍未验证。':''):'开仓已阻断：'+liveData.readiness.blockers.map(k=>names[k]||k).join('；');
    el('mode-badge').textContent=liveData.active ? '真实 Session · '+liveData.active.state : realMode()?'实盘单轮 · 尚未启动':'观察 / 模拟 · 实盘未运行';
    if(realMode() && liveBusySession())fillRules(policyRules(liveData.active?.policy || liveData.run.policy,true));
    el('live-status').textContent=current ? `SNDK · ${current.policy.direction==='BUY_ENTROPY'?'买 Entropy / 卖 Lighter':'卖 Entropy / 买 Lighter'} · ${current.state==='EXPIRED'?'已停止':current.state} · ${current.id.slice(0,10)} · 后台${current.worker_running?'运行中':'未运行 / 状态需核验'}${current.stop_requested?' · 已请求停止开仓与收尾':''}` : '工作台后端在线；真实执行进程未启动。左侧保存参数不会开启真实下单。';
    if(current?.cycle?.state==='WAITING_EVIDENCE')el('live-status').textContent+=' · 等待账户核验，本次未下单；查询成功且盘口新鲜后才重新判断开仓';
    const cause=current?.cycle?.termination_reason || current?.cycle?.stop_reason || current?.cycle?.reason;
    if(cause)el('live-status').textContent+=' · 原因：'+liveReason(cause);
    if(liveData.active)renderLivePolicy(liveData.active.policy,true);
    const observation=current?.cycle?.observation;
    const fresh=observation && Date.now()/1000-observation.observed_at<=15 && Date.now()/1000>=observation.observed_at;
    renderStatusCards();
    el('live-inventory').textContent=observation ? `交易所核验快照 · Entropy ${observation.positions?.entropy??'未知'} / Lighter ${observation.positions?.lighter??'未知'} · ${observation.positions_match && !observation.evidence_errors?.length?'数量与本服务账本一致':'归属未确认，禁止新开仓'} · ${fmt(observation.observed_at)}${fresh?'':' · 已过期，不代表当前仓位'}` : '真实库存：尚无交易所核验；不表示空仓';
    el('live-pnl').textContent=observation?.pnl_before_funding!=null ? `确认成交现金流 + 可执行价估值：$${Number(observation.pnl_before_funding).toFixed(4)}（未计资金费，非最终结算）${fresh?'':' · 估值快照已过期'}` : '真实盈亏：费用 / 盘口证据不足；未计算最终收益';
    el('live-orders').textContent=(current?.orders||[]).map(o=>`${o.venue} · ${o.reduce_only?'减仓':'开仓'} · ${o.is_buy?'买':'卖'} ${o.qty} @ ${o.limit_px} · 已成交 ${o.filled} · ${o.submit_state} / ${o.outcome} · ${o.id.slice(0,8)}`).join('\n');
    el('live-fills').textContent=current?.fills?.length ? `已核验真实成交 ${current.fills.length} 条 · 已知手续费 $${current.fills.reduce((n,f)=>n+Number(f.fee),0).toFixed(4)}；最终结算仍未验证。` : '暂无完整财务成交证据；不表示没有成交，先核对订单累计成交量。';
    el('live-events').textContent=(current?.events||[]).slice(0,12).map(e=>`${fmt(e.observed)} · ${e.kind}${e.detail?.reason?' · '+liveReason(e.detail.reason):''}`).join('\n');
    el('live-download').disabled=!current;
    el('live-history').replaceChildren();
    for(const s of liveData.sessions){const b=document.createElement('button');b.textContent=`SNDK · ${fmt(s.created)} · ${s.state} · 下载报告`;b.addEventListener('click',()=>downloadLive(s.id));el('live-history').append(b);}
  } catch(error) {
    liveData=null;el('live-readiness').textContent='实盘状态接口不可用；禁止启动，不能据此认为订单已停止或仓位已平。';
    el('mode-badge').textContent='实盘状态未知';
    renderStatusCards(true);
  }
}
function renderStatusCards(unavailable=false) {
  if(unavailable){
    for(const id of ['state','execution-inventory','execution-fills','execution-state'])el(id).textContent='状态未知';
    el('session-id').textContent='状态接口连接中断';
    el('execution-inventory-detail').textContent='不能据此认定空仓';
    el('execution-fills-detail').textContent='订单与成交需重新查询';
    el('execution-detail').textContent='后台可能仍在执行，请恢复连接核验。';return;
  }
  if(!realMode() && !liveData?.active){
    el('state').textContent=active ? states[active.state]||active.state : '未运行';
    el('session-id').textContent=active ? `${sessionSymbol(active)} · ${active.mode==='PAPER_SIMULATION'?'盘口模拟':'仅观察'} · ${active.id.slice(0,10)}` : '观察 / 模拟 · 尚未创建';
    el('execution-inventory').textContent='查看模式内库存';
    el('execution-inventory-detail').textContent='模拟库存见下方；不代表真实仓位';
    el('execution-fills').textContent='不产生真实成交';
    el('execution-fills-detail').textContent='模拟成交与盈亏见模拟面板';
    el('execution-state').textContent='观察 / 模拟';
    el('execution-detail').textContent='当前模式不发送真实订单';return;
  }
  const s=liveData?.active||liveData?.sessions?.[0],c=s?.cycle,o=c?.observation;
  const fresh=o && Number.isFinite(o.observed_at) && Date.now()/1000-o.observed_at>=0 && Date.now()/1000-o.observed_at<=15;
  const quantities=['entropy','lighter'].map(v=>o?.positions?.[v]);
  const valid=quantities.every(q=>q!=null && String(q).trim()!=='' && Number.isFinite(Number(q)));
  const verified=fresh && valid && o.positions_match===true && !o.evidence_errors?.length;
  const terminal=['DONE','EXPIRED'].includes(s?.state);
  const titles={STARTING:'正在启动',WAITING:'等待开仓条件',WAITING_EVIDENCE:'等待账户核验',ENTRY_INTENT:'开仓处理中',MANAGING:'管理本轮仓位',EXIT_INTENT:'平仓处理中',DRAINING:'退出 / 收尾中',RECOVERY_REQUIRED:'异常待核验',DONE:'本轮已结束',EXPIRED:'本轮已停止'};
  el('state').textContent=!s?'实盘未启动':!terminal && !s.worker_running?'待恢复 / 后台未运行':s.stop_requested&&!terminal?'停止开仓 / 收尾中':titles[s.state]||s.state;
  el('session-id').textContent=s?`SNDK · 实盘 · ${s.id.slice(0,10)} · ${terminal?'后台已结束':s.worker_running?'后台运行中':'需核验'}${o?' · 最近查仓 '+fmt(o.observed_at):''}`:'保存参数后，由你授权启动';
  const flat=verified && quantities.every(q=>Number(q)===0);
  el('execution-inventory').textContent=verified?(flat?'已核验空仓':'已核验持仓'):'仓位未核验 / 已过期';
  el('execution-inventory-detail').textContent=o?`Entropy ${quantities[0]??'未知'} / Lighter ${quantities[1]??'未知'} SNDK${verified?' · 净数量 '+Number((Number(quantities[0])+Number(quantities[1])).toFixed(8))+' SNDK':' · 仅历史快照，不代表当前仓位'}`:'尚无查仓证据，不表示空仓';
  const orders=s?.orders||[],fills=s?.fills||[],quantityFill=orders.some(r=>Number(r.filled)>0);
  const noOrders=!!c && c.entry_used===false && !orders.length && !fills.length;
  el('execution-fills').textContent=fills.length?`${fills.length} 条成交证据`:quantityFill?'已成交 · 财务待核验':noOrders?'尚未下单':orders.length?'已建订单 · 成交待核验':'成交待核验';
  el('execution-fills-detail').textContent=`本轮 ${orders.length} 条订单记录 · ${fills.length} 条成交证据${fresh && o.fees_complete && o.pnl_before_funding!=null && Number.isFinite(Number(o.pnl_before_funding))?' · 估值 $'+Number(o.pnl_before_funding).toFixed(4)+'（未计资金费，非最终结算）':' · 最终盈亏未确认'}`;
  el('execution-state').textContent=!s||terminal?(canPreflight()?'可核验后启动':'开仓阻断'):!s.worker_running?'需恢复核验':c?.entry_disabled||s.stop_requested?'禁止新开仓':s.state==='WAITING_EVIDENCE'?'等待查询恢复':s.state==='WAITING'?'条件满足可开仓':'本轮执行中';
  const cause=c?.termination_reason||c?.stop_reason||c?.reason;
  if(activeRun()){el('state').textContent=({RUNNING:'运行任务进行中',COOLDOWN:'等待自动重开',CHECKING:'重开前核验'})[liveData.run.status];el('execution-state').textContent=liveData.run.status==='RUNNING'?'当前轮执行中':'暂不发送订单';}
  el('execution-detail').textContent=cause?liveReason(cause):!s||terminal?'点击启动先核验账户，不会自动开启下一轮。':'仅本轮授权有效；刷新页面不会停止后台。';
}
async function liveCommand(action) {
  if(liveBusy)return;
  if(action==='start' && (!realMode() || !savedLive() || selectedSymbol()!=='SNDK' || active || liveBusySession() || !canPreflight()))return;
  if(action==='start' && el('attended').checked && !confirm('确认本轮有人全程值守、电脑保持唤醒？将先只读核验账户，通过后启动一组 SNDK 价差触发交易；达到条件会发送真实订单。勾选自动重开时，确认未下单的失败轮次最多自动重开5次；成功一组后停止。'))return;
  const current=liveData?.active || (activeRun()?liveData.sessions.find(s=>s.id===liveData.run.current_sid):null);if(action!=='start' && !current)return;
  liveBusy=true;controls();el('error').textContent='';
  const rules=formRules(),signature=JSON.stringify(rules);
  if(action==='start' && (!liveKey || liveKeyDirection!==signature)){liveKey=crypto.randomUUID();liveKeyDirection=signature;}
  try {
    await api(action==='start'?'/api/live/start':`/api/live/${current.id}/${action}`,action==='start'?{key:liveKey,rules,draft_version:liveData.draft.version}:{});
    if(action==='start')liveKey=null;
  } catch(error){el('error').textContent=error.message;}
  finally {await loadLive();liveBusy=false;controls();}
}
async function downloadLive(id,run=false) {
  try {const result=await api(run?`/api/live-run/${id}/report`:`/api/live/${id}/report`),url=URL.createObjectURL(new Blob([JSON.stringify(result,null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download=`real-sndk-${id}.json`;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
  catch(error){el('error').textContent=error.message;}
}
el('live-start').addEventListener('click',()=>liveCommand('start'));
el('live-stop').addEventListener('click',()=>liveCommand('stop'));
el('live-resume').addEventListener('click',()=>liveCommand('resume'));
el('live-download').addEventListener('click',()=>{const s=liveData?.active||liveData?.sessions[0];if(liveData?.run && liveData.run.current_sid===s?.id)downloadLive(liveData.run.id,true);else if(s)downloadLive(s.id);});
async function saveLiveDraft(){
  if(liveBusy || !livePreview || liveBusySession())return;
  const rules=formRules(),signature=JSON.stringify(rules);
  if(!draftPending || draftPending.signature!==signature)draftPending={signature,key:crypto.randomUUID(),version:liveData?.draft?.version||0};
  liveBusy=true;controls();el('error').textContent='';
  try{
    const result=await api('/api/live/draft',{key:draftPending.key,rules,version:draftPending.version});
    if(liveData)liveData.draft=result;draftPending=null;
  }catch(error){el('error').textContent=error.message;}
  finally{await loadLive();liveBusy=false;controls();}
}
function renderLivePolicy(p,frozen=false){el('live-policy').textContent=`${frozen?'本轮实际参数（已冻结）':'后台校验后的待启动参数'}${p.supervision==='ATTENDED_AWAKE'?' · 有人值守 / 保持唤醒':''}：净开仓 ≥${p.entry_net_bps} bps；退出剩余价差 ≤${p.exit_residual_bps} bps；成本预留 ${p.cost_buffer_bps} bps；每腿 $${p.order_usd}；库存 $${p.max_inventory_usd} / 腿；未对冲上限 $${p.max_unhedged_usd}；${p.entry_wait_seconds===0?'不限时单轮（不因时长自动结束）':'时长 '+p.entry_wait_seconds/60+' 分钟'}；亏损 $${p.max_loss_usd} 触发减仓；每腿限价滑点 ${p.slippage_bps} bps；未下单自动重开：${p.auto_restart?'开启（最多5次）':'关闭'}。`;
}
async function previewLive(){
  const request=++previewRequest;livePreview=null;controls();
  if(!realMode() || liveBusySession())return;
  const signature=JSON.stringify(formRules());
  try{const result=await api('/api/live/preview',{rules:formRules()});if(request!==previewRequest || signature!==JSON.stringify(formRules()) || !realMode())return;livePreview=result;renderLivePolicy(result.policy);}
  catch(error){if(request===previewRequest)el('live-policy').textContent='实盘参数未通过校验：'+error.message;}
  controls();
}
function modeChanged(){
  if(realMode()){
    if(previousMode!=='REAL_AUTO')paperDraft=formRules();
    if(!liveBusySession())fillRules(realDraft || (liveData?.draft?.policy?policyRules(liveData.draft.policy):{...policyRules(liveData?.policy || {direction:'BUY_ENTROPY',entry_net_bps:'4',exit_residual_bps:'2',order_usd:'11',max_inventory_usd:'11',max_unhedged_usd:'11',entry_wait_seconds:3600,max_loss_usd:'.25',slippage_bps:'1'}),direction:el('direction').value}));
  }else if(previousMode==='REAL_AUTO'){realDraft={...formRules(),auto_restart:el('auto-restart').checked,duration_explicit:durationExplicit};if(paperDraft)fillRules(paperDraft);}
  previousMode=el('run_mode').value;previewLive();controls();updateAsset();renderStatusCards();
}
el('run_mode').addEventListener('change',modeChanged);
for(const name of ['direction','strategy',...numericFields])el(name).addEventListener('input',()=>{if(name==='duration_minutes' && realMode())durationExplicit=Number(el(name).value)>0;previewLive();});
el('direction').addEventListener('change',previewLive);
el('attended').addEventListener('change',previewLive);
el('auto-restart').addEventListener('change',previewLive);
el("symbol").addEventListener("change",() => {
  market=null;report=null;marketRequest++;reportRequest++;draw();updateAsset();controls();
  el("report").textContent="";el("download").disabled=true;
  el("report-note").textContent="请选择本资产的历史 Session 查看报告。切换资产不会改变已保存 Session 的标的。";
  el("basis-summary").textContent="正在读取所选资产…";el("chart-title").textContent=selectedSymbol()+" · 加载中";
  for(const venue of ["entropy","lighter"]) el("inventory-"+venue).textContent="正在查询所选资产，仓位待核验…";
  refresh().catch(() => {});loadMarket();loadInventory();if(realMode())previewLive();
});
el("zone").addEventListener("change",() => {draw();loadMarket();loadInventory();refresh().catch(() => {});});
window.addEventListener("resize",draw);
async function poll() {try{await refresh();}catch(error){renderStatusCards(true);el("error").textContent="工作台连接中断；库存与执行状态未核验。";document.querySelectorAll("[data-action],#create").forEach(b=>b.disabled=true);}finally{setTimeout(poll,2000);}}
controls();poll();loadAssets();setInterval(loadMarket,45000);setInterval(loadInventory,5000);
